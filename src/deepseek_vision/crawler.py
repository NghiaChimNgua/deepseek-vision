"""Crawl web pages and the documents they link to, with Crawl4AI in a child process.

This module needs only the standard library, so that the server starts without the optional "web" extra.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .pdf import DocumentError

PRIVATE_HOSTS_ENV_VAR = "DEEPSEEK_VISION_PRIVATE_HOSTS"
USER_AGENT = f"deepseek-vision/{version('deepseek-vision')}"

MAX_DEPTH = 5
MAX_PAGES = 100
MAX_SECONDS = 300
MAX_PARALLEL = 3
MAX_HTML_BYTES = 10 * 2**20
MAX_FILE_BYTES = 50 * 2**20
MAX_CRAWL_BYTES = 200 * 2**20
# For the child, the browser and all their processes together.
MAX_MEMORY = 2 * 2**30
MAX_URL_CHARS = 2048
_MAX_LIST = 50
_MAX_ANSWER_BYTES = 10 * 2**20
# The child keeps the time limit itself. This is for its start, and for one that hangs.
_GRACE_SECONDS = 45

DOCUMENT_FORMATS = ("pdf", "docx", "xlsx", "pptx", "csv", "md", "txt")

_CHILD = [sys.executable, "-P", "-m", "deepseek_vision.crawl_child"]
# The child gets nothing else from the environment: no API key, and no proxy settings that would bypass ours.
_ENVIRONMENT = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "PLAYWRIGHT_BROWSERS_PATH",
    "SYSTEMROOT",
    "LOCALAPPDATA",
    "USERPROFILE",
)
_FILE_RE = re.compile(r"(?:page|document)-[0-9]{1,4}\.[a-z]{2,4}")
_DOMAIN_RE = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
_FAILED = "The crawl could not be completed."

# One crawl at a time. Not an asyncio lock, which belongs to one event loop.
_LOCK = threading.Lock()


class CrawlError(DocumentError):
    """User-safe crawl error containing no page content."""


async def crawl(
    url: str,
    out_dir: Path,
    *,
    max_depth: int = 0,
    max_pages: int = 10,
    allowed_domains: list[str] | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    download_documents: bool = False,
    render_js: bool = False,
    timeout: float = 60,
    formats: list[str] | None = None,
) -> dict[str, Any]:
    """Crawl from ``url`` and save pages, and documents if asked for, in ``out_dir`` under names of our own.

    Use a new folder for each crawl: the names repeat, and at a limit an unfinished file can be left in it.

    Returns ``{"items": [...], "warnings": [...]}``. Pages are UTF-8 with a byte order mark, whatever their own
    encoding and ``meta`` tag were. ``include``, ``exclude`` and ``formats`` do not apply to ``url`` itself;
    ``formats`` limits the documents, never the pages. Links to documents are listed for each crawled page, also
    at the last depth. At the time or memory limit, what is finished is returned with a warning.
    """
    request = {
        "url": _checked_url(url),
        "max_depth": _checked_number("max_depth", max_depth, 0, MAX_DEPTH, int),
        "max_pages": _checked_number("max_pages", max_pages, 1, MAX_PAGES, int),
        "allowed_domains": [_checked_domain(domain) for domain in _checked_list("allowed_domains", allowed_domains)],
        "include": _checked_list("include", include),
        "exclude": _checked_list("exclude", exclude),
        "download_documents": bool(download_documents),
        "render_js": bool(render_js),
        "timeout": _checked_number("timeout", timeout, 1, MAX_SECONDS, (int, float)),
        "formats": _checked_list("formats", formats),
        "memory": MAX_MEMORY,
        "out_dir": str(Path(out_dir).resolve(strict=True)),
        "private_hosts": os.environ.get(PRIVATE_HOSTS_ENV_VAR, ""),
    }
    if unknown := set(request["formats"]) - {*DOCUMENT_FORMATS, "html"}:
        raise CrawlError(f"Unknown format {sorted(unknown)[0]!r}. Use some of: {', '.join(DOCUMENT_FORMATS)}.")
    if find_spec("crawl4ai") is None:
        raise CrawlError(
            "Reading web addresses needs the optional 'web' extra. Install it in the project folder with: uv sync --extra web "
            "(and for render_js: uv run --extra web playwright install chromium)."
        )
    while not _LOCK.acquire(blocking=False):
        await asyncio.sleep(0.05)
    try:
        answer = await _run(request)
    finally:
        _LOCK.release()
    return _checked_answer(answer, Path(request["out_dir"]))


async def _run(request: dict[str, Any]) -> bytes:
    """The child's answer. No process of the crawl is left when this returns, fails or is cancelled."""
    work = tempfile.mkdtemp(prefix="dv-crawl-")
    environment = {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}
    environment |= dict.fromkeys(("TMPDIR", "TEMP", "TMP", "CRAWL4_AI_BASE_DIRECTORY"), work)
    environment |= {"CRAWL4AI_NO_CLOUD_NOTICE": "1", "CRAWL4AI_CHROMIUM_SANDBOX": "true"}
    request = request | {"work": work}
    child = None
    try:
        with open(os.path.join(work, "answer"), "w+b") as answer:
            try:
                child = subprocess.Popen(
                    _CHILD,
                    stdin=subprocess.PIPE,  # stays open: the child ends itself when this process is gone
                    stdout=answer,
                    stderr=subprocess.DEVNULL,  # may quote the page
                    env=environment,
                    cwd=work,
                )
                child.stdin.write(json.dumps(request).encode() + b"\n")
                child.stdin.flush()
            except OSError:
                raise CrawlError(_FAILED) from None
            end = time.monotonic() + request["timeout"] + _GRACE_SECONDS
            while child.poll() is None:
                if time.monotonic() > end:
                    raise CrawlError(f"The crawl did not end within {request['timeout']:g} seconds and was stopped.")
                await asyncio.sleep(0.05)
            if child.returncode != 0:
                raise CrawlError(_FAILED)
            answer.seek(0)
            return answer.read(_MAX_ANSWER_BYTES)
    finally:
        # Without an await, because a cancelled task may not get past one.
        if child is not None:
            _end(child, work)
        shutil.rmtree(work, ignore_errors=True)


def _end(child: subprocess.Popen, work: str) -> None:
    """Kill the child and everything it started. The browser runs in a process group of its own."""
    import psutil  # comes with Crawl4AI

    # psutil raises SystemError on macOS for some processes that start or end just then.
    unreadable = (psutil.Error, OSError, SystemError)

    def kill(processes: list[psutil.Process]) -> None:
        for process in processes:
            with contextlib.suppress(*unreadable):
                process.kill()

    started = []
    if child.poll() is None:
        with contextlib.suppress(*unreadable):
            started = psutil.Process(child.pid).children(recursive=True)
        child.kill()
    kill(started)
    child.wait()
    with contextlib.suppress(OSError):
        child.stdin.close()
    # What a child that crashed left behind has no parent any more, but has our folder on its command line.
    orphans = []
    for pid in psutil.pids():
        with contextlib.suppress(*unreadable):
            process = psutil.Process(pid)
            if any(work in argument for argument in process.cmdline()):
                orphans.append(process)
    kill(orphans)
    with contextlib.suppress(*unreadable):
        psutil.wait_procs(started + orphans, timeout=5)


def _checked_answer(data: bytes, out_dir: Path) -> dict[str, Any]:
    """The child read untrusted pages, so its answer is only parsed as JSON, and its file names are checked."""
    try:
        answer = json.loads(data)
        if "error" in answer:
            raise CrawlError(str(answer["error"]))
        for item in answer["items"]:
            if item["file"] is not None:
                if not _FILE_RE.fullmatch(item["file"]):
                    raise ValueError
                status = os.lstat(out_dir / item["file"])
                if not stat.S_ISREG(status.st_mode) or status.st_size != item["size"]:
                    raise ValueError
        return {"items": answer["items"], "warnings": answer["warnings"]}
    except (ValueError, LookupError, TypeError, OSError, RecursionError):
        raise CrawlError(_FAILED) from None


def _checked_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise CrawlError("Invalid web address.")
    url = url.strip().partition("#")[0]
    if len(url) > MAX_URL_CHARS or re.search(r"[\x00-\x20\x7f\\]", url):
        raise CrawlError("Invalid web address.")
    try:
        parts = urlsplit(url)
        host = host_of(url)
        parts.port  # noqa: B018  (raises if it is not a port)
    except ValueError:
        raise CrawlError("Invalid web address.") from None
    if parts.scheme not in ("http", "https"):
        raise CrawlError("Only http and https addresses can be crawled.")
    if parts.username is not None or parts.password is not None:
        raise CrawlError("Web addresses with a user name or password are not supported.")
    if not host:
        raise CrawlError("Invalid web address.")
    return url


def host_of(url: str) -> str:
    """The host of an absolute URL in its ASCII form; ``ValueError`` if it is malformed."""
    host = urlsplit(url).hostname or ""
    return host if host.isascii() else host.encode("idna").decode("ascii")


def _checked_domain(domain: str) -> str:
    try:
        name = domain.strip().lower().removeprefix("*.").encode("idna").decode("ascii")
    except UnicodeError:
        name = ""
    if not _DOMAIN_RE.fullmatch(name):
        raise CrawlError("allowed_domains must hold host names such as 'example.com', without a scheme, port or path.")
    return name


def _checked_list(name: str, values: list[str] | None) -> list[str]:
    values = values or []
    if not isinstance(values, (list, tuple)) or len(values) > _MAX_LIST:
        raise CrawlError(f"{name} must be a list of at most {_MAX_LIST} strings.")
    if not all(isinstance(value, str) and 0 < len(value) <= 300 for value in values):
        raise CrawlError(f"{name} must hold strings of 1 to 300 characters.")
    return list(values)


def _checked_number(name: str, value: Any, low: int, high: int, kinds: Any) -> Any:
    if not isinstance(value, kinds) or isinstance(value, bool) or not low <= value <= high:
        kind = "an integer" if kinds is int else "a number"
        raise CrawlError(f"{name} must be {kind} between {low} and {high}.")
    return value
