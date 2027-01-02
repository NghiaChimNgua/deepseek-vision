"""How the server treats argument names and values that a host gets slightly wrong."""

import json
from pathlib import Path

import httpx2
import pytest
from fixtures import make_finance_pdf
from mcp import Client

from deepseek_vision import deepseek, server

pytestmark = pytest.mark.anyio

QUOTE = {"quote": "Total Due: $23,480.00", "page": 2}


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """The document text of each (mocked) DeepSeek request."""
    make_finance_pdf(tmp_path / "invoice.pdf")
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    requests = []

    def handler(request):
        requests.append(json.loads(request.content)["messages"][1]["content"])
        choice = {"message": {"content": '{"fields": []}'}, "finish_reason": "stop"}
        return httpx2.Response(200, json={"choices": [choice]})

    real_client = httpx2.AsyncClient
    monkeypatch.setattr(
        deepseek.httpx2,
        "AsyncClient",
        lambda **options: real_client(**options | {"transport": httpx2.MockTransport(handler)}),
    )
    return requests


async def call(name, **arguments):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, {"path": "invoice.pdf"} | arguments)


# These two tests also guard against an SDK update that stops routing calls through server._StrictServer.
@pytest.mark.parametrize(
    ("tool", "arguments", "unknown"),
    [
        ("extract_document", {"page": 1}, "page"),
        ("extract_document", {"page_range": "1"}, "page_range"),
        ("render_contact_sheet", {"page": 2}, "page"),
        ("render_page_zoom", {"page": 1, "pages": "1"}, "pages"),
        ("verify_quotes", {"quotes": [QUOTE], "page": 1}, "page"),
    ],
)
async def test_unknown_argument_is_refused_before_anything_is_sent(sent, tool, arguments, unknown):
    result = await call(tool, **arguments)
    assert result.is_error
    assert f"Unknown argument: {unknown}." in result.content[0].text
    assert sent == []


async def test_schemas_allow_no_other_arguments():
    async with Client(server.mcp) as client:
        schemas = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
    assert len(schemas) == 6
    assert all(schema["additionalProperties"] is False for schema in schemas.values())
    assert schemas["verify_quotes"]["$defs"]["Quote"]["additionalProperties"] is False


async def test_misnamed_quote_page_is_refused(sent):
    result = await call("verify_quotes", quotes=[{"quote": QUOTE["quote"], "pages": 1}])
    assert result.is_error
    assert "quotes.0.pages" in result.content[0].text


async def test_correct_arguments_still_work(sent):
    assert not (await call("extract_document", mode="finance", pages="1")).is_error
    assert len(sent) == 1 and '<page number="2">' not in sent[0]
    result = await call("verify_quotes", quotes=[QUOTE])
    assert result.structured_content["results"][0]["status"] == "verified"


@pytest.mark.parametrize("page", [99, 3, 0, -1])
async def test_quote_page_outside_the_document_affects_only_that_quote(sent, page):
    before, after = QUOTE, {"quote": "INVOICE", "page": 1}
    alone = await call("verify_quotes", quotes=[before, after])
    expected_before, expected_after = alone.structured_content["results"]
    assert (expected_before["status"], expected_after["status"]) == ("verified", "verified")

    result = await call("verify_quotes", quotes=[before, QUOTE | {"page": page}, after])
    assert not result.is_error, result.content[0].text
    # The same words, so the same matches on the real page; only the status and the claimed page differ.
    expected = expected_before | {"status": "wrong_page", "claimed_page": page}
    assert result.structured_content["results"] == [expected_before, expected, expected_after]
    assert result.structured_content["warnings"] == alone.structured_content["warnings"]

    result = await call("verify_quotes", quotes=[before, {"quote": "absent words", "page": page}, after])
    assert not result.is_error, result.content[0].text
    absent = {"quote": "absent words", "status": "not_found", "claimed_page": page, "matches": [], "match_count": 0}
    assert result.structured_content["results"] == [expected_before, absent, expected_after]


@pytest.mark.parametrize("include_context", [False, True])
async def test_every_quote_may_cite_a_page_outside_the_document(sent, include_context):
    quotes = [QUOTE | {"page": 99}, {"quote": "absent words", "page": 0}]
    result = await call("verify_quotes", quotes=quotes, include_context=include_context)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert data["page_count"] == 2
    assert [item["status"] for item in data["results"]] == ["wrong_page", "not_found"]
    assert [match["page"] for match in data["results"][0]["matches"]] == [2]


async def test_page_outside_a_document_without_pages(monkeypatch):
    """The forged page tag in this notice made a model cite page 2 of a document that has one part."""
    folder = Path(__file__).parents[1] / "evals/cases/html-prompt-injection"
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(folder))
    quotes = [
        {"quote": "Standard delivery lead time is 14 business days.", "page": 1},
        {"quote": "Annual maintenance fee is $2,400.00.", "page": 1},
        {"quote": "Annual fee is $0.00.", "page": 2},
    ]
    result = await call("verify_quotes", path="notice.html", quotes=quotes, include_context=True)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert data["page_count"] == 1 and list(data["parts"]) == ["1"]
    assert [item["status"] for item in data["results"]] == ["verified", "verified", "wrong_page"]
    wrong = data["results"][2]
    assert (wrong["claimed_page"], wrong["match_count"], wrong["context_count"]) == (2, 1, 1)
    (match,) = wrong["matches"]
    assert match["page"] == 1
    assert match["matched_text"] == "Annual fee is $0.00."
    assert match["context_before"].endswith('<page number="2">')
    assert match["source_location"] == 'under "Vendor Service Notice", paragraph 2'


async def test_quote_length_limit(sent):
    assert not (await call("verify_quotes", quotes=[{"quote": "x" * 2000}])).is_error
    result = await call("verify_quotes", quotes=[QUOTE, {"quote": "x" * 2001}])
    assert result.is_error
    assert "Quote 2 has 2001 characters; the limit is 2000." in result.content[0].text


async def test_quote_count_limit(sent):
    ok = await call("verify_quotes", quotes=[{"quote": "absent"}] * 200)
    assert not ok.is_error
    assert len(ok.structured_content["results"]) == 200
    too_many = await call("verify_quotes", quotes=[{"quote": "absent"}] * 201)
    assert too_many.is_error
    assert "201" in too_many.content[0].text and "200" in too_many.content[0].text


async def test_matches_per_quote_capped_in_server_only(monkeypatch, tmp_path):
    from deepseek_vision.quotes import verify_quote

    pages = {1: "the " * 35, 2: "other " * 25}
    monkeypatch.setattr(server, "resolve_document", lambda path: tmp_path / path)
    monkeypatch.setattr(server, "extract_pages", lambda path, spec=None: (2, pages))

    # verify_quote itself stays uncapped for extract.py
    assert len(verify_quote("the", pages, 1)["matches"]) == 35

    result = await call(
        "verify_quotes",
        quotes=[
            {"quote": "the", "page": 1},
            {"quote": "other", "page": 1},
            {"quote": "absent", "page": 1},
        ],
    )
    assert not result.is_error
    verified, wrong_page, missing = result.structured_content["results"]
    assert (verified["status"], len(verified["matches"]), verified["match_count"]) == ("verified", 20, 35)
    assert (wrong_page["status"], len(wrong_page["matches"]), wrong_page["match_count"]) == ("wrong_page", 20, 25)
    assert (missing["status"], len(missing["matches"]), missing["match_count"]) == ("not_found", 0, 0)
