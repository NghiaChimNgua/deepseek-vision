import asyncio
import json
import logging
import os
import socket
from decimal import Decimal

import httpx2
import pytest
from conftest import NetworkBlocked

from deepseek_vision import deepseek
from deepseek_vision.deepseek import DeepSeekError, complete_json

KEY = "sk-test-SECRETKEY"
DOCUMENT = "CONFIDENTIAL document text"
USAGE = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}

pytestmark = pytest.mark.anyio


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    monkeypatch.setenv("DEEPSEEK_MODEL", "any-model-name")


def reply(content='{"fields": []}', finish_reason="stop", **extra):
    body = {
        "model": "served-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": USAGE,
    }
    return httpx2.Response(200, json=body | extra)


def transport(response, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    return httpx2.MockTransport(handler)


async def call(response, seen=None):
    return await complete_json("Return json.", DOCUMENT, transport=transport(response, seen))


async def test_guard_removes_credentials_and_blocks_network():
    assert "DEEPSEEK_API_KEY" not in os.environ
    assert "DEEPSEEK_MODEL" not in os.environ
    with pytest.raises(NetworkBlocked):
        socket.create_connection(("127.0.0.1", 9))
    with socket.socket() as sock, pytest.raises(NetworkBlocked):
        sock.connect(("127.0.0.1", 9))


async def test_guard_stops_an_unmocked_client(configured):
    with pytest.raises(NetworkBlocked):
        await complete_json("Return json.", DOCUMENT)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ALL_PROXY", "socks5://127.0.0.1:9"),
        ("HTTPS_PROXY", "nonsense://x"),
        ("HTTPS_PROXY", "http://[::1"),
        ("SSL_CERT_FILE", __file__),  # not a certificate
    ],
)
async def test_unusable_proxy_and_certificate_settings(configured, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(
        DeepSeekError, match="^The proxy or certificate settings in the MCP server's environment cannot"
    ):
        await complete_json("Return json.", DOCUMENT)


async def test_request_shape(configured):
    seen = []
    await call(reply(), seen)
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.deepseek.com/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["model"] == "any-model-name"
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False
    assert body["max_tokens"] > 0
    assert body["messages"] == [
        {"role": "system", "content": "Return json."},
        {"role": "user", "content": DOCUMENT},
    ]


async def test_returns_content_usage_and_model(configured):
    result = await call(reply('{"amount": 10.50}'))
    assert result.content == {"amount": Decimal("10.50")}
    assert str(result.content["amount"]) == "10.50"  # trailing zero survives
    assert result.usage == USAGE
    assert result.model == "served-model"


async def test_keep_alive_blank_lines_before_the_body(configured):
    body = b"\n\n\n" + reply().content
    assert (await call(httpx2.Response(200, content=body))).content == {"fields": []}


async def test_usage_is_none_when_absent(configured):
    assert (await call(reply(usage=None))).usage is None


@pytest.mark.parametrize("name", ["DEEPSEEK_API_KEY", "DEEPSEEK_MODEL"])
@pytest.mark.parametrize("value", [None, "  "])
async def test_missing_configuration_makes_no_request(configured, monkeypatch, name, value):
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    seen = []
    with pytest.raises(DeepSeekError, match=name):
        await call(reply(), seen)
    assert seen == []


@pytest.mark.parametrize("key", ["sk-SECRETKEY\nx", "sk-SECRETKEY-é"])
async def test_unusable_key_is_not_echoed(configured, monkeypatch, key):
    monkeypatch.setenv("DEEPSEEK_API_KEY", key)
    with pytest.raises(DeepSeekError) as error:
        await call(reply())
    assert "SECRETKEY" not in str(error.value)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "400"),
        (401, "API key"),
        (402, "balance"),
        (422, "422"),
        (429, "rate limit"),
        (500, "500"),
        (503, "503"),
        (302, "302"),
    ],
)
async def test_http_errors_are_safe_and_not_retried(configured, caplog, status, expected):
    caplog.set_level(logging.DEBUG)
    seen = []
    with pytest.raises(DeepSeekError) as error:
        await call(httpx2.Response(status, text=f"RAWBODY {KEY} {DOCUMENT}"), seen)
    assert expected in str(error.value)
    assert len(seen) == 1
    for leak in ("RAWBODY", KEY, DOCUMENT):
        assert leak not in str(error.value)
        assert leak not in caplog.text


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx2.ReadTimeout(f"{KEY} {DOCUMENT}"), "timed out"),
        (httpx2.ConnectError(f"{KEY} {DOCUMENT}"), "Could not reach"),
    ],
)
async def test_transport_failures(configured, failure, expected):
    with pytest.raises(DeepSeekError, match=expected) as error:
        await call(failure)
    assert KEY not in str(error.value) and DOCUMENT not in str(error.value)


async def test_total_deadline_covers_a_server_that_keeps_the_connection_alive(configured, monkeypatch):
    monkeypatch.setattr(deepseek, "TIMEOUT_SECONDS", 0.05)

    async def trickle():
        while True:
            yield b"\n"
            await asyncio.sleep(0.01)

    with pytest.raises(DeepSeekError, match="timed out"):
        await call(httpx2.Response(200, content=trickle()))


@pytest.mark.parametrize("content", [None, "", "   \n"])
async def test_empty_content(configured, content):
    with pytest.raises(DeepSeekError, match="empty"):
        await call(reply(content))


async def test_truncated_output(configured):
    with pytest.raises(
        DeepSeekError, match="Request fewer pages per call; if it was a single page, split the document."
    ):
        await call(reply('{"fields": [', "length"))


@pytest.mark.parametrize("reason", ["content_filter", "insufficient_system_resource", None])
async def test_other_early_stops(configured, reason):
    with pytest.raises(DeepSeekError, match="did not finish"):
        await call(reply("{}", reason))


@pytest.mark.parametrize("content", ["RAWBODY not json", '{"a": NaN}', "[" * 200_000])
async def test_invalid_json_content(configured, content):
    with pytest.raises(DeepSeekError, match="invalid JSON") as error:
        await call(reply(content))
    assert "RAWBODY" not in str(error.value)


@pytest.mark.parametrize("body", [b"RAWBODY", b"[]", b"{}", b'{"choices": []}', b'{"choices": [{"message": null}]}'])
async def test_unexpected_envelope(configured, body):
    with pytest.raises(DeepSeekError, match="unexpected response") as error:
        await call(httpx2.Response(200, content=body))
    assert "RAWBODY" not in str(error.value)


@pytest.mark.parametrize("number", ["1e3000000", "-1e3000000", "1e-3000000", "0e3000000", "1.5E+999999999"])
async def test_extreme_exponent_is_refused(configured, number):
    # Converting such a number to an integer would write out every digit.
    with pytest.raises(DeepSeekError, match="invalid JSON"):
        await call(reply('{"fields": [{"page": %s}]}' % number))


async def test_ordinary_exponents_are_accepted(configured):
    completion = await call(reply('{"a": 1.5e3, "b": 2E-2}'))
    assert completion.content == {"a": 1500, "b": Decimal("0.02")}


async def test_usage_keeps_only_finite_numbers(configured):
    body = """{"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "model": "\\ud800", "usage":
        {"total_tokens": 9, "cost": 0.5, "details": {"cached": 3, "note": "x", "bad": NaN}, "nan": NaN, "inf": Infinity,
         "text": "x", "list": [1], "flag": true, "none": null, "\\ud800": 1, "deep": %s}}"""
    completion = await call(httpx2.Response(200, content=(body % ('{"a": ' * 500 + "1" + "}" * 500)).encode()))
    deep = completion.usage.pop("deep")
    assert completion.usage == {"total_tokens": 9, "cost": 0.5, "details": {"cached": 3}}
    assert len(json.dumps(deep)) < 100
    assert completion.model == "any-model-name"
