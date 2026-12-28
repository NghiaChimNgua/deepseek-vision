"""PDFium runs in a child process with a time and a memory limit, because a tiny PDF can exhaust both."""

import os
import subprocess
import sys
import time

import pytest
from fixtures import make_finance_pdf, make_hostile_pdf
from mcp import Client, StdioServerParameters

from deepseek_vision import pdf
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
        "print('{\"result\": [1, {\"SECRET\": 2}]}')",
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
