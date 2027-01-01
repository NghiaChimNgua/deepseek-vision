"""The child process of ``crawler.py``: the only place that runs Crawl4AI. Request on stdin, answer on stdout."""

import os

if __name__ == "__main__":
    # Crawl4AI and its dependencies print. Only the answer may go to the real standard output.
    _STDOUT = os.dup(1)
    os.dup2(2, 1)

import asyncio
import contextlib
import json
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp
import psutil
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.async_configs import HTTPCrawlerConfig, ProxyConfig
from crawl4ai.async_crawler_strategy import (
    AsyncHTTPCrawlerStrategy,
    AsyncPlaywrightCrawlerStrategy,
)
from crawl4ai.async_dispatcher import SemaphoreDispatcher
from crawl4ai.deep_crawling import BFSDeepCrawlStrategy
from crawl4ai.deep_crawling.filters import FilterChain, URLFilter, URLPatternFilter
from crawl4ai.egress_policy import set_egress_proxy
from crawl4ai.utils import RobotsParser, normalize_url_for_deep_crawl

from . import crawler as limits
from .egress import EgressProxy, parse_private_hosts, split_authority

PAGE_SECONDS = 30
ROBOTS_SECONDS = 10
MAX_ROBOTS_BYTES = 500 * 2**10
MAX_LISTED_DOCUMENTS = 1000
_HTML_TYPES = {"text/html", "application/xhtml+xml"}
_OFFICE = "application/vnd.openxmlformats-officedocument."
_FORMAT_BY_TYPE = {
    "application/pdf": "pdf",
    _OFFICE + "wordprocessingml.document": "docx",
    _OFFICE + "spreadsheetml.sheet": "xlsx",
    _OFFICE + "presentationml.presentation": "pptx",
    "text/csv": "csv",
    "text/markdown": "md",
    "text/plain": "txt",
}
# Servers use these for any file. The format is then found from the content, outside this module.
_ANY_FILE_TYPES = {"application/octet-stream", "binary/octet-stream", "application/force-download", "application/zip"}
_FORMAT_BY_SUFFIX = {f".{name}": name for name in limits.DOCUMENT_FORMATS} | {".markdown": "md"}
_OTHER_FILE_RE = re.compile(
    r"\.(?:7z|apk|avi|bmp|bz2|css|dmg|doc|docm|epub|exe|gif|gz|ico|iso|jar|jpe?g|js|json|m4[av]|mkv|mov|mp[34]|mpe?g|"
    r"msi|od[pst]|ogg|png|ppt|pptm|rar|rss|rtf|svg|tar|tgz|tiff?|wav|web[mp]|wmv|woff2?|xls|xlsm|xml|zip)",
    re.IGNORECASE,
)
_BROWSER_ARGUMENTS = [
    # WebRTC and QUIC use UDP, which would go past the proxy.
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
    # A window that a script opens would not go through Browser.gate.
    "--block-new-web-contents",
    # Nothing but the proxy itself is ever looked up by the browser.
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
]
_NO_WEBRTC = "delete window.RTCPeerConnection; delete window.webkitRTCPeerConnection; delete window.WebTransport;"


class _Failure(Exception):
    """Why a page or document could not be retrieved. The message is safe to show."""

    def __init__(self, message: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class _IsDocument(Exception):
    """A page address that turned out to hold a document of this content type."""


class _Repeated(Exception):
    """A page that was already saved under another address."""


class Crawl:
    """One crawl. ``answer`` can be called at any time, also from another thread, and holds what is finished."""

    def __init__(self, request: dict[str, Any], proxy: EgressProxy) -> None:
        self.request, self.proxy = request, proxy
        self.start = request["url"]
        self.out_dir = Path(request["out_dir"])
        self.pages: list[dict[str, Any]] = []
        self.documents: dict[str, dict[str, Any]] = {}
        self.warnings: list[str] = []
        self.parents: dict[str, tuple[str | None, int]] = {self.start: (None, 0)}
        self.saved_pages: set[str] = set()
        self.other_files: set[str] = set()
        self.unlisted = False
        self.retrieved = 0
        self.robots = RobotsParser()
        self.robots_locks: dict[str, asyncio.Lock] = {}

        host = limits.host_of(self.start).removeprefix("www.")
        self.hosts = {host, f"www.{host}"}
        self.starting = True
        patterns = [URLPatternFilter(request["include"])] if request["include"] else []
        if request["exclude"]:
            patterns.append(URLPatternFilter(request["exclude"], reverse=True))
        self.patterns = FilterChain(patterns)

    def answer(self, stopped: str | None = None) -> dict[str, Any]:
        items = [*self.pages, *self.documents.values()]
        warnings = list(self.warnings)
        if stopped:
            warnings.append(f"{stopped} What was finished until then is included.")
        if not items:
            items.append(self.item(self.start, "page", status="failed", error=stopped or limits._FAILED))
        if self.unlisted:
            warnings.append(f"Only the first {MAX_LISTED_DOCUMENTS:,} linked documents are listed.")
        if self.other_files:
            warnings.append(f"{len(self.other_files)} links to files of unsupported types are not listed.")
        if self.request["max_depth"] and len(self.pages) >= self.request["max_pages"]:
            warnings.append(f"The crawl ended at max_pages={self.request['max_pages']}. There may be more pages.")
        if self.proxy.exhausted or self.retrieved > limits.MAX_CRAWL_BYTES:
            warnings.append(f"The crawl reached its limit of {limits.MAX_CRAWL_BYTES >> 20} MB.")
        return {"items": items, "warnings": warnings}

    def item(self, url: str, kind: str, **values: Any) -> dict[str, Any]:
        parent, depth = self.parents.get(url, (None, 0))
        empty = dict.fromkeys(("final_url", "http_status", "mime_type", "file", "filename", "size", "error"))
        return {"url": url, "parent_url": parent, "depth": depth, "kind": kind, "warnings": [], **empty, **values}

    # Where the crawl may go

    def in_scope(self, url: str) -> bool:
        try:
            host = limits.host_of(url)
        except ValueError:
            return False
        return host in self.hosts or any(
            host == domain or host.endswith(f".{domain}") for domain in self.request["allowed_domains"]
        )

    async def allow(self, url: str) -> None:
        """Raise unless this address, of a link or of a redirect, may be requested."""
        if not _is_plain(url):
            raise _Failure("It redirects to an address that is not supported.")
        if self.starting and not self.request["allowed_domains"]:
            self.hosts.add(limits.host_of(url))  # the start page may live on another host than its address says
        if not self.in_scope(url):
            raise _Failure(f"It redirects to {limits.host_of(url)}, which is outside the allowed domains.")
        site = urlsplit(url)
        async with self.robots_locks.setdefault(site.netloc, asyncio.Lock()):
            if self.robots._get_cached_rules(site.netloc)[0] is None:
                # RobotsParser would fetch it without a size limit, and again for each page if there is none.
                self.robots._cache_rules(
                    site.netloc, await self.fetch_robots(f"{site.scheme}://{site.netloc}/robots.txt")
                )
        if not await self.robots.can_fetch(url, limits.USER_AGENT):
            raise _Failure("The site's robots.txt does not allow it.")

    async def fetch_robots(self, url: str) -> str:
        rules = bytearray()
        try:
            async with (
                asyncio.timeout(ROBOTS_SECONDS),
                aiohttp.ClientSession(proxy=self.proxy.url, headers={"User-Agent": limits.USER_AGENT}) as session,
                session.get(url) as response,
            ):
                if response.status >= 500:
                    return "User-agent: *\nDisallow: /"  # as RFC 9309 demands
                if response.status == 200:
                    async for chunk in response.content.iter_any():
                        rules += chunk
                        if len(rules) > MAX_ROBOTS_BYTES:
                            break
        except (aiohttp.ClientError, OSError, ValueError):
            return ""
        return rules[:MAX_ROBOTS_BYTES].decode("utf-8", "replace")

    # Retrieval

    def http_strategy(self, page: bool, folder: str) -> AsyncHTTPCrawlerStrategy:
        """Crawl4AI's HTTP strategy with a session of ours: every hop is checked, and bodies are limited."""
        crawl = self

        class Response(aiohttp.ClientResponse):
            async def read(self) -> bytes:
                if self._body is None:
                    if self.status >= 400:
                        raise _Failure(f"The server answered with HTTP status {self.status}.", self.status)
                    if page and self.content_type not in _HTML_TYPES:
                        raise _IsDocument(self.content_type)
                    limit = limits.MAX_HTML_BYTES if page else limits.MAX_FILE_BYTES
                    body = bytearray()
                    async for chunk in self.content.iter_any():  # already decompressed
                        body += chunk
                        crawl.count(len(chunk))
                        if len(body) > limit:
                            raise _Failure(f"It is larger than {limit >> 20} MB.", self.status)
                    crawl.count(0)
                    self._body = bytes(body)
                return self._body

        async def check(request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType) -> aiohttp.ClientResponse:
            url = str(request.url)
            await crawl.allow(url)
            try:
                response = await handler(request)
            except aiohttp.ClientError:
                crawl.raise_refusal(url)
                raise
            if response.status in (403, 502):
                crawl.raise_refusal(url)
            return response

        strategy = AsyncHTTPCrawlerStrategy(
            HTTPCrawlerConfig(headers={"User-Agent": limits.USER_AGENT}, downloads_path=folder)
        )
        strategy._session = aiohttp.ClientSession(
            proxy=self.proxy.url, response_class=Response, middlewares=(check,), cookie_jar=aiohttp.DummyCookieJar()
        )
        return strategy

    def raise_refusal(self, url: str) -> None:
        """If the proxy could not or would not connect to the host of ``url``, say why."""
        site = urlsplit(url)
        with contextlib.suppress(ValueError):
            host, port = split_authority(site.netloc)
            if reason := self.proxy.refusals.get((host, port or (443 if site.scheme == "https" else 80))):
                raise _Failure(reason)

    def count(self, size: int) -> None:
        """Raise at the limit of the whole crawl. What the proxy cut off there can look complete."""
        self.retrieved += size
        if self.proxy.exhausted or self.retrieved > limits.MAX_CRAWL_BYTES:
            raise _Failure("The crawl reached its download limit.")

    async def page(self, retrieve: Callable[..., Awaitable[Any]], url: str, config: CrawlerRunConfig) -> Any:
        """Retrieve a page with ``crawl`` of a Crawl4AI strategy, save it and list it."""
        try:
            try:
                response = await asyncio.wait_for(retrieve(url, config=config), PAGE_SECONDS + 5)
                final_url = response.redirected_url or url
                key = normalize_url_for_deep_crawl(final_url, final_url)
                if key in self.saved_pages:
                    raise _Repeated
                data = response.html.removeprefix("\ufeff").encode("utf-8-sig", "replace")
                if len(data) > limits.MAX_HTML_BYTES + 3:
                    raise _Failure(f"It is larger than {limits.MAX_HTML_BYTES >> 20} MB.")
                self.count(0)
                if not response.html.strip():
                    raise _Failure("The page is empty.")
            finally:
                self.starting = False
        except _Repeated:
            raise
        except Exception as error:
            cause = _cause(error)
            if isinstance(cause, _IsDocument) and (item := self.document_item(url, str(cause))):
                self.documents.setdefault(url, item)
                raise
            if isinstance(cause, _IsDocument):
                cause = _Failure(f"Content of the type {str(cause)[:80]!r} is not supported.")
            self.pages.append(self.item(url, "page", status="failed", error=str(cause), http_status=cause.http_status))
            raise
        self.saved_pages.add(key)
        name = f"page-{len(self.pages) + 1}.html"
        (self.out_dir / name).write_bytes(data)
        self.pages.append(
            self.item(
                url,
                "page",
                status="ready",
                final_url=final_url,
                http_status=response.redirected_status_code or response.status_code,
                mime_type="text/html",
                file=name,
                size=len(data),
            )
        )
        response.placeholder_html = True  # else Crawl4AI takes small ordinary pages for an anti-bot block
        return response

    # Documents

    def document_item(self, url: str, mime_type: str | None = None) -> dict[str, Any] | None:
        """The entry for a document that is not retrieved yet; None if its type is not supported."""
        if mime_type is not None and mime_type not in _FORMAT_BY_TYPE and mime_type not in _ANY_FILE_TYPES:
            return None
        return self.item(url, "document", status="discovered", mime_type=mime_type)

    async def note_documents(self, links: dict[str, list[dict[str, str]]], page: str, depth: int) -> None:
        for link in [*links.get("internal", []), *links.get("external", [])]:
            url = link["href"]
            if not _is_plain(url) or not await self.patterns.apply(url):
                continue
            format = _suffix_format(url)
            if format is None:
                if _OTHER_FILE_RE.fullmatch(_suffix(url)) and len(self.other_files) < MAX_LISTED_DOCUMENTS:
                    self.other_files.add(url)
                continue
            if self.request["formats"] and format not in self.request["formats"]:
                continue
            if url not in self.documents and len(self.documents) >= MAX_LISTED_DOCUMENTS:
                self.unlisted = True
                return
            self.parents.setdefault(url, (page, depth))
            self.documents.setdefault(url, self.document_item(url))

    async def fetch_documents(self) -> None:
        wanted = []
        for url, item in list(self.documents.items()):
            format = _FORMAT_BY_TYPE.get(item["mime_type"]) or _suffix_format(url)
            if url == self.start:
                wanted.append(url)
            elif self.request["formats"] and format and format not in self.request["formats"]:
                del self.documents[url]
            elif not self.in_scope(url):
                item["warnings"] = ["It is outside the allowed domains and was not retrieved."]
            elif self.request["download_documents"]:
                wanted.append(url)
        if len(wanted) > self.request["max_pages"]:
            del wanted[self.request["max_pages"] :]
            self.warnings.append(f"Only the first {len(wanted)} documents were retrieved (max_pages).")
        slots = asyncio.Semaphore(limits.MAX_PARALLEL)

        async def fetch(number: int, url: str) -> None:
            async with slots:
                try:
                    changes = await self.document(number, url)
                except Exception as error:
                    cause = _cause(error)
                    changes = {"status": "failed", "error": str(cause), "http_status": cause.http_status}
                self.documents[url] = self.documents[url] | changes

        await asyncio.gather(*(fetch(number, url) for number, url in enumerate(wanted, 1)))

    async def document(self, number: int, url: str) -> dict[str, Any]:
        folder = tempfile.mkdtemp()
        try:
            async with self.http_strategy(page=False, folder=folder) as strategy:
                response = await strategy.crawl(
                    url, config=CrawlerRunConfig(page_timeout=int(self.request["timeout"] * 1000))
                )
            mime_type = response.response_headers.get("Content-Type", "").partition(";")[0].strip().lower() or None
            if mime_type in _HTML_TYPES or not response.downloaded_files:
                raise _Failure("The link leads to a web page, not to a document.", response.status_code)
            # The name comes from the network: it is shown, and only a known suffix is used.
            filename = PurePosixPath(response.downloaded_files[0]).name
            format = _suffix_format(filename) or _FORMAT_BY_TYPE.get(mime_type) or _suffix_format(url) or "bin"
            name = f"document-{number}.{format}"
            shutil.move(response.downloaded_files[0], self.out_dir / name)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return {
            "status": "ready",
            "final_url": response.redirected_url,
            "http_status": response.status_code,
            "mime_type": mime_type,
            "file": name,
            "filename": re.sub(r"[^\w .()-]", "_", unquote(filename))[:120],
            "size": (self.out_dir / name).stat().st_size,
        }

    async def run(self) -> None:
        folder = tempfile.mkdtemp()
        pages = Browser(self) if self.request["render_js"] else self.http_strategy(page=True, folder=folder)
        config = CrawlerRunConfig(
            deep_crawl_strategy=Traversal(self),
            cache_mode=CacheMode.DISABLED,
            prefetch=True,  # only the HTML and its links
            page_timeout=PAGE_SECONDS * 1000,
            verbose=False,
        )
        browser_config = BrowserConfig(user_agent=limits.USER_AGENT, verbose=False)
        retrieve = pages.crawl
        pages.crawl = lambda url, config: self.page(retrieve, url, config)
        async with AsyncWebCrawler(pages, browser_config, base_directory=folder) as web:
            await web.arun(self.start, config=config)
        await self.fetch_documents()


class Browser(AsyncPlaywrightCrawlerStrategy):
    """Crawl4AI's browser strategy, set up for untrusted pages."""

    def __init__(self, crawl: Crawl) -> None:
        self.job = crawl
        config = BrowserConfig(
            headless=True,
            verbose=False,
            ignore_https_errors=False,
            user_agent=limits.USER_AGENT,
            proxy_config=ProxyConfig(server=crawl.proxy.url),
            memory_saving_mode=True,
            extra_args=_BROWSER_ARGUMENTS,
            init_scripts=[_NO_WEBRTC],
        )
        # No channel means chrome-headless-shell: unlike full Chromium, it does not call Google by itself.
        config.chrome_channel = None
        super().__init__(browser_config=config)
        self.set_hook("before_goto", self.gate)
        self.set_hook("before_retrieve_html", self.settle)
        self.refusals: dict[str, Exception] = {}  # by the address of the page
        self.final_urls: dict[str, str] = {}  # the same; a script can change what the browser itself reports
        self.checks: set[asyncio.Task] = set()

    async def gate(self, page: Any, url: str, **_: Any) -> None:
        """Check each address the page itself goes to, redirects included, before it is requested or shown."""
        cdp = await page.context.new_cdp_session(page)
        main_frame = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        has_page = False

        async def check(event: dict[str, Any]) -> None:
            nonlocal has_page
            request = {"requestId": event["requestId"]}
            status = event.get("responseStatusCode")
            try:
                if event["frameId"] != main_frame:
                    pass  # an embedded page is part of this one, like an image
                elif status is None:
                    await self.job.allow(event["request"]["url"])
                elif 200 <= status < 300:
                    headers = {header["name"].lower(): header["value"] for header in event["responseHeaders"]}
                    mime_type = headers.get("content-type", "text/html").partition(";")[0].strip().lower()
                    if mime_type not in _HTML_TYPES:
                        raise _IsDocument(mime_type)
                    has_page = True
                    self.final_urls[url] = event["request"]["url"]
            except Exception as error:
                reason = "Aborted"  # this keeps the page that is shown, such as one that starts a download
                if not (has_page and isinstance(error, _IsDocument)):
                    self.refusals.setdefault(url, error)
                    reason = "BlockedByClient"  # Playwright would wait on after "Aborted"
                await cdp.send("Fetch.failRequest", request | {"errorReason": reason})
            else:
                await cdp.send("Fetch.continueRequest", request)

        def paused(event: dict[str, Any]) -> None:
            task = asyncio.create_task(check(event))
            self.checks.add(task)
            task.add_done_callback(self.checks.discard)
            task.add_done_callback(lambda done: done.cancelled() or done.exception())  # the page may be closed by now

        def navigated(frame: Any) -> None:
            if frame == page.main_frame and frame.url.startswith("blob:"):  # made by a script; not paused
                self.refusals.setdefault(url, _Failure("It redirects to an address that is not supported."))

        page.on("framenavigated", navigated)
        await cdp.send("Network.enable")
        await cdp.send("Network.setBypassServiceWorker", {"bypass": True})  # it could answer in place of the site
        cdp.on("Fetch.requestPaused", paused)
        stages = ("Request", "Response")
        await cdp.send(
            "Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": stage} for stage in stages]}
        )

    async def settle(self, page: Any, **_: Any) -> None:
        """Give scripts time to load their data, but do not insist: some pages never stop loading."""
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=5000)

    async def crawl(self, url: str, config: CrawlerRunConfig, **_: Any) -> Any:
        await self.job.allow(url)
        try:
            response = await super().crawl(url, config)
        except Exception as error:
            if refusal := self.refusals.pop(url, None):
                raise refusal from None
            self.job.raise_refusal(url)
            if "Download is starting" in str(error) or "net::ERR_ABORTED" in str(error):
                raise _IsDocument("application/octet-stream") from None
            raise
        if refusal := self.refusals.pop(url, None):
            raise refusal
        response.redirected_url = self.final_urls.pop(url, response.redirected_url)
        if response.redirected_url != url:
            await self.job.allow(response.redirected_url)
        status = response.redirected_status_code or response.status_code
        if status >= 400:
            self.job.raise_refusal(response.redirected_url)
            raise _Failure(f"The server answered with HTTP status {status}.", status)
        return response


class Scope(URLFilter):
    """The links that are followed as pages."""

    def __init__(self, crawl: Crawl) -> None:
        super().__init__()
        self.job = crawl

    def apply(self, url: str) -> bool:
        is_file = _suffix_format(url) is not None or _OTHER_FILE_RE.fullmatch(_suffix(url)) is not None
        return not is_file and _is_plain(url) and self.job.in_scope(url)


class Traversal(BFSDeepCrawlStrategy):
    """Crawl4AI's breadth-first traversal, which also notes documents and where each link was found."""

    def __init__(self, crawl: Crawl) -> None:
        self.job = crawl
        super().__init__(
            max_depth=crawl.request["max_depth"],
            max_pages=crawl.request["max_pages"],
            include_external=True,  # Scope decides
            filter_chain=FilterChain([Scope(crawl), *crawl.patterns.filters]),
            # The default dispatcher waits while the computer is short of memory, for up to ten minutes.
            dispatcher=SemaphoreDispatcher(limits.MAX_PARALLEL, limits.MAX_PARALLEL),
        )

    async def can_process_url(self, url: str, depth: int) -> bool:
        return await self.filter_chain.apply(url)  # the original also refuses hosts without a dot, like localhost

    async def link_discovery(self, result, source_url, current_depth, visited, next_level, depths) -> None:
        # The traversal itself does not count the start page, or a page's address after redirects, as visited.
        for url in (source_url, result.redirected_url or source_url):
            visited.add(normalize_url_for_deep_crawl(url, url))
        await self.job.note_documents(result.links, source_url, current_depth + 1)
        await super().link_discovery(result, source_url, current_depth, visited, next_level, depths)
        for url, parent in next_level:
            self.job.parents.setdefault(url, (parent, depths[url]))
        result.html = ""  # saved already


def _suffix(url: str) -> str:
    with contextlib.suppress(ValueError):
        return PurePosixPath(unquote(urlsplit(url).path)).suffix.lower()
    return ""


def _suffix_format(url: str) -> str | None:
    return _FORMAT_BY_SUFFIX.get(_suffix(url))


def _is_plain(url: str) -> bool:
    """Whether a link is an ordinary web address: no other scheme, no credentials, not oversized."""
    try:
        site = urlsplit(url)
        return (
            site.scheme in ("http", "https")
            and "@" not in site.netloc
            and bool(site.hostname)
            and len(url) <= limits.MAX_URL_CHARS
        )
    except ValueError:
        return False


def _cause(error: BaseException) -> _Failure | _IsDocument:
    """Our own exception, which Crawl4AI may have wrapped, or a safe description of a foreign one."""
    text = f"{type(error).__name__}: {error}"
    seen: BaseException | None = error
    while seen is not None:
        if isinstance(seen, (_Failure, _IsDocument)):
            return seen
        seen = seen.__cause__ or seen.__context__
    if re.search(r"certificate|ERR_CERT|ERR_SSL", text, re.IGNORECASE):
        return _Failure("The site's certificate is not valid.")
    if re.search(r"time(?:d )?out", text, re.IGNORECASE):
        return _Failure("The server did not answer in time.")
    return _Failure("It could not be retrieved.")


# The process


# psutil raises SystemError on macOS for some processes that start or end just then. The limits must go on.
_UNREADABLE = (psutil.Error, OSError, SystemError)


def _descendants() -> list[psutil.Process]:
    with contextlib.suppress(*_UNREADABLE):
        return psutil.Process().children(recursive=True)
    return []


def _memory() -> int:
    total = 0
    for process in [psutil.Process(), *_descendants()]:
        with contextlib.suppress(*_UNREADABLE):
            total += process.memory_info().rss
    return total


_ending = threading.Lock()


def _kill_descendants() -> None:
    for _ in range(20):
        processes = _descendants()
        if not processes:
            break
        for process in processes:
            with contextlib.suppress(*_UNREADABLE):
                process.kill()
        psutil.wait_procs(processes, timeout=1)


def _finish(answer: dict[str, Any]) -> None:
    """Kill the browser, write the answer and end this process. Only the first call counts."""
    _ending.acquire()
    _kill_descendants()
    with os.fdopen(_STDOUT, "wb") as stdout:
        stdout.write(json.dumps(answer).encode())
    os._exit(0)


def _watch(crawl: Crawl) -> None:
    """End the crawl at its limits, also while the event loop is stuck."""
    end = time.monotonic() + crawl.request["timeout"]
    memory = crawl.request["memory"]
    while True:
        if time.monotonic() > end:
            _finish(crawl.answer(f"The crawl reached its time limit of {crawl.request['timeout']:g} seconds."))
        if _memory() > memory:
            _finish(crawl.answer(f"The crawl reached its memory limit of {memory / 2**30:g} GB."))
        time.sleep(0.2)


def _follow_parent(work: str) -> None:
    """Standard input ends when the server ends, however that happens. Then nobody else cleans up."""
    sys.stdin.buffer.read()
    _ending.acquire()
    _kill_descendants()
    for _ in range(50):  # the crawl still writes its log
        shutil.rmtree(work, ignore_errors=True)
        if not os.path.exists(work):
            break
        time.sleep(0.1)
    os._exit(1)


async def _main(request: dict[str, Any]) -> dict[str, Any]:
    try:
        private_hosts = parse_private_hosts(request["private_hosts"])
    except ValueError:
        return {"error": f"{limits.PRIVATE_HOSTS_ENV_VAR} must hold host:port pairs separated by commas."}
    async with EgressProxy(limits.MAX_CRAWL_BYTES, private_hosts) as proxy:
        set_egress_proxy(proxy.url)
        crawl = Crawl(request, proxy)
        threading.Thread(target=_watch, args=(crawl,), daemon=True).start()
        try:
            await crawl.run()
        except Exception as error:
            if request["render_js"] and "Executable doesn't exist" in str(error):
                return {
                    "error": "render_js needs a browser. Install it in the project folder with: "
                    "uv run --extra web playwright install chromium"
                }
            if request["render_js"] and not crawl.pages:
                return {"error": "The browser could not be started with its sandbox. Try without render_js."}
            raise
        return crawl.answer()


if __name__ == "__main__":
    _request = json.loads(sys.stdin.buffer.readline())
    threading.Thread(target=_follow_parent, args=(_request["work"],), daemon=True).start()
    try:
        _answer = asyncio.run(_main(_request))
    except Exception:
        _answer = {"error": limits._FAILED}
    _finish(_answer)
