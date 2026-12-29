import base64
import json
import os
import subprocess
import sys

import httpx2
import pytest
from mcp import Client, StdioServerParameters

from deepseek_vision import deepseek, extract, quotes, server
from deepseek_vision.pdf import DocumentError

TOOLS = {"extract_document", "render_contact_sheet", "render_page_zoom", "verify_quotes", "discover_sources", "read_source"}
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
