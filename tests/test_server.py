import base64
import json
import os
import subprocess
import sys
from importlib.metadata import version

import httpx2
import pytest
from mcp import Client, StdioServerParameters

from deepseek_vision import deepseek, extract, quotes, server
from deepseek_vision.documents import Document, Part, Span
from deepseek_vision.pdf import DocumentError

TOOLS = {
    "extract_document",
    "render_contact_sheet",
    "render_page_zoom",
    "verify_quotes",
    "discover_sources",
    "read_source",
}
PNG = b"\x89PNG fake"

pytestmark = pytest.mark.anyio


def text_of(result):
    return " ".join(block.text for block in result.content if block.type == "text")


async def call(name, **arguments):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


@pytest.fixture
def document(monkeypatch, tmp_path):
    """A resolvable document whose PDF layer is replaced with fixed pages."""
    for module in (server, extract):
        monkeypatch.setattr(module, "resolve_document", lambda path: tmp_path / path)
        monkeypatch.setattr(module, "extract_pages", lambda path, pages=None: (2, {1: "Total due 100 USD", 2: ""}))


async def test_registers_exactly_six_described_tools():
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert tools.keys() == TOOLS
    assert all(len(tool.description) > 40 for tool in tools.values())
    schema = tools["extract_document"].input_schema
    assert schema["required"] == ["path"]
    assert schema["properties"]["mode"]["enum"] == ["finance", "contract", "trade_docs", "general"]
    assert schema["properties"]["mode"]["default"] == "general"
    assert tools["render_page_zoom"].input_schema["required"] == ["path", "page"]
    assert tools["render_page_zoom"].input_schema["properties"]["dpi"]["default"] == 200
    assert tools["verify_quotes"].input_schema["required"] == ["path", "quotes"]
    assert "200" in tools["verify_quotes"].description
    assert "20" in tools["verify_quotes"].description
    assert "DeepSeek" in tools["extract_document"].description
    assert "value_in_quote" in tools["extract_document"].description
    assert "currency sign" in tools["extract_document"].description
    assert "Values are as printed" in tools["extract_document"].description


async def test_extract_document(document, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    answer = {"fields": [{"name": "total", "value": "100 USD", "page": 1, "quote": "Total due 100 USD"}]}

    def handler(request):
        choice = {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
        return httpx2.Response(200, json={"model": "served", "choices": [choice]})

    real_client = httpx2.AsyncClient
    monkeypatch.setattr(
        deepseek.httpx2,
        "AsyncClient",
        lambda **options: real_client(**options | {"transport": httpx2.MockTransport(handler)}),
    )
    result = await call("extract_document", path="a.pdf", mode="finance", pages="1-2")
    assert not result.is_error, text_of(result)
    data = result.structured_content
    assert data["fields"][0]["quote_status"] == "verified"
    assert data["pages_without_text"] == [2]
    assert data["usage"] is None
    assert json.loads(text_of(result)) == data


async def test_render_tools_return_images(document, monkeypatch):
    monkeypatch.setattr(server.pdf, "render_contact_sheet", lambda path, pages=None: (PNG, [1, 2]))
    monkeypatch.setattr(server.pdf, "render_page", lambda path, page, dpi=200: PNG + b"%d %d" % (page, dpi))
    sheet = await call("render_contact_sheet", path="a.pdf")
    zoom = await call("render_page_zoom", path="a.pdf", page=2, dpi=300)
    assert "1, 2" in text_of(sheet)
    for result, expected in ((sheet, PNG), (zoom, PNG + b"2 300")):
        (image,) = [block for block in result.content if block.type == "image"]
        assert image.mime_type == "image/png"
        assert base64.b64decode(image.data) == expected


async def test_verify_quotes(document):
    quotes = [{"quote": "Total due 100 USD", "page": 1}, {"quote": "Total due 100 USD", "page": 2}, {"quote": "nope"}]
    result = await call("verify_quotes", path="a.pdf", quotes=quotes)
    assert not result.is_error, text_of(result)
    data = result.structured_content
    assert [item["status"] for item in data["results"]] == ["verified", "wrong_page", "not_found"]
    assert [item["match_count"] for item in data["results"]] == [1, 1, 0]
    assert data["page_count"] == 2
    assert data["pages_without_text"] == [2]


async def test_expected_failures_are_tool_errors(monkeypatch):
    def refuse(path):
        raise DocumentError("outside the allowed root")

    monkeypatch.setattr(server, "resolve_document", refuse)
    monkeypatch.setattr(extract, "resolve_document", refuse)
    for name, extra in {
        "extract_document": {},
        "render_contact_sheet": {},
        "render_page_zoom": {"page": 1},
        "verify_quotes": {"quotes": [{"quote": "x"}]},
    }.items():
        result = await call(name, path="../x.pdf", **extra)
        assert result.is_error
        assert "outside the allowed root" in text_of(result)


async def test_missing_key_is_a_tool_error(document):
    result = await call("extract_document", path="a.pdf")
    assert result.is_error
    assert "DEEPSEEK_API_KEY is not set" in text_of(result)


async def test_unexpected_exceptions_do_not_leak(document, monkeypatch, caplog, capsys):
    def crash(*args, **kwargs):
        raise ValueError("CONFIDENTIAL document text")

    monkeypatch.setattr(server.pdf, "render_page", crash)
    monkeypatch.setattr(extract, "extract_pages", crash)
    for name, extra in {"render_page_zoom": {"page": 1}, "extract_document": {}}.items():
        result = await call(name, path="a.pdf", **extra)
        assert result.is_error
        assert "Internal error (ValueError)" in text_of(result)
        assert "CONFIDENTIAL" not in text_of(result)
    assert "CONFIDENTIAL" not in caplog.text + "".join(capsys.readouterr())


async def test_invalid_mode_is_rejected(document):
    assert (await call("extract_document", path="a.pdf", mode="poetry")).is_error


async def test_stdio_subprocess_lists_tools():
    # The client passes on only a short allow-list of variables, so no key can reach the child.
    script = os.path.join(os.path.dirname(sys.executable), "deepseek-vision")
    async with Client(StdioServerParameters(command=script)) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == TOOLS


async def test_stdout_carries_only_protocol_messages():
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    env = {name: value for name, value in os.environ.items() if not name.startswith("DEEPSEEK")}
    done = subprocess.run(
        [sys.executable, "-m", "deepseek_vision.server"],
        input=json.dumps(request) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    messages = [json.loads(line) for line in done.stdout.splitlines()]
    assert [message["id"] for message in messages] == [1]


async def test_page_texts_are_forgotten_after_a_call(document, monkeypatch):
    await call("verify_quotes", path="a.pdf", quotes=[{"quote": "Total due"}])
    assert quotes._normalize_page.cache_info().currsize == 0
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    answer = {"fields": [{"name": "total", "value": "100 USD", "page": 1, "quote": "Total due 100 USD"}]}
    reply = {"choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}]}
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=reply))
    result = await extract.extract_document("a.pdf", transport=transport)
    assert result["fields"][0]["quote_status"] == "verified"
    assert quotes._normalize_page.cache_info().currsize == 0


async def test_server_reports_its_version():
    async with Client(server.mcp) as client:
        assert client.server_info.version == version("deepseek-vision") != ""


async def test_verify_quotes_without_context_is_unchanged(document):
    quotes = [{"quote": "due 100", "page": 1}, {"quote": "due 100", "page": 2}]
    data = (await call("verify_quotes", path="a.pdf", quotes=quotes)).structured_content
    match = {"page": 1, "start": 6, "end": 13}
    data.pop("source")
    assert data == {
        "document": "a.pdf",
        "page_count": 2,
        "pages_without_text": [2],
        "results": [
            {"quote": "due 100", "status": "verified", "claimed_page": 1, "matches": [match], "match_count": 1},
            {"quote": "due 100", "status": "wrong_page", "claimed_page": 2, "matches": [match], "match_count": 1},
        ],
        "warnings": [],
    }


async def test_verify_quotes_with_context(document, monkeypatch):
    text = "The fee is not due."
    monkeypatch.setattr(server, "extract_pages", lambda path, pages=None: (1, {1: text}))
    plain = (await call("verify_quotes", path="a.pdf", quotes=[{"quote": "due"}, {"quote": "x"}])).structured_content
    result = await call("verify_quotes", path="a.pdf", quotes=[{"quote": "due"}, {"quote": "x"}], include_context=True)
    found, absent = result.structured_content["results"]
    assert found["matches"] == [
        {
            "page": 1,
            "start": 15,
            "end": 18,
            "context_before": "The fee is not",
            "matched_text": "due",
            "context_after": ".",
            "condition_warning": 'In the same sentence, outside the quote: "not" (before). '
            "Check whether it limits the quote.",
            "source_location": "page 1",
        }
    ]
    assert found["status"] == plain["results"][0]["status"] == "verified"
    assert found["context_count"] == 1
    assert absent == plain["results"][1] | {"context_count": 0}
    assert result.structured_content["warnings"] == []
    empty = await call("verify_quotes", path="a.pdf", quotes=[], include_context=True)
    assert empty.structured_content["results"] == []


async def test_contexts_are_shared_and_missing_ones_are_reported(document, monkeypatch):
    monkeypatch.setattr(server, "extract_pages", lambda path, pages=None: (1, {1: "fee " * 30}))
    for count, share in ((1, 20), (10, 20), (11, 18), (200, 1)):
        result = await call("verify_quotes", path="a.pdf", quotes=[{"quote": "fee"}] * count, include_context=True)
        data = result.structured_content
        for item in data["results"]:
            assert item["context_count"] == share
            assert ["matched_text" in match for match in item["matches"]] == [True] * share + [False] * (20 - share)
            assert item["match_count"] == 30
        assert len(data["warnings"]) == (share < 20)


async def test_response_with_context_stays_bounded(document, monkeypatch):
    """Long original text, long names and characters that JSON writes as six."""
    quote = "\x01" * 1999 + "b"
    spans = [Span(0, 1000, "\x7f" * 200, {}), Span(1000, 2000, "\x7e" * 200, {})]
    part = Part("s", quote + " " + "\x02" * 100, spans)

    async def opened(*_):
        return Source(), Document(1, {1: part}, [])

    class Source:
        format, filename = "xlsx", "a.xlsx"

        def provenance(self):
            return {}

    monkeypatch.setattr(server.sources, "open_document", opened)
    sizes = []
    for include_context in (False, True):
        result = await call(
            "verify_quotes", path="a.xlsx", quotes=[{"quote": quote}] * 200, include_context=include_context
        )
        assert not result.is_error, text_of(result)
        assert result.structured_content["results"][0]["match_count"] == 1
        sizes.append(len(json.dumps(result.structured_content)))
    assert sizes[1] - sizes[0] < 3_200_000
