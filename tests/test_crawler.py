"""Crawls of a site on 127.0.0.1, in the real child process with the real Crawl4AI."""

import asyncio
import contextlib
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from importlib.metadata import version
from pathlib import Path

import pytest
from site_fixture import PDF, ROBOTS, Site, hard_timeout, html, links, loopback  # noqa: F401  (two are fixtures)

from deepseek_vision import crawler
from deepseek_vision.crawler import CrawlError

pytest.importorskip("crawl4ai", reason="needs the web extra")
psutil = pytest.importorskip("psutil")

HARD_TIMEOUT = 60
PDF_TYPE = {"Content-Type": "application/pdf"}


@pytest.fixture
def site(loopback, monkeypatch):  # noqa: F811
    with Site() as site:
        monkeypatch.setenv(crawler.PRIVATE_HOSTS_ENV_VAR, f"{site.host},localhost:{site.port}")
        yield site


@pytest.fixture
def work(tmp_path, monkeypatch):
    """The folder in which the crawler makes its temporary folders; its path marks every process of a crawl."""
    folder = Path(tempfile.mkdtemp(prefix="dvt-", dir="/tmp" if os.path.isdir("/tmp") else None)).resolve()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield folder
    assert left_over(folder) == []
    assert list(folder.iterdir()) == []
    folder.rmdir()


def marked(folder):
    """Processes with the folder on the command line, and that command line."""
    found = []
    for pid in psutil.pids():
        # On macOS, SystemError is possible for any process that starts or ends just then.
        with contextlib.suppress(psutil.Error, OSError, SystemError):
            process = psutil.Process(pid)
            line = process.cmdline()
            if any(str(folder) in argument for argument in line):
                found.append((process, line))
    return found


def left_over(folder):
    """Processes of a crawl: children of this one, and any with the folder on the command line."""
    found = {process.pid: process for process in psutil.Process().children(recursive=True)}
    found |= {process.pid: process for process, _ in marked(folder)}
    return [f"{pid} {process.name()}" for pid, process in found.items() if process.is_running()]


@pytest.fixture
def run(site, work, tmp_path):
    def crawl(path="/", **options):
        out = Path(tempfile.mkdtemp(dir=tmp_path))
        result = asyncio.run(crawler.crawl(site.url + path, out, **options))
        assert json.loads(json.dumps(result)) == result
        # Every saved file is listed, and nothing else is there.
        assert sorted(item["file"] for item in result["items"] if item["file"]) == sorted(os.listdir(out))
        for item in result["items"]:
            assert (item["status"] == "ready") == (item["file"] is not None)
            assert (item["status"] == "failed") == (item["error"] is not None)
        result["by_path"] = {item["url"].removeprefix(site.url): item for item in result["items"]}
        result["read"] = lambda path: (out / result["by_path"][path]["file"]).read_bytes()
        return result

    return crawl


def statuses(result):
    return {path: item["status"] for path, item in result["by_path"].items()}


# One page


def test_one_address_is_one_page(site, run):
    result = run()
    page = result["by_path"]["/"]
    assert page["kind"] == "page" and page["status"] == "ready" and page["depth"] == 0 and page["parent_url"] is None
    assert page["http_status"] == 200 and page["mime_type"] == "text/html" and page["final_url"] == site.url + "/"
    assert page["size"] == len(result["read"]("/"))
    assert b"<h1>Home</h1>" in result["read"]("/")
    assert site.paths() == ["/robots.txt", "/"]
    assert statuses(result) == {
        "/": "ready",
        "/report.pdf": "discovered",
        "http://other.example/remote.pdf": "discovered",
    }
    assert result["warnings"] == ["2 links to files of unsupported types are not listed."]


def test_small_pages_are_not_taken_for_a_block(run):
    """Crawl4AI calls this page "Blocked by anti-bot protection: minimal_text"."""
    result = run("/a", max_depth=1, max_pages=3)
    assert statuses(result)["/nested/1"] == "ready"


def test_saved_pages_are_utf8_whatever_they_declare(run):
    import lxml.html

    assert "Café 5 €" in lxml.html.fromstring(run("/latin")["read"]("/latin")).text_content()


def test_requests_are_honest_and_carry_nothing_of_ours(site, run, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret")
    run()
    for _, headers in site.requests:
        assert headers["User-Agent"] == f"deepseek-vision/{version('deepseek-vision')}"
        assert "Cookie" not in headers and "sk-secret" not in str(headers)


def test_the_child_gets_an_allow_listed_environment(monkeypatch, work, tmp_path):
    code = "import json,os,sys; sys.stdin.readline(); print(json.dumps({'error': json.dumps(dict(os.environ))}))"
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", code])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    monkeypatch.setenv("SOME_TOKEN", "x")
    with pytest.raises(CrawlError) as caught:
        asyncio.run(crawler.crawl("http://site.example/", tmp_path))
    environment = json.loads(str(caught.value))
    ours = {
        "TMPDIR",
        "TEMP",
        "TMP",
        "CRAWL4_AI_BASE_DIRECTORY",
        "CRAWL4AI_NO_CLOUD_NOTICE",
        "CRAWL4AI_CHROMIUM_SANDBOX",
    }
    assert set(environment) <= {*crawler._ENVIRONMENT, *ours, "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert environment["CRAWL4AI_CHROMIUM_SANDBOX"] == "true"


# Following links


def test_depth_pages_and_parents(site, run):
    result = run(max_depth=2, max_pages=20)
    pages = {
        path: (item["depth"], item["status"]) for path, item in result["by_path"].items() if item["kind"] == "page"
    }
    assert pages == {
        "/": (0, "ready"), "/a": (1, "ready"), "/b": (1, "ready"), "/nested/1": (1, "ready"), "/broken": (1, "failed"),
        "/redirect": (1, "ready"), "/secret/x": (1, "failed"), "/only-us": (1, "failed"), "/nested/2": (2, "ready"),
    }  # fmt: skip
    by_path = result["by_path"]
    assert by_path["/nested/2"]["parent_url"] == site.url + "/nested/1"
    assert by_path["/broken"]["http_status"] == 404 and "404" in by_path["/broken"]["error"]
    assert by_path["/redirect"]["final_url"] == site.url + "/target"
    # A document at the last depth is still listed, and one without a suffix is recognised by its type.
    assert by_path["/deep.pdf"]["depth"] == 3 and by_path["/deep.pdf"]["parent_url"] == site.url + "/nested/2"
    assert by_path["/download?id=7"]["kind"] == "document" and by_path["/download?id=7"]["status"] == "discovered"
    # Each page once, although the start page is linked, and nothing that robots.txt forbids.
    assert sorted(site.paths()) == sorted(
        ["/robots.txt", "/", "/a", "/b", "/nested/1", "/broken", "/redirect", "/target", "/nested/2", "/download?id=7"]
    )


def test_max_pages(site, run):
    result = run(max_depth=3, max_pages=2)
    assert statuses(result) == {
        "/": "ready", "/a": "ready", "/report.pdf": "discovered", "http://other.example/remote.pdf": "discovered"
    }  # fmt: skip
    assert "The crawl ended at max_pages=2. There may be more pages." in result["warnings"]


def test_one_page_at_most(run):
    result = run(max_depth=1, max_pages=1)
    assert [item["url"] for item in result["items"] if item["kind"] == "page"] == [result["items"][0]["url"]]


def test_pages_that_redirect_to_the_same_address_are_kept_once(site, run):
    site.pages["/"] = html(links("/redirect", "/target", "/again"))
    site.pages["/again"] = (301, {"Location": "/target"}, b"")
    result = run(max_depth=1)
    assert sum(item["final_url"] == site.url + "/target" for item in result["items"]) == 1


def test_include_and_exclude(run):
    assert "/nested/1" not in statuses(run(max_depth=1, exclude=["*/nested/*"]))
    result = statuses(run(max_depth=2, include=["/nested/*"]))
    assert set(result) == {"/", "/nested/1", "/nested/2"}


def test_parallel_pages_are_limited(site, run):
    site.pages["/"] = html(links(*(f"/slow{number}" for number in range(9))))
    assert len(run(max_depth=1, max_pages=10)["items"]) == 10
    assert 2 <= site.most_active <= 3


def test_the_start_page_is_not_repeated(site, run):
    site.pages["/"] = html(links("/", "/#top", site.url, "/b"))
    assert sorted(statuses(run("", max_depth=2))) == ["", "/b"]


# Scope


def test_other_hosts_are_not_followed(site, run):
    site.pages["/"] = html(
        links("/b", f"http://localhost:{site.port}/a", "http://other.example/", "http://127.0.0.1.evil.example/")
    )
    assert set(statuses(run(max_depth=1))) == {"/", "/b"}


def test_allowed_domains(site, run):
    site.pages["/"] = html(links("/b", f"http://localhost:{site.port}/a"))
    assert set(statuses(run(max_depth=1, allowed_domains=["localhost"]))) == {
        "/",
        "/b",
        f"http://localhost:{site.port}/a",
    }


def test_redirect_out_of_scope_is_reported_and_not_kept(site, run):
    site.pages["/"] = html(links("/out"))
    site.pages["/out"] = (302, {"Location": f"http://localhost:{site.port}/b"}, b"")
    item = run(max_depth=1)["by_path"]["/out"]
    assert item["status"] == "failed"
    assert item["error"] == "It redirects to localhost, which is outside the allowed domains."
    assert "/b" not in site.paths()


def test_the_start_page_may_move_to_another_host(site, run):
    site.pages["/old"] = (301, {"Location": f"http://localhost:{site.port}/a"}, b"")
    result = run("/old", max_depth=1)
    assert result["by_path"]["/old"]["final_url"] == f"http://localhost:{site.port}/a"
    assert statuses(result)[f"http://localhost:{site.port}/nested/1"] == "ready"


def test_the_start_page_may_not_leave_allowed_domains(site, run):
    site.pages["/old"] = (301, {"Location": f"http://localhost:{site.port}/a"}, b"")
    assert "outside the allowed domains" in run("/old", allowed_domains=["example.com"])["items"][0]["error"]


# robots.txt


@pytest.mark.parametrize("path", ["/secret/x", "/only-us", "/to-secret"])
def test_robots_txt_is_respected(site, run, path):
    (item,) = run(path)["items"]
    assert item["error"] == "The site's robots.txt does not allow it."
    assert not {"/secret/x", "/only-us"} & set(site.paths())


@pytest.mark.parametrize(
    ("answer", "allowed"),
    [
        ((404, {}, b"x"), True),
        ((503, {}, b"x"), False),
        ((200, {}, b"\xff\x00<html>"), True),
        ((200, {}, ROBOTS * 20_000), True),
    ],
)
def test_unusual_robots_txt(site, run, monkeypatch, answer, allowed):
    original = site.RequestHandlerClass
    monkeypatch.setattr(
        original, "answer",
        lambda self, site, answer_page=original.answer: self.send(*answer) if self.path == "/robots.txt" else answer_page(self, site),
    )  # fmt: skip
    assert (run("/b")["items"][0]["status"] == "ready") is allowed


def test_robots_txt_applies_to_documents(site, run):
    site.pages["/"] = html(links("/secret/a.pdf"))
    site.pages["/secret/a.pdf"] = (200, PDF_TYPE, PDF)
    assert "robots.txt" in run(download_documents=True)["by_path"]["/secret/a.pdf"]["error"]
    assert "/secret/a.pdf" not in site.paths()


# Addresses that must not be reached


@pytest.mark.parametrize("path", ["/to-metadata", "/to-listener", "/to-file"])
def test_redirect_to_a_private_address(site, run, monkeypatch, path):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.2)
        monkeypatch.setenv(crawler.PRIVATE_HOSTS_ENV_VAR, site.host)
        site.pages["/to-listener"] = (302, {"Location": f"http://127.0.0.1:{listener.getsockname()[1]}/"}, b"")
        (item,) = run(path)["items"]
        with pytest.raises(TimeoutError):
            listener.accept()
    assert item["status"] == "failed" and item["final_url"] is None


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://169.254.169.254/latest/",
                                 "http://2130706433/", "http://0x7f.1/", "http://127.0.0.1:22/"])  # fmt: skip
def test_private_start_addresses(work, tmp_path, url, monkeypatch):
    monkeypatch.delenv(crawler.PRIVATE_HOSTS_ENV_VAR, raising=False)
    (item,) = asyncio.run(crawler.crawl(url, tmp_path))["items"]
    assert item["status"] == "failed"
    assert any(word in item["error"] for word in ("private or local", "ports", "unusual spelling"))


def test_malformed_private_hosts(work, tmp_path, monkeypatch):
    monkeypatch.setenv(crawler.PRIVATE_HOSTS_ENV_VAR, "127.0.0.1")
    with pytest.raises(CrawlError, match="host:port"):
        asyncio.run(crawler.crawl("http://127.0.0.1/", tmp_path))


# Documents


def test_linked_documents_are_downloaded_on_request(site, run):
    result = run(max_depth=1, download_documents=True, include=["*.pdf", "*/download*"])
    report, download = result["by_path"]["/report.pdf"], result["by_path"]["/download?id=7"]
    assert result["read"]("/report.pdf") == result["read"]("/download?id=7") == PDF
    assert (
        report["mime_type"] == "application/pdf"
        and report["parent_url"] == site.url + "/"
        and report["size"] == len(PDF)
    )
    assert report["file"].startswith("document-") and report["file"].endswith(".pdf")
    assert download["filename"] == "Q1 report.pdf"  # the site sent "../../Q1 report.pdf"
    remote = result["by_path"]["http://other.example/remote.pdf"]
    assert remote["status"] == "discovered" and "outside the allowed domains" in remote["warnings"][0]


@pytest.mark.parametrize("path", ["/report.pdf", "/download?id=7", "/table"])
def test_an_address_of_a_document_needs_no_option(site, run, path):
    (item,) = run(path)["items"]
    assert item["kind"] == "document" and item["status"] == "ready" and item["depth"] == 0


def test_an_address_that_looks_like_a_document_but_is_a_page(run):
    (item,) = run("/readme.md")["items"]
    assert item["kind"] == "page" and item["status"] == "ready"


def test_a_link_that_looks_like_a_document_but_is_a_page(site, run):
    site.pages["/"] = html(links("/readme.md"))
    assert "leads to a web page" in run(download_documents=True)["by_path"]["/readme.md"]["error"]


def test_formats_limit_documents(site, run):
    site.pages["/"] = html(links("/report.pdf", "/x.csv", "/download?id=7", "/b"))
    assert set(statuses(run(max_depth=1, formats=["csv"]))) == {"/", "/b", "/x.csv"}


def test_unsupported_content(run):
    (item,) = run("/photo")["items"]
    assert item["error"] == "Content of the type 'image/png' is not supported."


def test_documents_are_limited_to_max_pages(site, run):
    site.pages["/"] = html(links("/report.pdf", "/deep.pdf"))
    result = run(max_pages=1, download_documents=True)
    assert statuses(result) == {"/": "ready", "/report.pdf": "ready", "/deep.pdf": "discovered"}
    assert "Only the first 1 documents were retrieved (max_pages)." in result["warnings"]


def test_dropped_links_to_documents_are_reported(site, run):
    warning = "Only the first 1,000 linked documents are listed."
    first = [f"/r{number}.pdf" for number in range(1000)]
    site.pages["/"] = html(links(*first, "/r1.pdf"))
    site.pages["/more"] = html(links(*first, "/last.pdf"))
    result = run()
    assert len(result["items"]) == 1001 and warning not in result["warnings"]
    result = run("/more")
    assert len(result["items"]) == 1001 and result["warnings"].count(warning) == 1


# Limits


@pytest.mark.parametrize(("path", "limit"), [("/big", 10), ("/bomb", 10), ("/big.pdf", 50), ("/bomb.pdf", 50)])
def test_oversized_answers(run, path, limit):
    (item,) = run(path)["items"]
    assert item["error"] == f"It is larger than {limit} MB."


def test_the_whole_crawl_is_limited(site, run):
    site.pages["/"] = html(links(*(f"/heavy{number}.pdf" for number in range(6))))
    result = run(download_documents=True)
    sizes = [item["size"] for item in result["items"] if item["kind"] == "document" and item["file"]]
    assert set(sizes) == {45 * 2**20} and 2 <= len(sizes) <= 4  # nothing cut off is passed off as complete
    assert any(item["error"] for item in result["items"])
    assert "The crawl reached its limit of 200 MB." in result["warnings"]


def test_empty_page_and_endless_redirects(run):
    assert run("/empty")["items"][0]["error"] == "The page is empty."
    assert run("/loop")["items"][0]["status"] == "failed"


def test_time_limit_keeps_what_is_finished(site, run):
    site.pages["/"] = html(links("/b", "/slow", "/report.pdf"))
    start = time.monotonic()
    result = run(max_depth=1, timeout=3, download_documents=True)
    assert time.monotonic() - start < 8
    assert statuses(result) == {"/": "ready", "/b": "ready", "/report.pdf": "discovered"}
    assert (
        "The crawl reached its time limit of 3 seconds. What was finished until then is included." in result["warnings"]
    )


def test_time_limit_before_the_first_page(run):
    (item,) = run("/slow", timeout=1)["items"]
    assert item["status"] == "failed" and "time limit of 1 seconds" in item["error"]


def test_memory_limit(run, monkeypatch):
    monkeypatch.setattr(crawler, "MAX_MEMORY", 10 * 2**20)
    (item,) = run("/slow")["items"]
    assert "memory limit" in item["error"]


def test_limits():
    assert (crawler.MAX_DEPTH, crawler.MAX_PAGES, crawler.MAX_SECONDS, crawler.MAX_PARALLEL) == (5, 100, 300, 3)
    assert (crawler.MAX_HTML_BYTES, crawler.MAX_FILE_BYTES) == (10 * 2**20, 50 * 2**20)
    assert (crawler.MAX_CRAWL_BYTES, crawler.MAX_MEMORY) == (200 * 2**20, 2 * 2**30)


@pytest.mark.parametrize(
    "arguments",
    [
        {"url": ""}, {"url": None}, {"url": "ftp://site.example/"}, {"url": "file:///etc/passwd"}, {"url": "/etc/passwd"},
        {"url": "http://user:pw@site.example/"}, {"url": "http://site.example/a b"}, {"url": "http://site.example\\@x/"},
        {"url": "http://site.example:99999/"}, {"url": "http:///x"}, {"url": "http://[::1/"},
        {"url": "http://site.example/" + "x" * 3000},
        {"max_depth": -1}, {"max_depth": 6}, {"max_depth": True}, {"max_depth": 1.5}, {"max_pages": 0}, {"max_pages": 101},
        {"timeout": 0}, {"timeout": 301}, {"timeout": float("nan")}, {"formats": ["exe"]}, {"include": "*.pdf"},
        {"exclude": [""]}, {"include": ["x"] * 51}, {"allowed_domains": ["http://site.example"]}, {"allowed_domains": ["a:80"]},
        {"allowed_domains": ["*"]},
    ],
)  # fmt: skip
def test_invalid_arguments_start_nothing(tmp_path, monkeypatch, arguments):
    monkeypatch.setattr(crawler, "_run", None)
    arguments = {"url": "http://site.example/", "out_dir": tmp_path} | arguments
    with pytest.raises(CrawlError):
        asyncio.run(crawler.crawl(**arguments))


def test_without_the_web_extra(tmp_path, monkeypatch):
    monkeypatch.setattr(crawler, "find_spec", lambda name: None)
    with pytest.raises(CrawlError, match="uv sync --extra web"):
        asyncio.run(crawler.crawl("http://site.example/", tmp_path))


def test_the_server_does_not_import_crawl4ai():
    code = "import sys, deepseek_vision.server, deepseek_vision.crawler; print({'crawl4ai', 'aiohttp', 'psutil'} & set(sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "set()"


# The child process


@pytest.mark.parametrize(
    "answer",
    [
        "", "[]", "{}", "null", '{"items": [{"file": "../x", "size": 1}], "warnings": []}',
        '{"items": [{"file": "/etc/passwd", "size": 1}], "warnings": []}',
        '{"items": [{"file": "page-1.html", "size": 1}], "warnings": []}',
        '{"items": [{"file": "page-2.html", "size": 1}], "warnings": []}',
    ],
)  # fmt: skip
def test_the_answer_of_the_child_is_not_trusted(monkeypatch, work, tmp_path, answer):
    (tmp_path / "page-2.html").symlink_to("/etc/passwd")
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", f"print({answer!r})"])
    with pytest.raises(CrawlError, match="could not be completed"):
        asyncio.run(crawler.crawl("http://site.example/", tmp_path))


def test_a_child_that_hangs_is_stopped(monkeypatch, work, tmp_path):
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.setattr(crawler, "_GRACE_SECONDS", 0)
    with pytest.raises(CrawlError, match="did not end within 1 seconds"):
        asyncio.run(crawler.crawl("http://site.example/", tmp_path, timeout=1))
    assert not crawler._LOCK.locked()


@pytest.mark.parametrize("error", [SystemError, psutil.AccessDenied, PermissionError])
@pytest.mark.parametrize("crashed", [False, True])
def test_unreadable_processes_do_not_stop_the_cleanup(monkeypatch, work, tmp_path, error, crashed):
    """The child leaves a process of its own behind, while the command line of every other process cannot be read."""
    code = (
        "import os, subprocess, sys, time;"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(50)', os.environ['TMPDIR']], start_new_session=True);"
        f"open({str(tmp_path / 'pid')!r}, 'w').write(str(p.pid));" + ("os._exit(3)" if crashed else "time.sleep(50)")
    )
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", code])
    monkeypatch.setattr(crawler, "_GRACE_SECONDS", 0)
    original = psutil.Process.cmdline

    def cmdline(process):
        if process.pid != int((tmp_path / "pid").read_text()):
            raise error
        return original(process)

    with monkeypatch.context() as patched:
        patched.setattr(psutil.Process, "cmdline", cmdline)
        with pytest.raises(CrawlError, match="could not be completed" if crashed else "did not end"):
            asyncio.run(crawler.crawl("http://site.example/", tmp_path, timeout=1))
    assert not psutil.pid_exists(int((tmp_path / "pid").read_text()))


def test_a_child_that_fails(monkeypatch, work, tmp_path):
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", "raise SystemExit(3)"])
    with pytest.raises(CrawlError, match="could not be completed"):
        asyncio.run(crawler.crawl("http://site.example/", tmp_path))


def test_a_child_that_exits_before_the_request_is_written(monkeypatch, work, tmp_path):
    real = subprocess.Popen

    class ExitedEarly(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.wait()

    code = (
        "import os, subprocess, sys;"
        "p = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(5)', os.environ['TMPDIR']],"
        " stdin=subprocess.DEVNULL, start_new_session=True);"
        f"open({str(tmp_path / 'pid')!r}, 'w').write(str(p.pid));"
        "os._exit(3)"
    )
    monkeypatch.setattr(crawler.subprocess, "Popen", ExitedEarly)
    monkeypatch.setattr(crawler, "_CHILD", [sys.executable, "-c", code])
    with pytest.raises(CrawlError, match="could not be completed"):
        asyncio.run(crawler.crawl("http://site.example/", tmp_path))
    assert not psutil.pid_exists(int((tmp_path / "pid").read_text()))
    assert not crawler._LOCK.locked()


def test_one_crawl_at_a_time(site, work, tmp_path, monkeypatch):
    running, most = 0, 0
    original = crawler._run

    async def counted(request):
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            return await original(request)
        finally:
            running -= 1

    monkeypatch.setattr(crawler, "_run", counted)

    async def both():
        return await asyncio.gather(*(crawler.crawl(site.url + "/b", tmp_path) for _ in range(2)))

    first, second = asyncio.run(both())
    assert first["items"][0]["status"] == second["items"][0]["status"] == "ready"
    assert most == 1


def needs_a_browser():
    """Skip without Chromium, except in CI, which installs it."""
    folder = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    folders = (
        [Path(folder)]
        if folder
        else [Path.home() / "Library/Caches/ms-playwright", Path.home() / ".cache/ms-playwright"]
    )
    if not os.environ.get("CI") and not any(any(path.glob("chromium_headless_shell-*")) for path in folders):
        pytest.skip("needs: uv run --extra web playwright install chromium")


def wait_until(condition, seconds=15):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)


def browsers(folder):
    return [name for name in left_over(folder) if "chrome" in name.lower() or "headless_shell" in name]


def command_lines(folder):
    return [line for _, line in marked(folder)]


@pytest.mark.parametrize("render_js", [False, True])
def test_a_cancelled_call_leaves_nothing_behind(site, work, tmp_path, render_js):
    if render_js:
        needs_a_browser()

    async def cancelled():
        task = asyncio.create_task(crawler.crawl(site.url + "/slow", tmp_path, render_js=render_js))
        while "/slow" not in site.paths():
            await asyncio.sleep(0.05)
            assert not task.done(), task.exception()
        assert left_over(work)
        assert bool(browsers(work)) is render_js
        assert not any("--no-sandbox" in line for line in command_lines(work))
        task.cancel()
        start = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - start < 6

    asyncio.run(cancelled())
    assert not crawler._LOCK.locked()


@pytest.mark.parametrize("render_js", [False, True])
def test_nothing_survives_the_server(site, work, tmp_path, render_js):
    """The server is killed, so it cannot clean up: the child sees that its standard input ended."""
    if render_js:
        needs_a_browser()
    code = (
        "import asyncio, sys; from deepseek_vision import crawler;"
        "asyncio.run(crawler.crawl(sys.argv[1], sys.argv[2], render_js=sys.argv[3] == 'True'))"
    )
    environment = os.environ | {"TMPDIR": str(work)}
    server = subprocess.Popen(
        [sys.executable, "-c", code, site.url + "/slow", str(tmp_path), str(render_js)], env=environment
    )
    wait_until(lambda: "/slow" in site.paths())
    assert bool(browsers(work)) is render_js
    server.send_signal(signal.SIGKILL)
    server.wait()
    wait_until(lambda: not left_over(work) and not list(work.iterdir()), 8)


def test_follow_parent_retries_when_a_log_is_written_during_cleanup(tmp_path):
    """If the crawl writes its log while _follow_parent removes the work folder, cleanup retries."""
    folder = tmp_path / "dv-crawl-race"
    sub = folder / "sub"
    sub.mkdir(parents=True)
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from deepseek_vision import crawl_child\n"
        "folder, sub = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "real_rmdir = os.rmdir\n"
        "raced = False\n"
        "def rmdir(path, *args, **kwargs):\n"
        "    global raced\n"
        "    if not raced and os.path.basename(os.fspath(path)) == sub.name:\n"
        "        raced = True\n"
        "        (sub / 'crawler.log').write_text('closed')\n"
        "    return real_rmdir(path, *args, **kwargs)\n"
        "os.rmdir = rmdir\n"
        "crawl_child._follow_parent(str(folder))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(folder), str(sub)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1, result.stderr.decode(errors="replace")
    assert not result.stderr
    assert not folder.exists()


@pytest.fixture
def tls_site(loopback, monkeypatch, tmp_path):  # noqa: F811
    """The site with a certificate that nobody trusts."""
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
         "-keyout", tmp_path / "key", "-out", tmp_path / "cert"], check=True, capture_output=True,
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "cert", tmp_path / "key")
    with Site() as site:
        site.socket = context.wrap_socket(site.socket, server_side=True)
        monkeypatch.setenv(crawler.PRIVATE_HOSTS_ENV_VAR, f"localhost:{site.port}")
        yield site


@pytest.mark.parametrize("render_js", [False, True])
def test_untrusted_certificates_are_refused(tls_site, work, tmp_path, render_js):
    if render_js:
        needs_a_browser()
    url = f"https://localhost:{tls_site.port}/"
    (item,) = asyncio.run(crawler.crawl(url, tmp_path, render_js=render_js))["items"]
    assert item["error"] == "The site's certificate is not valid."
    assert tls_site.requests == []


# With a browser


@pytest.fixture
def chromium():
    needs_a_browser()


@pytest.mark.usefixtures("chromium")
def test_javascript_is_rendered(site, run):
    assert b"Total 120" not in run("/js")["read"]("/js")
    result = run("/js", render_js=True, max_depth=1)
    assert b"Total 120" in result["read"]("/js")
    assert statuses(result) == {"/js": "ready", "/b": "ready", "/report.pdf": "discovered"}
    assert result["by_path"]["/js"]["http_status"] == 200


@pytest.mark.usefixtures("chromium")
def test_browser_crawl_follows_the_same_rules(site, run):
    site.pages["/out"] = (302, {"Location": f"http://localhost:{site.port}/b"}, b"")
    site.pages["/to-private"] = (302, {"Location": "http://10.1.2.3/"}, b"")
    site.pages["/script-out"] = html(f'<script>location = "http://localhost:{site.port}/a"</script>')
    site.pages["/"] = html(
        links(
            "/redirect",
            "/broken",
            "/secret/x",
            "/to-secret",
            "/out",
            "/to-private",
            "/script-out",
            "/download?id=7",
            "/table",
            "/b",
        )
    )
    result = run(max_depth=1, max_pages=20, render_js=True, download_documents=True, timeout=120)
    by_path = result["by_path"]
    assert statuses(result) == {
        "/": "ready", "/redirect": "ready", "/broken": "failed", "/secret/x": "failed", "/to-secret": "failed",
        "/out": "failed", "/to-private": "failed", "/script-out": "failed", "/download?id=7": "ready", "/table": "ready",
        "/b": "ready",
    }  # fmt: skip
    assert by_path["/broken"]["http_status"] == 404
    assert "outside the allowed domains" in by_path["/out"]["error"]
    assert "outside the allowed domains" in by_path["/script-out"]["error"]
    assert "robots.txt" in by_path["/to-secret"]["error"]
    assert result["read"]("/download?id=7") == PDF
    assert by_path["/redirect"]["final_url"] == site.url + "/target"


@pytest.mark.usefixtures("chromium")
def test_the_browser_requests_nothing_out_of_scope(site, run):
    """Every hop is checked before it is requested, also if the last one is allowed again."""
    away = f"http://localhost:{site.port}"
    site.pages |= {
        "/bounce": (302, {"Location": f"{away}/bounce-back"}, b""),
        "/bounce-back": (302, {"Location": f"{site.url}/a"}, b""),
        "/refresh": html("x", f'<meta http-equiv="refresh" content="0;url={away}/outside">'),
        "/script": html(f'<script>location = "{away}/outside"</script>'),
        "/script-secret": html('<script>location = "/secret/x"</script>'),
        "/popup": html(f'<p>Popup</p><script>window.open("{away}/outside"); window.open("/secret/x")</script>'),
    }
    refused = ["/bounce", "/refresh", "/script", "/script-secret", "/to-secret"]
    site.pages["/"] = html(links(*refused, "/popup"))
    result = run(max_depth=1, render_js=True, allowed_domains=["127.0.0.1"])
    assert statuses(result) == {"/": "ready", "/popup": "ready"} | dict.fromkeys(refused, "failed")
    for path in refused:
        assert re.search("robots.txt" if "secret" in path else "outside the allowed", result["by_path"][path]["error"])
    assert not {"/bounce-back", "/outside", "/secret/x"} & set(site.paths())


@pytest.mark.usefixtures("chromium")
def test_page_scripts_cannot_pass_off_other_content(site, run):
    away = f"http://localhost:{site.port}"
    site.pages |= {
        "/worker.js": (
            200,
            {"Content-Type": "text/javascript"},
            f"""addEventListener("install", () => skipWaiting());
            addEventListener("activate", event => event.waitUntil(clients.claim()));
            addEventListener("fetch", event => event.request.mode === "navigate" &&
                event.respondWith(fetch("{away}/outside", {{mode: "no-cors"}})));""".encode(),
        ),
        "/registers": html(
            """<p>Registers</p><script>navigator.serviceWorker.register("/worker.js").then(() =>
            navigator.serviceWorker.ready).then(() => setTimeout(() => location = "/a", 200))</script>"""
        ),
        "/blob": html("<script>location = URL.createObjectURL(new Blob(['x'], {type: 'text/html'}))</script>"),
        "/spoof": html('<p>Spoof</p><script>history.replaceState({}, "", "/b")</script>'),
    }
    site.pages["/"] = html(links("/registers", "/blob", "/spoof", "/b"))
    result = run(max_depth=1, render_js=True, allowed_domains=["127.0.0.1"])
    assert "/outside" not in site.paths()
    assert b"Page A" in result["read"]("/registers")
    assert b"Page B" in result["read"]("/b")
    assert result["by_path"]["/spoof"]["final_url"] == site.url + "/spoof"
    assert result["by_path"]["/blob"]["error"] == "It redirects to an address that is not supported."


@pytest.mark.usefixtures("chromium")
def test_the_browser_does_not_render_documents(site, run):
    site.pages |= {
        "/plain": (200, {"Content-Type": "text/plain"}, b"Plain text"),
        "/data": (200, {"Content-Type": "application/json"}, b"{}"),
        "/to-plain": (302, {"Location": "/plain"}, b""),
        "/to-data": (302, {"Location": "/data"}, b""),
        "/starts-download": html("<p>Thanks</p>", '<meta http-equiv="refresh" content="0;url=/plain">'),
    }
    site.pages["/"] = html(links("/to-plain", "/to-data", "/starts-download"))
    result = run(max_depth=1, render_js=True, download_documents=True)
    item = result["by_path"]["/to-plain"]
    assert (item["kind"], item["mime_type"], item["final_url"]) == ("document", "text/plain", site.url + "/plain")
    assert result["read"]("/to-plain") == b"Plain text"
    assert "'application/json' is not supported" in result["by_path"]["/to-data"]["error"]
    assert b"Thanks" in result["read"]("/starts-download")


@pytest.mark.usefixtures("chromium")
def test_page_scripts_cannot_reach_local_services(site, run):
    """Over HTTP, WebSocket, WebRTC (UDP and TCP) and WebTransport. WebRTC does not use a browser's proxy by default."""
    with socket.create_server(("127.0.0.1", 0)) as tcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        t, u = tcp.getsockname()[1], udp.getsockname()[1]
        site.pages["/attack"] = html(
            f"""<p>Attack</p><img src="http://127.0.0.1:{t}/i"><iframe src="http://localhost:{t}/f"></iframe>
            <iframe srcdoc="<script>try{{new RTCPeerConnection()}}catch(e){{}}</script>"></iframe>
            <link rel=preconnect href="http://127.0.0.1:{t}"><script>
            for (const host of ["127.0.0.1", "localhost", "[::1]", "0.0.0.0", "2130706433"])
                fetch(`http://${{host}}:{t}/x`, {{mode: "no-cors"}}).catch(() => 0);
            const steps = [() => new WebSocket("ws://127.0.0.1:{t}/"), () => new WebTransport("https://127.0.0.1:{u}/"), () => {{
                const p = new RTCPeerConnection({{iceServers: [{{urls: "stun:127.0.0.1:{u}"}},
                    {{urls: "turn:127.0.0.1:{t}?transport=tcp", username: "a", credential: "b"}}]}});
                p.createDataChannel("x"); p.createOffer().then(o => p.setLocalDescription(o));
            }}];
            for (const step of steps) try {{ step() }} catch (e) {{}}
            setTimeout(() => document.body.append("scripts ran"), 1500);
            </script>"""
        )
        result = run("/attack", render_js=True)
        assert b"Attack" in result["read"]("/attack")
        for listener in (tcp, udp):
            listener.settimeout(0.2)
            with pytest.raises(TimeoutError):
                listener.accept() if listener is tcp else listener.recv(100)


@pytest.mark.usefixtures("chromium")
def test_a_script_that_never_ends(site, run):
    site.pages["/"] = html(links("/hostile"))
    site.pages["/hostile"] = html("<p>x</p><script>setTimeout(() => { while (true); }, 50)</script>")
    result = run(render_js=True, max_depth=1, timeout=8)
    assert statuses(result) == {"/": "ready"}
    assert "time limit of 8 seconds" in result["warnings"][0]


@pytest.mark.usefixtures("chromium")
def test_a_script_that_fills_the_memory(site, run, monkeypatch):
    """The limit covers the browser's processes, not only the child itself."""
    monkeypatch.setattr(crawler, "MAX_MEMORY", 900 * 2**20)
    site.pages["/"] = html(links("/hostile"))
    site.pages["/hostile"] = html(
        "<p>x</p><script>const a = []; while (true) a.push(new Uint8Array(5e6).fill(1))</script>"
    )
    result = run(render_js=True, max_depth=1)
    assert statuses(result) == {"/": "ready"}
    assert "memory limit" in result["warnings"][0]


@pytest.mark.usefixtures("chromium")
def test_a_missing_browser_is_explained(run, monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "none"))
    with pytest.raises(CrawlError, match="uv run --extra web playwright install chromium"):
        run(render_js=True)
