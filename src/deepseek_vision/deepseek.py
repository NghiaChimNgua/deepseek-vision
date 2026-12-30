"""One JSON-mode call to the DeepSeek chat completions API."""

import asyncio
import json
import math
import os
from decimal import Decimal
from typing import Any, NamedTuple

import httpx2

API_URL = "https://api.deepseek.com/chat/completions"
MAX_OUTPUT_TOKENS = 32_768
# A total deadline: DeepSeek sends blank keep-alive lines while it works, so a read timeout alone never fires.
TIMEOUT_SECONDS = 300
_MAX_EXPONENT = 100

_STATUS_MESSAGES = {
    401: "DeepSeek rejected the API key (HTTP 401). Check DEEPSEEK_API_KEY.",
    402: "The DeepSeek account has insufficient balance (HTTP 402).",
    429: "DeepSeek rate limit reached (HTTP 429). Wait before trying again.",
}


class DeepSeekError(Exception):
    """User-safe message: never contains the key, document text or a response body."""


class Completion(NamedTuple):
    content: Any
    usage: dict | None
    model: str


async def complete_json(system: str, user: str, transport: httpx2.AsyncBaseTransport | None = None) -> Completion:
    """Send one request, without retries, and return the parsed JSON content."""
    key = _setting("DEEPSEEK_API_KEY")
    model = _setting("DEEPSEEK_MODEL")
    # The HTTP library quotes an illegal header value in its error, which would expose the key.
    if not (key.isascii() and key.isprintable()):
        raise DeepSeekError("DEEPSEEK_API_KEY contains invalid characters.")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
    }
    try:
        client = httpx2.AsyncClient(transport=transport, timeout=TIMEOUT_SECONDS)
    except Exception:  # of many types, and only the environment can cause them
        raise DeepSeekError(
            "The proxy or certificate settings in the MCP server's environment cannot be used."
        ) from None
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS), client:
            response = await client.post(API_URL, json=body, headers={"Authorization": f"Bearer {key}"})
    except (TimeoutError, httpx2.TimeoutException):
        raise DeepSeekError("The DeepSeek request timed out. It may still have been billed.") from None
    except httpx2.HTTPError:
        raise DeepSeekError("Could not reach the DeepSeek API, or the connection failed.") from None

    if response.status_code != 200:
        raise DeepSeekError(_status_message(response.status_code))
    return _parse(response.content, model)


def _setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise DeepSeekError(f"{name} is not set. Set it in the MCP server's environment.")
    return value


def _status_message(status: int) -> str:
    if status in _STATUS_MESSAGES:
        return _STATUS_MESSAGES[status]
    if status >= 500:
        return f"DeepSeek is unavailable (HTTP {status}). Try again later."
    return f"DeepSeek rejected the request (HTTP {status}). Check that DEEPSEEK_MODEL is a current model name."


def _parse(body: bytes, requested_model: str) -> Completion:
    try:
        envelope = json.loads(body)
        choice = envelope["choices"][0]
        content = choice["message"]["content"]
        finish_reason = choice.get("finish_reason")
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        raise DeepSeekError("DeepSeek returned an unexpected response.") from None

    if finish_reason == "length":
        raise DeepSeekError(
            "DeepSeek's answer was cut off at the output limit. "
            "Request fewer pages per call; if it was a single page, split the document."
        )
    if finish_reason != "stop":
        raise DeepSeekError("DeepSeek did not finish its answer.")
    if not isinstance(content, str) or not content.strip():
        raise DeepSeekError("DeepSeek returned an empty answer.")
    try:
        # Decimal keeps numbers as written; NaN and Infinity are not JSON.
        parsed = json.loads(content, parse_float=_parse_decimal, parse_constant=_reject_constant)
    except (ValueError, ArithmeticError, RecursionError):
        raise DeepSeekError("DeepSeek returned invalid JSON.") from None

    usage, model = envelope.get("usage"), envelope.get("model")
    return Completion(
        parsed,
        _finite_numbers(usage) if isinstance(usage, dict) else None,
        model if isinstance(model, str) and model.isascii() else requested_model,
    )


def _finite_numbers(usage: dict, depth: int = 3) -> dict[str, Any]:
    """The finite numbers in a usage object, and its nested objects of them."""
    kept: dict[str, Any] = {}
    for name, value in usage.items():
        if not name.isascii():
            continue  # a lone surrogate could not be sent to the host
        if isinstance(value, dict) and depth > 1:
            kept[name] = _finite_numbers(value, depth - 1)
        elif type(value) is int or (isinstance(value, float) and math.isfinite(value)):
            kept[name] = value
    return kept


def _parse_decimal(text: str) -> Decimal:
    number = Decimal(text)
    # Turning 1e3000000 into an integer later would write out every digit.
    if abs(number.adjusted()) > _MAX_EXPONENT:
        raise ValueError("implausible exponent")
    return number


def _reject_constant(name: str) -> None:
    raise ValueError("not a JSON number")
