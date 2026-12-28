"""How the server treats argument names and values that a host gets slightly wrong."""

import json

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
    assert len(schemas) == 4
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
async def test_quote_page_outside_the_document_is_an_error(sent, page):
    result = await call("verify_quotes", quotes=[QUOTE, {"quote": "absent words", "page": page}])
    assert result.is_error
    assert f"Quote 2 names page {page}, but the document has 2 pages." in result.content[0].text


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
