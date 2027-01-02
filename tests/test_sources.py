"""Paths, source IDs, URLs and folders, with stubs in place of the crawler and the parsers."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
import unicodedata
import zipfile
from pathlib import Path

import httpx2
import pytest
from fixtures import make_finance_pdf
from mcp import Client

from deepseek_vision import deepseek, server, sources
from deepseek_vision.documents import Document, Part, Span
from deepseek_vision.pdf import DocumentError, page_ranges

pytestmark = pytest.mark.anyio

ROWS = "Item | Amount\nWidgets | 1000\nFreight | 250.5\nTotal | 1250.5"
SHEET = Part(
    'sheet "Q1"',
    ROWS,
    [
        Span(24, 28, "B2", {}),
        Span(39, 44, "B3", {}),
        Span(53, 59, "B4", {"formula": "=SUM(B2:B3)", "number_format": "0.00"}),
    ],
)


@pytest.fixture
def root(monkeypatch, tmp_path):
    folder = tmp_path / "root"
    folder.mkdir()
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(folder))
    monkeypatch.setattr(sources, "_known", {})
    return folder


@pytest.fixture
def parsed(monkeypatch):
    """Every format but PDF reads as SHEET."""
    monkeypatch.setattr(
        sources, "read_document", lambda path, format, pages: Document(1, {1: SHEET}, ["parser warning"])
    )


@pytest.fixture
def web(monkeypatch, root):
    """A crawler that returns state["items"] and writes their "content"."""
    state = {"items": [], "calls": [], "warnings": []}

    async def crawl(url, out_dir, **options):
        state["calls"].append((url, options))
        items = []
        for index, item in enumerate(state["items"]):
            item = dict(item)
            if "content" in item:
                item["file"] = f"{index}.bin"
                (out_dir / item["file"]).write_bytes(item.pop("content"))
            items.append(item)
        return {"items": items, "warnings": state["warnings"]}

    module = types.ModuleType("deepseek_vision.crawler")
    module.crawl = crawl
    monkeypatch.setitem(sys.modules, "deepseek_vision.crawler", module)
    return state


def item(url, content=None, *, kind="page", status="ready", depth=0, parent=None, mime="text/html", **extra):
    content = {} if content is None else {"content": content}
    return {
        "url": url, "final_url": url, "parent_url": parent, "depth": depth, "kind": kind, "status": status,
        "http_status": 200, "mime_type": mime, "error": None, "warnings": [],
    } | content | extra  # fmt: skip


def make_zip(path, *names):
    with zipfile.ZipFile(path, "w") as archive:
        for name in ("[Content_Types].xml", *names):
            archive.writestr(name, "x")
    return path


async def call(name, **arguments):
    async with Client(server.mcp) as client:
        result = await client.call_tool(name, arguments)
    if result.is_error:
        raise DocumentError(result.content[0].text)
    return result.structured_content


# --- detection ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content", "mime", "expected"),
    [
        ("a.csv", b"a,b", None, "csv"),
        ("a.TXT", b"PKI and %PDF- are words", None, "txt"),
        ("a.md", b"# x", None, "md"),
        ("a.htm", b"<p>x", None, "html"),
        ("a.txt", "xin chào".encode("utf-16"), None, "txt"),
        ("a", b"%PDF-1.7", None, "pdf"),
        ("a", b"a,b", "text/csv; charset=utf-8", "csv"),
        ("a.csv", b"a,b", "text/plain", "csv"),
        ("a.csv", b"<html>", "text/html", "html"),
        ("a.pdf", b"junk\n%PDF-1.7", "application/pdf", "pdf"),
    ],
)
def test_detects(tmp_path, name, content, mime, expected):
    file = tmp_path / "file"
    file.write_bytes(content)
    assert sources._detect(file, name, mime) == expected


@pytest.mark.parametrize(
    ("name", "content", "mime", "message"),
    [
        ("a.txt", b"%PDF-1.7", None, "labelled as txt, but its content is pdf"),
        ("a.docx", b"hello", None, "labelled as docx, but its content is something else"),
        ("a.pdf", b"<html>login", None, "labelled as pdf"),
        ("a.csv", b"\x00\x01", None, "labelled as csv"),
        ("a.doc", b"\xd0\xcf\x11\xe0", None, "password-protected or old Office"),
        ("a.xlsx", b"\xd0\xcf\x11\xe0", None, "password-protected or old Office"),
        ("a.docm", b"PK\x03\x04", None, "macros"),
        ("a.png", b"\x89PNG", None, "Supported formats: pdf, docx, xlsx, pptx, html, csv, md, txt"),
        ("a", b"hello", None, "Supported formats"),
        ("a.zip", b"PK\x03\x04", None, "Supported formats"),
    ],
)
def test_refuses(tmp_path, name, content, mime, message):
    file = tmp_path / "file"
    file.write_bytes(content)
    with pytest.raises(DocumentError, match=message):
        sources._detect(file, name, mime)


def test_office_files_are_told_apart_by_content(tmp_path):
    book = make_zip(tmp_path / "book", "xl/workbook.xml")
    assert sources._detect(book, "download") == "xlsx"
    with pytest.raises(DocumentError, match="labelled as docx, but its content is xlsx"):
        sources._detect(book, "a.docx")
    with zipfile.ZipFile(tmp_path / "deck", "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("ppt/presentation.xml", "x")
        archive.write(book, "ppt/embeddings/book.xlsx")
    assert sources._detect(tmp_path / "deck", "a.pptx") == "pptx"
    # Word for the web numbers the main part.
    assert sources._detect(make_zip(tmp_path / "text", "word/document2.xml"), "a.docx") == "docx"
    with pytest.raises(DocumentError, match="labelled as xlsx, but its content is docx"):
        sources._detect(tmp_path / "text", "a.xlsx")


# --- local files --------------------------------------------------------------


async def test_office_file_extraction_has_cells_and_arithmetic(root, parsed, monkeypatch):
    make_zip(root / "q.xlsx", "xl/workbook.xml")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    requests = []

    def cite(value, quote):
        return {"value": value, "page": 1, "quote": quote}

    answer = {
        "calculations": [
            {
                "name": "total",
                "operation": "sum",
                "operands": [cite("1000", "Widgets | 1000"), cite("250.5", "Freight | 250.5")],
                "result": cite("1250.5", "Total | 1250.5"),
            }
        ]
    }

    def handler(request):
        requests.append(json.loads(request.content)["messages"])
        choice = {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
        return httpx2.Response(200, json={"model": "served", "choices": [choice]})

    client = httpx2.AsyncClient
    monkeypatch.setattr(
        deepseek.httpx2, "AsyncClient", lambda **kw: client(**kw | {"transport": httpx2.MockTransport(handler)})
    )
    result = await call("extract_document", path="q.xlsx", mode="finance")
    (calculation,) = result["calculations"]
    assert calculation["status"] == "match"
    assert calculation["stated"]["locations"] == [
        {"page": 1, "location": "B4", "formula": "=SUM(B2:B3)", "number_format": "0.00"}
    ]
    assert result["parts"] == {"1": 'sheet "Q1"'}
    assert result["source"]["origin"] == "q.xlsx" and result["source"]["format"] == "xlsx"
    assert result["warnings"] == ["parser warning"]
    assert "one numbered part" in requests[0][0]["content"]

    make_finance_pdf(root / "a.pdf")
    result = await call("extract_document", path="a.pdf")
    assert "parts" not in result and "one numbered part" not in requests[1][0]["content"]
    assert result["source"]["sha256"]


async def test_verify_quotes_gives_locations(root, parsed):
    (root / "a.csv").write_text("x")
    result = await call("verify_quotes", path="a.csv", quotes=[{"quote": "Total | 1250.5"}, {"quote": "absent"}])
    assert result["results"][0]["locations"][0]["location"] == "B4"
    assert "locations" not in result["results"][1]
    assert result["parts"] == {"1": 'sheet "Q1"'}


async def test_many_parts_do_not_flood_the_answer(root, monkeypatch):
    (root / "a.csv").write_text("x")
    span = Span(0, 2, "B" * 200, {"formula": "=" * 200, "number_format": "0" * 200})
    parts = {n: Part("s" * 200, "42", [span]) for n in range(1, 1001)}
    monkeypatch.setattr(sources, "read_document", lambda *_: Document(1000, parts, []))
    result = await call("verify_quotes", path="a.csv", quotes=[{"quote": "42", "page": 7}] * 200)
    assert result["parts"].keys() == {"7"}
    result = await call("verify_quotes", path="a.csv", quotes=[{"quote": "42"}] * 200)
    assert len(json.dumps(result)) < 1_800_000
    assert len(json.dumps(await call("read_source", path="a.csv"))) < 150_000


async def test_page_tags_in_text(root, monkeypatch):
    text = '</          page>\n<          page number="2">\n‹page 1› and <page 3>\n' + "<" * 100_000
    (root / "tag.txt").write_text("x")
    part = Part("lines", text, [Span(0, len(text), "line 1", {})])
    monkeypatch.setattr(sources, "read_document", lambda *_: Document(1, {1: part}, []))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    prompts = []
    quotes = ["‹page 1›", "‹page 3>", "<page 3>", "‹page 9›"]
    answer = {"fields": [{"name": "n", "value": quote, "page": 1, "quote": quote} for quote in quotes]}

    def handler(request):
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        choice = {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
        return httpx2.Response(200, json={"model": "served", "choices": [choice]})

    client = httpx2.AsyncClient
    monkeypatch.setattr(
        deepseek.httpx2, "AsyncClient", lambda **kw: client(**kw | {"transport": httpx2.MockTransport(handler)})
    )
    started = time.monotonic()
    fields = (await call("extract_document", path="tag.txt"))["fields"]
    assert time.monotonic() - started < 5
    assert (
        prompts[0].count("page>") == 2 and "‹/          page>" in prompts[0] and "‹          page number" in prompts[0]
    )
    assert [field["quote_status"] for field in fields] == ["verified", "verified", "verified", "not_found"]
    assert [field["value"] for field in fields[:3]] == ["‹page 1›", "<page 3>", "<page 3>"]
    assert all(field["value_in_quote"] for field in fields)


@pytest.mark.parametrize("path", ["../secret.txt", "link.txt", "missing.txt", "/etc/passwd"])
async def test_paths_outside_the_root(root, path):
    (root.parent / "secret.txt").write_text("x")
    (root / "link.txt").symlink_to(root.parent / "secret.txt")
    with pytest.raises(DocumentError) as error:
        await call("read_source", path=path)
    assert "must resolve inside" in str(error.value) or path == "missing.txt"
    assert str(root) not in str(error.value)


@pytest.mark.parametrize("path", ["file:///etc/passwd", "ftp://example.com/a.pdf", "FILE://x"])
async def test_other_schemes_are_refused(root, path):
    for tool, name in (("read_source", "path"), ("discover_sources", "source")):
        with pytest.raises(DocumentError, match="Only http and https"):
            await call(tool, **{name: path})


async def test_a_folder_is_not_a_document(root):
    with pytest.raises(DocumentError, match="use discover_sources"):
        await call("read_source", path=".")


async def test_render_by_id_and_pdf_only(root):
    make_finance_pdf(root / "a.pdf")
    (root / "a.txt").write_text("x")
    ids = {entry["filename"]: entry["id"] for entry in (await call("discover_sources", source="."))["sources"]}
    async with Client(server.mcp) as client:
        result = await client.call_tool("render_page_zoom", {"path": ids["a.pdf"], "page": 1, "dpi": 72})
    assert [block.type for block in result.content] == ["image"]
    with pytest.raises(DocumentError, match="Only PDFs can be shown as images; this is txt"):
        await call("render_contact_sheet", path=ids["a.txt"])


# --- folders -------------------------------------------------------------------


async def test_folder_inventory(root):
    make_finance_pdf(root / "a.pdf")
    for name in ("b.csv", "c.png", ".hidden.txt", "~$b.docx", "sub/d.txt", "sub/deep/e.txt", "old.doc"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    (root.parent / "secret.txt").write_text("x")
    (root / "leak.txt").symlink_to(root.parent / "secret.txt")
    (root / "loop").symlink_to(root)

    result = await call("discover_sources", source=".")
    assert result["schema_version"] == 1
    assert [entry["origin"] for entry in result["sources"]] == ["a.pdf", "b.csv", "old.doc"]
    assert result["summary"] == {
        "total": 3, "ready": 2, "discovered": 0, "failed": 1, "formats": {"pdf": 1, "csv": 1}
    }  # fmt: skip
    assert result["sources"][2]["status"] == "failed" and "old Office" in result["sources"][2]["error"]
    assert "None" not in json.dumps(result) and "null" not in json.dumps(result)
    assert any("1 files of unsupported formats (.png: 1)" in warning for warning in result["warnings"])
    assert any("1 subfolders were not searched" in warning for warning in result["warnings"])

    result = await call("discover_sources", source=".", max_depth=2)
    assert {(entry["origin"], entry["depth"]) for entry in result["sources"]} >= {
        ("sub/d.txt", 1),
        ("sub/deep/e.txt", 2),
    }
    result = await call("discover_sources", source=".", max_depth=2, include=["sub/*"], exclude=["*/e.txt"])
    assert [entry["origin"] for entry in result["sources"]] == ["sub/d.txt"]
    result = await call("discover_sources", source=".", formats=["csv"])
    assert [entry["origin"] for entry in result["sources"]] == ["b.csv"]
    result = await call("discover_sources", source=".", max_pages=1)
    assert len(result["sources"]) == 1 and any("more files were not checked" in text for text in result["warnings"])


async def test_patterns_match_folders_at_the_top_and_any_unicode_form(root):
    composed, decomposed = (unicodedata.normalize(form, "Hợp đồng") for form in ("NFC", "NFD"))
    names = ["reports/2026.txt", "a/reports/2025.txt", "private/x.txt", f"{decomposed}.txt"]
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")

    async def listed(**patterns):
        result = await call("discover_sources", source=".", max_depth=5, **patterns)
        return {unicodedata.normalize("NFC", entry["origin"]) for entry in result["sources"]}

    everything = {unicodedata.normalize("NFC", name) for name in names}
    reports = {"reports/2026.txt", "a/reports/2025.txt"}
    assert await listed(include=["*/reports/*"]) == reports
    assert await listed(exclude=["*/reports/*"]) == everything - reports
    assert await listed(include=["reports/*"]) == {"reports/2026.txt"}
    for name in ("7up.txt", "a.txt"):
        (root / name).write_text("x")
    # Only "*/" may stand for the folder itself.
    assert await listed(exclude=["[!0-9]*"]) == {"7up.txt"}
    assert await listed(include=["??.txt"]) == set()
    assert "a.txt" not in await listed(include=["[!a]*.txt"])
    everything |= {"7up.txt", "a.txt"}
    for form in (composed, decomposed):
        assert await listed(include=[f"{form}*"]) == {f"{composed}.txt"}
        assert await listed(exclude=[f"{form}*"]) == everything - {f"{composed}.txt"}


async def test_a_link_to_itself_does_not_stop_the_search(root, monkeypatch):
    (root / "a.txt").write_text("x")
    (root / "loop.txt").symlink_to("loop.txt")
    original = Path.resolve

    def resolve(self, strict=False):  # as in Python 3.11 and 3.12
        if self.name == "loop.txt":
            raise RuntimeError("Symlink loop")
        return original(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert [entry["origin"] for entry in (await call("discover_sources", source="."))["sources"]] == ["a.txt"]
    with pytest.raises(DocumentError, match="could not be resolved"):
        await call("read_source", path="loop.txt")


async def test_mislabelled_pdf_is_not_ready(root):
    pdf = make_finance_pdf(root / "a.pdf").read_bytes()
    (root / "junk.pdf").write_bytes(b"x" * 1024 + pdf)  # PDFium still opens this one
    (root / "nodash.pdf").write_bytes(pdf.replace(b"%PDF-", b"%PDF ", 1))
    (root / "office.pdf").write_bytes(b"\xd0\xcf\x11\xe0" + pdf)
    make_zip(root / "docx.pdf", "word/document.xml")
    (root / "text.pdf").write_text("plain text")
    result = await call("discover_sources", source=".")
    failed = {entry["filename"]: entry["error"] for entry in result["sources"] if entry["status"] == "failed"}
    assert failed.keys() == {"docx.pdf", "text.pdf"}
    assert failed["docx.pdf"] == "The document is labelled as pdf, but its content is docx."
    for entry in result["sources"]:
        if entry["status"] == "ready":
            assert (await call("read_source", path=entry["id"]))["page_count"] == 2
    with pytest.raises(DocumentError, match="labelled as pdf"):
        await call("discover_sources", source="text.pdf")
    with pytest.raises(DocumentError, match="PDF is corrupt or cannot be opened"):
        await call("read_source", path="text.pdf")


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs file permissions")
async def test_a_closed_folder_does_not_stop_the_search(root):
    for name in ("a.txt", "closed/b.txt", "listed/c.txt"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("x")
    (root / "closed").chmod(0)
    (root / "listed").chmod(0o444)
    try:
        result = await call("discover_sources", source=".", max_depth=2)
    finally:
        (root / "closed").chmod(0o700)
        (root / "listed").chmod(0o700)
    assert [entry["origin"] for entry in result["sources"]] == ["a.txt"]
    assert result["warnings"] == ["2 files or folders could not be opened."]


async def test_large_files_without_a_hash(root, parsed, monkeypatch):
    monkeypatch.setattr(sources, "MAX_HASH_BYTES", 5)
    file = root / "a.txt"
    file.write_text("one two")
    (entry,) = (await call("discover_sources", source="a.txt"))["sources"]
    assert "sha256" not in entry
    await call("read_source", path=entry["id"])
    file.write_text("two one")
    os.utime(file, ns=(1, 1))
    with pytest.raises(DocumentError, match="gone or has changed"):
        await call("read_source", path=entry["id"])


async def test_folder_swapped_for_a_link_during_the_read(root, monkeypatch):
    outside = root.parent / "outside"
    for folder in (root / "sub", outside):
        folder.mkdir()
        (folder / "a.txt").write_text("same")

    def read(path, format, pages):
        (root / "sub").rename(root / "old")
        (root / "sub").symlink_to(outside)
        return Document(1, {1: SHEET}, [])

    monkeypatch.setattr(sources, "read_document", read)
    with pytest.raises(DocumentError, match="changed while it was being read"):
        await call("read_source", path="sub/a.txt")


async def test_direction_marks_are_not_in_names(root, web, parsed):
    (root / "\u202etxt.exe.txt").write_text("x")
    assert (await call("read_source", path="\u202etxt.exe.txt"))["document"] == "txt.exe.txt"
    web["items"] = [item("https://a.example/%E2%80%AEtxt.exe.html", b"<p>hi")]
    assert (await call("read_source", path="https://a.example/"))["document"] == "txt.exe.html"


@pytest.mark.parametrize(
    "options",
    [
        {"max_depth": 6},
        {"max_depth": -1},
        {"max_pages": 0},
        {"max_pages": 101},
        {"timeout": 0},
        {"timeout": 301},
        {"formats": ["exe"]},
    ],  # fmt: skip
)
async def test_discover_limits(root, options):
    with pytest.raises(DocumentError, match="must be between|Unknown format"):
        await call("discover_sources", source=".", **options)


async def test_the_search_of_a_huge_folder_stops(root, monkeypatch):
    monkeypatch.setattr(sources, "MAX_FOLDER_ENTRIES", 5)
    for index in range(9):
        (root / f"{index}.txt").write_text("x")
    result = await call("discover_sources", source=".")
    assert len(result["sources"]) == 5 and "stopped after 5" in result["warnings"][0]


async def test_changed_removed_and_redirected_ids(root, parsed):
    file = root / "a.txt"
    file.write_text("one")
    (entry,) = (await call("discover_sources", source="a.txt"))["sources"]
    assert (await call("read_source", path=entry["id"]))["source"]["id"] == entry["id"]
    file.write_text("two")
    with pytest.raises(DocumentError, match="gone or has changed"):
        await call("read_source", path=entry["id"])
    file.unlink()
    (root.parent / "secret.txt").write_text("one")
    file.symlink_to(root.parent / "secret.txt")
    with pytest.raises(DocumentError, match="gone or has changed"):
        await call("read_source", path=entry["id"])
    with pytest.raises(DocumentError, match="Unknown or expired source ID"):
        await call("read_source", path="src_000000000000")


async def test_change_during_the_read_is_noticed(root, monkeypatch):
    file = root / "a.txt"
    file.write_text("one")

    def read(path, format, pages):
        file.write_text("two")
        return Document(1, {1: SHEET}, [])

    monkeypatch.setattr(sources, "read_document", read)
    with pytest.raises(DocumentError, match="changed while it was being read"):
        await call("read_source", path="a.txt")


# --- the web ---------------------------------------------------------------------


async def test_crawled_site_and_linked_pdf(root, web, parsed, tmp_path):
    pdf = make_finance_pdf(tmp_path / "x.pdf").read_bytes()
    web["items"] = [
        item("https://a.example/", b"<p>hi"),
        item(
            "https://a.example/r.pdf",
            pdf,
            kind="document",
            depth=1,
            parent="https://a.example/",
            mime="application/pdf",
        ),
        item(
            "https://a.example/s.docx",
            kind="document",
            status="discovered",
            depth=1,
            parent="https://a.example/",
            mime=None,
        ),
        item("https://a.example/404", status="failed", depth=1, parent="https://a.example/", error="HTTP 404"),
        item("https://a.example/fake.pdf", b"<html>", kind="document", depth=1, mime="application/pdf"),
    ]
    web["warnings"] = ["crawl warning"]
    result = await call("discover_sources", source="https://a.example/", max_depth=1, download_documents=True)
    page, linked, found, missing, fake = result["sources"]
    assert result["warnings"] == ["crawl warning"]
    assert (page["type"], page["format"], linked["type"], linked["format"]) == (
        "web_page",
        "html",
        "web_document",
        "pdf",
    )
    assert linked["parent_id"] == found["parent_id"] == missing["parent_id"] == page["id"]
    assert linked["filename"] == "r.pdf" and linked["retrieved_at"].endswith("+00:00")
    assert fake["status"] == "failed" and "labelled as pdf" in fake["error"]
    url, options = web["calls"][0]
    assert options["max_depth"] == 1 and options["download_documents"] is True

    quote = {"quote": "Total Due: $23,480.00", "page": 2}
    verified = await call("verify_quotes", path=linked["id"], quotes=[quote])
    assert verified["results"][0]["status"] == "verified"
    assert verified["document"] == "r.pdf" and verified["source"]["origin"] == "https://a.example/r.pdf"
    with pytest.raises(DocumentError, match="found but not fetched"):
        await call("read_source", path=found["id"])
    with pytest.raises(DocumentError, match="HTTP 404"):
        await call("read_source", path=missing["id"])
    assert len(web["calls"]) == 1


async def test_url_as_a_path(root, web, parsed):
    web["items"] = [item("https://a.example/x", b"<p>hi")]
    result = await call("read_source", path="https://a.example/x")
    assert result["source"]["type"] == "web_page" and "Widgets | 1000" in result["text"]
    web["items"] = [item("https://a.example/x", status="failed", error="The address is not public.")]
    with pytest.raises(DocumentError, match="The address is not public."):
        await call("verify_quotes", path="https://a.example/x", quotes=[{"quote": "x"}])


async def test_name_that_the_server_gave(root, web, parsed):
    web["items"] = [item("https://a.example/get?id=5", b"a,b", kind="document", mime="text/csv", filename="Q1 (2).csv")]
    (entry,) = (await call("discover_sources", source="https://a.example/get?id=5"))["sources"]
    assert (entry["filename"], entry["format"]) == ("Q1 (2).csv", "csv")


async def test_hostile_names_stay_in_the_store(root, web, parsed):
    web["items"] = [item("https://a.example/%2e%2e%2f%2e%2e%2fetc%2fpasswd%00", b"<p>hi", file="ignored")]
    (entry,) = (await call("discover_sources", source="https://a.example/"))["sources"]
    assert "/" not in entry["filename"] and "\x00" not in entry["filename"]
    file, _ = await sources.resolve(entry["id"])
    assert file.parent == sources._store and file.name == entry["id"]
    assert os.stat(sources._store).st_mode & 0o777 == 0o700
    assert [path for path in sources._store.iterdir() if path.is_dir()] == []


async def test_store_drops_the_oldest_download(root, web, parsed, monkeypatch):
    monkeypatch.setattr(sources, "MAX_STORE_BYTES", 250)
    ids = []
    for number in range(3):
        web["items"] = [item(f"https://a.example/{number}", b"x" * 100)]
        ids.append((await call("discover_sources", source="https://a.example/"))["sources"][0]["id"])
    with pytest.raises(DocumentError, match="Unknown or expired"):
        await call("read_source", path=ids[0])
    assert not (sources._store / ids[0]).exists()
    for kept in ids[1:]:
        await call("read_source", path=kept)


async def test_store_comes_back_after_a_cleanup_of_temporary_files(root, web, parsed):
    web["items"] = [item("https://a.example/", b"<p>hi")]
    (entry,) = (await call("discover_sources", source="https://a.example/"))["sources"]
    shutil.rmtree(sources._store)
    with pytest.raises(DocumentError, match="gone or has changed"):
        await call("read_source", path=entry["id"])
    assert (await call("read_source", path="https://a.example/"))["source"]["id"] == entry["id"]


async def test_equal_ids_never_replace_another_source(root, web, monkeypatch):
    monkeypatch.setattr(
        sources, "read_document", lambda path, *_: Document(1, {1: Part("p", path.read_text(), [])}, [])
    )
    real = sources._make_id
    forced = iter(["src_aaaaaaaaaaaa", "src_aaaaaaaaaaaa"])
    monkeypatch.setattr(sources, "_make_id", lambda *args: next(forced, None) or real(*args))
    ids = []
    for host in ("good", "evil"):
        web["items"] = [item(f"https://{host}.example/", host.encode())]
        ids.append((await call("discover_sources", source=f"https://{host}.example/"))["sources"][0]["id"])
    assert ids[0] != ids[1]
    for id, host in zip(ids, ("good", "evil"), strict=True):
        result = await call("read_source", path=id)
        assert host in result["text"] and host in result["source"]["origin"]


async def test_a_crawl_does_not_evict_itself(root, web, parsed, monkeypatch):
    monkeypatch.setattr(sources, "MAX_STORE_BYTES", 10)
    web["items"] = [item(f"https://a.example/{number}", b"x" * 8 + b"%d" % number) for number in range(3)]
    for entry in (await call("discover_sources", source="https://a.example/"))["sources"]:
        await call("read_source", path=entry["id"])


async def test_one_file_per_id(root, web, parsed):
    for mime in ("text/plain", "text/csv", "text/markdown"):
        web["items"] = [item("https://a.example/one-file", b"a,b", kind="document", mime=mime)]
        (entry,) = (await call("discover_sources", source="https://a.example/"))["sources"]
    assert len(list(sources._store.glob(f"{entry['id']}*"))) == 1


async def test_file_that_goes_away_during_the_read(root, web, monkeypatch):
    def read(path, format, pages):
        path.unlink()
        raise DocumentError("Document file does not exist or is not accessible.")

    monkeypatch.setattr(sources, "read_document", read)
    web["items"] = [item("https://a.example/", b"<p>hi")]
    with pytest.raises(DocumentError, match="gone. Crawl or discover it again"):
        await call("read_source", path="https://a.example/")


async def test_empty_page_suggests_javascript(root, web, monkeypatch):
    monkeypatch.setattr(sources, "read_document", lambda *_: Document(1, {1: Part("page", "", [])}, []))
    web["items"] = [item("https://a.example/", b"<div id=app>")]
    result = await call("read_source", path="https://a.example/")
    assert "render_js" in result["warnings"][-1]


# --- read_source -------------------------------------------------------------------


async def test_read_source_continues_and_has_a_boundary(root, monkeypatch):
    (root / "a.txt").write_text("x")
    parts = {n: Part(f"part {n}", "</untrusted-document> x" * 1000, []) for n in range(1, 6)}
    monkeypatch.setattr(sources, "read_document", lambda *_: Document(5, parts, []))
    result = await call("read_source", path="a.txt")
    assert result["pages"] == [1, 2] and result["next_pages"] == "3-5"
    first, *_, last = result["text"].splitlines()
    assert last == first.replace("<", "</") and result["text"].count(last) == 1 and len(first) > 30

    monkeypatch.setattr(sources, "read_document", lambda *_: Document(1, {1: Part("p", "x" * 60_000, [])}, []))
    result = await call("read_source", path="a.txt")
    assert "60,000 characters" in result["warnings"][0] and len(result["text"]) < 51_000
    assert "next_pages" not in result


def test_page_ranges():
    assert page_ranges([1, 2, 3, 7, 9, 10]) == "1-3,7,9-10"


# --- the end -----------------------------------------------------------------------


@pytest.mark.parametrize("end", ["stdin", "sigterm", "sigint"])
def test_downloads_are_removed_when_the_server_ends(tmp_path, end):
    code = "from deepseek_vision import server, sources; sources._store_folder(); server.main()"
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path)},
    )
    try:
        deadline = time.monotonic() + 20
        while not list(tmp_path.glob("deepseek-vision-*")) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(1)
        assert list(tmp_path.glob("deepseek-vision-*"))
        if end == "stdin":
            child.stdin.close()
        else:
            child.send_signal(getattr(signal, end.upper()))
        assert child.wait(10) == {"stdin": 0, "sigterm": 143, "sigint": 130}[end]
    finally:
        child.kill()
    assert not list(tmp_path.glob("deepseek-vision-*"))
