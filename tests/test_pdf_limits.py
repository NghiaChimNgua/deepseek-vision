"""PDFium runs in a child process with a time and a memory limit, because a tiny PDF can exhaust both."""

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest
from fixtures import make_finance_pdf, make_hostile_pdf, make_trade_pdf
from mcp import Client, StdioServerParameters
from reportlab.pdfgen import canvas

from deepseek_vision import pdf, server
from deepseek_vision.pdf import DocumentError, extract_pages, render_contact_sheet, render_page

MB = 2**20
OPERATIONS = {
    "extract_pages": extract_pages,
    "render_contact_sheet": render_contact_sheet,
    "render_page": lambda path: render_page(path, 1),
}


@pytest.fixture
def children(monkeypatch):
    """Every child process started by the test."""
    started = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.options = kwargs
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return started


def assert_usable(tmp_path, monkeypatch, children):
    """The failed child is gone, the lock is free, and the next call works with the normal limits."""
    assert children and all(child.returncode is not None for child in children)
    assert not pdf._PDFIUM_LOCK.locked()
    monkeypatch.undo()
    assert extract_pages(make_finance_pdf(tmp_path / "normal.pdf"))[0] == 2


def replace_child(monkeypatch, code):
    monkeypatch.setattr(pdf, "_CHILD", [sys.executable, "-c", code])


def test_limits():
    assert (pdf.MAX_SECONDS, pdf.MAX_MEMORY) == (20, 2**30)
    assert (pdf.MAX_TEXT_CHARS, pdf.MAX_PAGE_CHARS) == (20_000_000, 200_000)


@pytest.mark.skipif(pdf.resource is None, reason="no memory limit on this platform")
@pytest.mark.parametrize("operation", OPERATIONS)
def test_nested_forms_stop_at_the_memory_limit(tmp_path, monkeypatch, children, operation):
    monkeypatch.setattr(pdf, "MAX_MEMORY", 256 * MB)
    with pytest.raises(DocumentError, match=r"more than 0\.25 GB of memory.*fewer pages"):
        OPERATIONS[operation](make_hostile_pdf(tmp_path / "bomb.pdf", "bomb"))
    assert_usable(tmp_path, monkeypatch, children)


@pytest.mark.parametrize("kind", ["bomb", "hang"])
@pytest.mark.parametrize("operation", ["render_contact_sheet", "render_page"])
def test_a_stuck_render_stops_at_the_time_limit(tmp_path, monkeypatch, children, operation, kind):
    monkeypatch.setattr(pdf, "MAX_SECONDS", 0.3)
    with pytest.raises(DocumentError, match=r"longer than 0\.3 seconds.*fewer pages"):
        OPERATIONS[operation](make_hostile_pdf(tmp_path / "hostile.pdf", kind))
    assert_usable(tmp_path, monkeypatch, children)


def test_the_parent_kills_a_child_that_does_not_stop_itself(tmp_path, monkeypatch, children):
    monkeypatch.setattr(pdf, "MAX_SECONDS", 0.1)
    monkeypatch.setattr(pdf, "_GRACE_SECONDS", 0.1)
    replace_child(monkeypatch, "import time; time.sleep(600)")
    with pytest.raises(DocumentError, match="longer than"):
        extract_pages(tmp_path / "a.pdf")
    assert_usable(tmp_path, monkeypatch, children)


@pytest.mark.parametrize(
    "code",
    [
        "import os; os.abort()",
        "raise SystemExit(1)",
        "print('SECRET', file=__import__('sys').stderr); raise ValueError('SECRET')",
        "",
        "print('SECRET')",
        "print('[1]')",
        "print('{}')",
        'print(\'{"result": [1, {"SECRET": 2}]}\')',
    ],
)
@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_failed_child_is_a_clean_error(tmp_path, monkeypatch, children, capfd, operation, code):
    replace_child(monkeypatch, code)
    with pytest.raises(DocumentError, match=r"^The PDF could not be processed\.$"):
        OPERATIONS[operation](tmp_path / "a.pdf")
    assert "SECRET" not in "".join(capfd.readouterr())
    assert_usable(tmp_path, monkeypatch, children)


def test_the_child_is_isolated(tmp_path, monkeypatch, children):
    path = make_finance_pdf(tmp_path / "a.pdf")
    for name in ("pypdfium2.py", "json.py", "deepseek_vision.py"):
        (tmp_path / name).write_text("open('LOADED', 'w'); raise SystemExit(3)")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-SECRET")
    assert extract_pages(path)[0] == 2
    assert not (tmp_path / "LOADED").exists()
    (child,) = children
    assert "sk-SECRET" not in str(child.options) + str(child.args)
    assert "DEEPSEEK_API_KEY" not in child.options["env"]
    assert child.options["stdin"] == child.options["stderr"] == subprocess.DEVNULL
    assert not child.options.get("shell")


@pytest.mark.skipif(pdf.resource is None, reason="no memory limit on this platform")
def test_the_memory_of_the_server_does_not_count(tmp_path, monkeypatch):
    # Linux hands the peak memory of the parent to a new process in ru_maxrss.
    ballast = bytearray(b"x") * (400 * MB)
    monkeypatch.setattr(pdf, "MAX_MEMORY", 256 * MB)
    assert extract_pages(make_finance_pdf(tmp_path / "a.pdf"))[0] == 2
    assert len(ballast) == 400 * MB


@pytest.mark.skipif(os.name != "posix", reason="uses signals")
def test_the_child_ends_by_itself_when_the_server_dies(tmp_path):
    path = make_hostile_pdf(tmp_path / "hang.pdf", "hang")
    code = f"""if True:
        import subprocess
        from deepseek_vision import pdf
        class Announced(subprocess.Popen):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                print(self.pid, flush=True)
        subprocess.Popen = Announced
        pdf.MAX_SECONDS = 1
        pdf.render_page({str(path)!r}, 1)
    """
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as parent:
        child = int(parent.stdout.readline())
        parent.kill()
    for _ in range(600):  # up to a minute, for a busy machine
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(child, 9)
    pytest.fail("the child was still running")


@pytest.mark.anyio
async def test_the_real_server_survives_hostile_files(tmp_path):
    make_hostile_pdf(tmp_path / "bomb.pdf", "bomb")
    make_hostile_pdf(tmp_path / "hang.pdf", "hang")
    make_finance_pdf(tmp_path / "good.pdf")
    code = "from deepseek_vision import pdf, server; pdf.MAX_SECONDS = 3; pdf.MAX_MEMORY = 2**28; server.main()"
    parameters = StdioServerParameters(
        command=sys.executable, args=["-c", code], env={"DEEPSEEK_VISION_ROOT": str(tmp_path)}
    )
    quotes = [{"quote": "Total Due: $23,480.00", "page": 2}]
    async with Client(parameters) as client:
        for tool, arguments in (
            ("verify_quotes", {"path": "bomb.pdf", "quotes": quotes}),
            ("extract_document", {"path": "bomb.pdf"}),
            ("render_contact_sheet", {"path": "bomb.pdf"}),
            ("render_page_zoom", {"path": "bomb.pdf", "page": 1}),
            ("render_page_zoom", {"path": "hang.pdf", "page": 1}),
        ):
            result = await client.call_tool(tool, arguments)
            assert result.is_error
            assert "was stopped" in result.content[0].text
        result = await client.call_tool("verify_quotes", {"path": "good.pdf", "quotes": quotes})
    assert result.structured_content["results"][0]["status"] == "verified"


def test_text_over_the_limit_is_refused_and_never_cut(tmp_path, monkeypatch, children):
    path = make_trade_pdf(tmp_path / "trade.pdf")
    _, texts, _ = extract_pages(path)
    size = sum(map(len, texts.values()))
    monkeypatch.setattr(pdf, "MAX_TEXT_CHARS", size)
    assert extract_pages(path) == (3, texts, [])  # exactly at the limit
    monkeypatch.setattr(pdf, "MAX_TEXT_CHARS", size - 1)
    with pytest.raises(DocumentError, match=f"more than {size - 1:,} characters.*fewer pages.*split the PDF"):
        extract_pages(path)
    assert extract_pages(path, "1-2") == (3, {1: texts[1], 2: texts[2]}, [])  # only the selected pages count
    assert_usable(tmp_path, monkeypatch, children)


def test_extraction_stops_at_the_page_that_passes_the_text_limit(tmp_path, monkeypatch):
    path = make_trade_pdf(tmp_path / "trade.pdf")
    limit = len(extract_pages(path, "1")[1][1])
    read = []
    original = pdf.pdfium.PdfTextPage.get_text_range
    monkeypatch.setattr(pdf.pdfium.PdfTextPage, "get_text_range", lambda self: read.append(original(self)) or read[-1])
    with pytest.raises(DocumentError, match="characters of text"):
        pdf._extract_pages(path, None, limit)  # in this process, where the patch applies
    assert len(read) == 2  # of 3 pages


@pytest.mark.anyio
async def test_the_real_server_refuses_too_much_text(tmp_path):
    limit = sum(map(len, extract_pages(make_finance_pdf(tmp_path / "at_limit.pdf"))[1].values()))
    trade = extract_pages(make_trade_pdf(tmp_path / "over.pdf"))[1]
    assert len(trade[1]) <= limit < sum(map(len, trade.values()))
    code = f"from deepseek_vision import pdf, server; pdf.MAX_TEXT_CHARS = {limit}; server.main()"
    parameters = StdioServerParameters(
        command=sys.executable, args=["-c", code], env={"DEEPSEEK_VISION_ROOT": str(tmp_path)}
    )
    quotes = [{"quote": "Total Due: $23,480.00", "page": 2}]
    async with Client(parameters) as client:
        for tool, arguments in (("verify_quotes", {"quotes": quotes}), ("extract_document", {})):
            result = await client.call_tool(tool, {"path": "over.pdf"} | arguments)
            assert result.is_error
            assert f"more than {limit:,} characters of text" in result.content[0].text
        # Fewer pages pass this limit and reach the check of the missing key, before any request.
        result = await client.call_tool("extract_document", {"path": "over.pdf", "pages": "1"})
        assert "DEEPSEEK_API_KEY" in result.content[0].text
        result = await client.call_tool("verify_quotes", {"path": "at_limit.pdf", "quotes": quotes})
    assert result.structured_content["results"][0]["status"] == "verified"


def make_long_page_pdf(path, chars):
    """Page 1 is ordinary, page 2 holds exactly this many characters."""
    c = canvas.Canvas(str(path), invariant=1)
    c.drawString(10, 700, "Total due $5.00")
    c.showPage()
    c.setFont("Helvetica", 1)
    count = chars // 1000  # lines of 1,000 characters with their line break, which the last line does not have
    lines = ["Total due $5.00 SECRET ".ljust(998, "x"), *["x" * 998] * (count - 2), "x" * (chars - (count - 1) * 1000)]
    for number, line in enumerate(lines):
        c.drawString(10, 700 - 2 * number, line)
    c.showPage()
    c.save()
    return path


def test_a_page_over_the_limit_is_refused_and_never_cut(tmp_path, monkeypatch, children):
    total, texts, _ = extract_pages(make_long_page_pdf(tmp_path / "at_limit.pdf", 200_000))
    assert (total, len(texts[2])) == (2, 200_000)
    over = make_long_page_pdf(tmp_path / "over.pdf", 200_001)
    for pages in (None, "2"):
        with pytest.raises(DocumentError, match=r"^Page 2 holds more than 200,000 characters.*pages.*remove") as error:
            extract_pages(over, pages)
        assert "SECRET" not in str(error.value)
    assert extract_pages(over, "1") == (2, {1: texts[1]}, [])  # a page that is not selected does not count
    assert_usable(tmp_path, monkeypatch, children)


def test_the_page_limit_is_reported_before_the_total(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf, "MAX_TEXT_CHARS", 100)
    with pytest.raises(DocumentError, match="^Page 2 holds more than"):
        extract_pages(make_long_page_pdf(tmp_path / "over.pdf", 200_001))


@pytest.mark.anyio
async def test_the_real_server_refuses_a_page_with_too_much_text(tmp_path):
    make_long_page_pdf(tmp_path / "over.pdf", 200_001)
    make_long_page_pdf(tmp_path / "at_limit.pdf", 200_000)
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "deepseek_vision.server"], env={"DEEPSEEK_VISION_ROOT": str(tmp_path)}
    )
    quotes = [{"quote": "Total due $5.00", "page": 2}]
    async with Client(parameters) as client:

        async def error(tool, **arguments):
            result = await client.call_tool(tool, arguments)
            assert result.is_error and "SECRET" not in result.content[0].text
            return result.content[0].text

        assert "Page 2 holds more than 200,000 characters" in await error(
            "verify_quotes", path="over.pdf", quotes=quotes
        )
        assert "Page 2 holds more than 200,000 characters" in await error("extract_document", path="over.pdf")
        # Without that page, the call reaches the check of the missing key, before any request.
        assert "DEEPSEEK_API_KEY" in await error("extract_document", path="over.pdf", pages="1")
        # A page at the limit is read; the limit of one request, which includes the page tags, then applies.
        assert "The selected pages hold" in await error("extract_document", path="at_limit.pdf", pages="2")
        result = await client.call_tool("verify_quotes", {"path": "at_limit.pdf", "quotes": quotes})
    assert result.structured_content["results"][0]["status"] == "verified"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["render_page_zoom", "render_contact_sheet", "read_source"])
async def test_a_cancelled_call_ends_its_child_and_leaves_the_queue(tmp_path, monkeypatch, children, tool):
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    make_finance_pdf(tmp_path / "a.pdf")
    replace_child(monkeypatch, "import time; time.sleep(600)")
    monkeypatch.setattr(pdf, "MAX_SECONDS", 3)
    arguments = {"path": "a.pdf"} | ({"page": 1} if tool == "render_page_zoom" else {})
    calls = [asyncio.create_task(server.mcp.call_tool(tool, arguments)) for _ in range(2)]
    while not children:
        await asyncio.sleep(0.01)
    started = time.monotonic()
    for call in calls:
        call.cancel()
    await asyncio.gather(*calls, return_exceptions=True)
    while pdf._PDFIUM_LOCK.locked() or children[0].returncode is None:
        assert time.monotonic() - started < 2
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.3)
    assert len(children) == 1  # the waiting calls never started one
    assert_usable(tmp_path, monkeypatch, children)


@pytest.mark.skipif(os.name != "posix", reason="uses a hostile file that only the parent can stop in time")
def test_the_server_ends_soon_when_its_input_ends_during_a_render(tmp_path):
    make_hostile_pdf(tmp_path / "hang.pdf", "hang")
    environment = os.environ | {"DEEPSEEK_VISION_ROOT": str(tmp_path)}
    command = [sys.executable, "-m", "deepseek_vision.server"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment) as process:

        def send(method, **message):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method} | message).encode() + b"\n")
            process.stdin.flush()

        client = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
        send("initialize", id=1, params=client)
        process.stdout.readline()
        send("notifications/initialized")
        send("tools/call", id=2, params={"name": "render_page_zoom", "arguments": {"path": "hang.pdf", "page": 1}})
        time.sleep(1)
        started = time.monotonic()
        process.stdin.close()
        try:
            assert process.wait(15) == 0
        finally:
            process.kill()
    assert time.monotonic() - started < 5
