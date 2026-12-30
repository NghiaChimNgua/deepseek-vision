"""Tests for deepseek_vision.pdf and tests/fixtures.py."""

from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.pdfgen import canvas

from deepseek_vision import pdf
from deepseek_vision.pdf import (
    DocumentError,
    extract_pages,
    parse_pages,
    render_contact_sheet,
    render_page,
    resolve_document,
)
from fixtures import (
    make_contract_pdf,
    make_finance_pdf,
    make_scanned_pdf,
    make_trade_pdf,
)


def _make_multipage_pdf(path: Path, count: int) -> Path:
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    for i in range(1, count + 1):
        c.setFont("Helvetica", 14)
        c.drawString(72, 720, f"Synthetic Page {i} of {count}")
        c.showPage()
    c.save()
    return path


def _make_whitespace_only_pdf(path: Path) -> Path:
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setFont("Helvetica", 12)
    c.drawString(72, 720, "     ")
    c.showPage()
    c.save()
    return path


def _make_encrypted_pdf(path: Path) -> Path:
    enc = StandardEncryption("user-secret", "owner-secret")
    c = canvas.Canvas(str(path), pagesize=letter, encrypt=enc, invariant=1)
    c.drawString(72, 720, "Classified text that must not leak")
    c.showPage()
    c.save()
    return path


def _make_huge_page_pdf(path: Path, width_pts: float = 10000.0, height_pts: float = 10000.0) -> Path:
    c = canvas.Canvas(str(path), pagesize=(width_pts, height_pts), invariant=1)
    c.setFont("Helvetica", 72)
    c.drawString(200, height_pts - 300, "HUGE PAGE")
    c.showPage()
    c.save()
    return path


# ---------------------------------------------------------------------------
# Fixture determinism tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "builder",
    [make_finance_pdf, make_contract_pdf, make_trade_pdf, make_scanned_pdf],
)
def test_fixtures_are_deterministic(tmp_path: Path, builder) -> None:
    p1 = builder(tmp_path / "a.pdf")
    p2 = builder(tmp_path / "b.pdf")
    assert p1 == tmp_path / "a.pdf"
    assert p2 == tmp_path / "b.pdf"
    assert p1.read_bytes() == p2.read_bytes()


# ---------------------------------------------------------------------------
# resolve_document tests
# ---------------------------------------------------------------------------


def test_resolve_document_env_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_VISION_ROOT", raising=False)
    with pytest.raises(DocumentError):
        resolve_document("doc.pdf")

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", "")
    with pytest.raises(DocumentError):
        resolve_document("doc.pdf")

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path / "missing_dir"))
    with pytest.raises(DocumentError):
        resolve_document("doc.pdf")

    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi")
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(not_a_dir))
    with pytest.raises(DocumentError):
        resolve_document("doc.pdf")


def test_resolve_document_valid_relative_absolute_and_internal_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "docs"
    sub = root / "nested"
    pdf = make_finance_pdf(sub / "invoice.pdf")
    link = root / "alias.pdf"
    link.symlink_to(pdf)

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root))

    resolved_rel = resolve_document("nested/invoice.pdf")
    resolved_abs = resolve_document(str(pdf))
    resolved_link = resolve_document("alias.pdf")

    expected = pdf.resolve()
    assert resolved_rel == expected
    assert resolved_abs == expected
    assert resolved_link == expected


def test_resolve_document_reads_env_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root1 = tmp_path / "root1"
    root2 = tmp_path / "root2"
    pdf1 = make_finance_pdf(root1 / "a.pdf")
    pdf2 = make_finance_pdf(root2 / "b.pdf")

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root1))
    assert resolve_document("a.pdf") == pdf1.resolve()
    with pytest.raises(DocumentError):
        resolve_document("b.pdf")

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root2))
    assert resolve_document("b.pdf") == pdf2.resolve()
    with pytest.raises(DocumentError):
        resolve_document("a.pdf")


def test_resolve_document_blocks_escapes_without_existence_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    sibling_prefix = tmp_path / "root_sibling"
    existing_outside = make_finance_pdf(outside / "secret.pdf")
    existing_sibling = make_finance_pdf(sibling_prefix / "secret.pdf")
    missing_outside = outside / "does_not_exist.pdf"
    missing_sibling = sibling_prefix / "does_not_exist.pdf"

    # Symlinks inside root pointing outside root (one existing, one broken)
    sym_existing = root / "escape_existing.pdf"
    sym_existing.symlink_to(existing_outside)
    sym_missing = root / "escape_missing.pdf"
    sym_missing.symlink_to(missing_outside)

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root))

    escape_pairs = [
        ("../outside/secret.pdf", "../outside/does_not_exist.pdf"),
        (str(existing_outside), str(missing_outside)),
        (str(existing_sibling), str(missing_sibling)),
        ("escape_existing.pdf", "escape_missing.pdf"),
    ]
    for existing_arg, missing_arg in escape_pairs:
        with pytest.raises(DocumentError) as exc_existing:
            resolve_document(existing_arg)
        with pytest.raises(DocumentError) as exc_missing:
            resolve_document(missing_arg)
        # Must not reveal whether the outside-root target exists
        assert str(exc_existing.value) == str(exc_missing.value)
        assert "secret.pdf" not in str(exc_existing.value)


def test_the_way_through_an_outside_folder_tells_nothing_about_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    make_finance_pdf(root / "a.pdf")
    (tmp_path / "deep").mkdir()
    (outside / "folder").mkdir(parents=True)
    (outside / "link").symlink_to(tmp_path / "deep")
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root))
    for name in ("missing", "folder", "link"):
        assert resolve_document(f"{outside}/{name}/../../root/a.pdf") == (root / "a.pdf").resolve()
        with pytest.raises(DocumentError, match="must resolve inside"):
            resolve_document(f"{outside}/{name}/../../../root/a.pdf")


def test_resolve_document_rejects_non_pdf_dir_and_bad_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    txt = root / "notes.txt"
    txt.write_text("plain text")
    fake_pdf_link = root / "disguised.pdf"
    fake_pdf_link.symlink_to(txt)
    dir_pdf = root / "folder.pdf"
    dir_pdf.mkdir()

    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(root))

    for bad in [
        "notes.txt",
        "disguised.pdf",
        "folder.pdf",
        "missing.pdf",
        "",
        "   ",
        "bad\x00.pdf",
        ".",
    ]:
        with pytest.raises(DocumentError):
            resolve_document(bad)


# ---------------------------------------------------------------------------
# parse_pages tests
# ---------------------------------------------------------------------------


def test_parse_pages_valid_specs() -> None:
    assert parse_pages(None, 5) == [1, 2, 3, 4, 5]
    assert parse_pages("1", 5) == [1]
    assert parse_pages("1-3,7", 10) == [1, 2, 3, 7]
    assert parse_pages("7, 1-3, 2-4, 7", 10) == [1, 2, 3, 4, 7]
    assert parse_pages(" 3 - 5 ", 5) == [3, 4, 5]
    assert parse_pages("2-2", 5) == [2]


@pytest.mark.parametrize(
    "spec,page_count",
    [
        ("", 5),
        ("   ", 5),
        ("0", 5),
        ("6", 5),
        ("1-6", 5),
        ("1-999999999", 5),
        ("5-2", 5),
        ("1,,2", 5),
        (",1", 5),
        ("1,", 5),
        ("1-", 5),
        ("-3", 5),
        ("1-2-3", 5),
        ("abc", 5),
        ("1.5", 5),
        ("+1", 5),
        ("-1", 5),
        ("1 2", 5),
        ("\u0662", 5),  # Arabic-Indic digit 2
        ("1", 0),
    ],
)
def test_parse_pages_invalid_specs(spec: str, page_count: int) -> None:
    with pytest.raises(DocumentError):
        parse_pages(spec, page_count)


# ---------------------------------------------------------------------------
# extract_pages tests
# ---------------------------------------------------------------------------


def test_extract_pages_finance_contract_and_trade(tmp_path: Path) -> None:
    fin = make_finance_pdf(tmp_path / "finance.pdf")
    total, pages, _ = extract_pages(fin)
    assert total == 2
    assert list(pages.keys()) == [1, 2]
    assert "Subtotal: $21,000.00" in pages[1]
    assert "Total Due: $23,480.00" in pages[2]

    con = make_contract_pdf(tmp_path / "contract.pdf")
    total_c, pages_c, _ = extract_pages(con)
    assert total_c == 2
    assert "Net 30" in pages_c[1]
    assert "Net 45" in pages_c[2]
    assert "State of Delaware" in pages_c[2]

    trade = make_trade_pdf(tmp_path / "trade.pdf")
    total_t, subset_t, _ = extract_pages(trade, pages="1,3")
    assert total_t == 3
    assert list(subset_t.keys()) == [1, 3]
    assert "500 units (50 cartons)" in subset_t[1]
    assert "480 units (48 cartons)" in subset_t[3]


def test_extract_pages_scanned_and_whitespace_only(tmp_path: Path) -> None:
    scanned = make_scanned_pdf(tmp_path / "scanned.pdf")
    total, pages, _ = extract_pages(scanned)
    assert total == 2
    assert pages == {1: "", 2: ""}

    ws = _make_whitespace_only_pdf(tmp_path / "ws.pdf")
    total_ws, pages_ws, _ = extract_pages(ws)
    assert total_ws == 1
    assert pages_ws == {1: ""}


def test_corrupt_encrypted_and_missing_pdfs_raise_document_error(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.7\nnot actually valid pdf data!!!")

    encrypted = _make_encrypted_pdf(tmp_path / "encrypted.pdf")
    missing = tmp_path / "nope.pdf"

    for path in (corrupt, encrypted, missing):
        with pytest.raises(DocumentError) as exc1:
            extract_pages(path)
        assert "Classified text" not in str(exc1.value)

        with pytest.raises(DocumentError):
            render_contact_sheet(path)

        with pytest.raises(DocumentError):
            render_page(path, 1)


# ---------------------------------------------------------------------------
# render_contact_sheet tests
# ---------------------------------------------------------------------------


def test_render_contact_sheet_valid_and_page_selection(tmp_path: Path) -> None:
    trade = make_trade_pdf(tmp_path / "trade.pdf")
    png_bytes, shown = render_contact_sheet(trade)
    assert shown == [1, 2, 3]
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(png_bytes))
    assert img.format == "PNG"
    assert img.width > 300
    assert img.height > 200

    png_sub, shown_sub = render_contact_sheet(trade, pages="1,3")
    assert shown_sub == [1, 3]
    img_sub = Image.open(io.BytesIO(png_sub))
    assert img_sub.width < img.width


def test_render_contact_sheet_enforces_20_page_limit(tmp_path: Path) -> None:
    pdf_20 = _make_multipage_pdf(tmp_path / "p20.pdf", 20)
    png_20, shown_20 = render_contact_sheet(pdf_20)
    assert shown_20 == list(range(1, 21))
    assert Image.open(io.BytesIO(png_20)).format == "PNG"

    pdf_21 = _make_multipage_pdf(tmp_path / "p21.pdf", 21)
    with pytest.raises(DocumentError) as exc:
        render_contact_sheet(pdf_21)
    msg = str(exc.value).lower()
    assert "20" in msg
    assert "page" in msg

    # Selecting <= 20 pages of a 21-page PDF must succeed
    png_sel, shown_sel = render_contact_sheet(pdf_21, pages="1-20")
    assert shown_sel == list(range(1, 21))
    assert Image.open(io.BytesIO(png_sel)).format == "PNG"


# ---------------------------------------------------------------------------
# render_page tests
# ---------------------------------------------------------------------------


def test_render_page_zoom_dimensions_and_scanned_non_blank(tmp_path: Path) -> None:
    scanned = make_scanned_pdf(tmp_path / "scanned.pdf")

    png_72 = render_page(scanned, page=1, dpi=72)
    png_200 = render_page(scanned, page=1, dpi=200)
    png_400 = render_page(scanned, page=1, dpi=400)

    img_72 = Image.open(io.BytesIO(png_72))
    img_200 = Image.open(io.BytesIO(png_200))
    img_400 = Image.open(io.BytesIO(png_400))

    assert img_72.format == "PNG"
    # US Letter is 612 x 792 pts -> ~612x792 at 72 DPI, ~1700x2200 at 200 DPI
    assert abs(img_72.width - 612) <= 2
    assert abs(img_72.height - 792) <= 2
    assert abs(img_200.width - 1700) <= 3
    assert abs(img_200.height - 2200) <= 3
    assert abs(img_400.width - 3400) <= 5
    assert abs(img_400.height - 4400) <= 5

    # Verify scanned page PNG is non-blank (contains dark pixels from rasterized text)
    extrema = img_200.convert("L").getextrema()
    assert extrema[0] < 100, f"Expected dark text pixels, got extrema={extrema}"


def test_render_page_dpi_and_page_bounds(tmp_path: Path) -> None:
    fin = make_finance_pdf(tmp_path / "finance.pdf")
    for bad_dpi in (71, 401, 0, -72, True):
        with pytest.raises(DocumentError):
            render_page(fin, page=1, dpi=bad_dpi)  # type: ignore[arg-type]

    for bad_page in (0, -1, 3, True):
        with pytest.raises(DocumentError):
            render_page(fin, page=bad_page, dpi=150)  # type: ignore[arg-type]


def test_render_page_caps_abnormally_large_pages(tmp_path: Path) -> None:
    huge = _make_huge_page_pdf(tmp_path / "huge.pdf", 10000.0, 10000.0)
    # Uncapped 10000pt @ 200 DPI would be ~27778 x 27778 (~771M pixels).
    png = render_page(huge, page=1, dpi=200)
    img = Image.open(io.BytesIO(png))
    assert img.format == "PNG"
    assert img.width * img.height <= 16_000_000
    assert max(img.width, img.height) <= 8192


def test_pdfium_thread_safety(tmp_path: Path) -> None:
    fin = make_finance_pdf(tmp_path / "finance.pdf")

    def worker(i: int) -> tuple[int, int]:
        total, pages, _ = extract_pages(fin)
        png = render_page(fin, page=(i % 2) + 1, dpi=100)
        return total, len(png)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(12)))

    assert all(total == 2 and size > 1000 for total, size in results)


@pytest.mark.parametrize("spec", ["9" * 5000, "1-" + "9" * 5000])
def test_parse_pages_rejects_huge_numbers(spec: str) -> None:
    with pytest.raises(DocumentError):
        parse_pages(spec, 3)


def test_extract_pages_restores_line_end_hyphens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hyphens.pdf"
    c = canvas.Canvas(str(path))
    c.drawString(72, 700, "sign this agree-")
    c.drawString(72, 686, "ment on 10-")
    c.drawString(72, 672, "20 May")
    c.save()
    expected = "sign this agree-\r\nment on 10-\r\n20 May"
    assert extract_pages(path)[1] == {1: expected}

    # Some PDFium versions report U+0002 instead of U+FFFE.
    monkeypatch.setattr(
        "pypdfium2.PdfTextPage.get_text_range", lambda self: "sign this agree\x02ment on 10-\r\n20 May"
    )
    assert pdf._extract_pages(path, None)[0][1] == {1: expected}  # in this process, where the patch applies


@pytest.mark.parametrize(
    "builder", [make_finance_pdf, make_contract_pdf, make_trade_pdf, make_scanned_pdf], ids=lambda b: b.__name__
)
def test_render_is_identical_to_a_plain_pdfium_render(tmp_path: Path, builder) -> None:
    path = builder(tmp_path / "doc.pdf")
    document = pdfium.PdfDocument(path)
    for number in range(1, len(document) + 1):
        plain = document[number - 1].render(scale=150 / 72).to_pil()
        ours = Image.open(io.BytesIO(render_page(path, number, dpi=150)))
        assert (ours.mode, ours.size, ours.tobytes()) == (plain.mode, plain.size, plain.tobytes())
    document.close()


def test_long_documents_are_reopened_to_free_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # PDFium keeps what it read of every page until the document is closed: over 1 GB for 275 scanned pages.
    path = _make_multipage_pdf(tmp_path / "long.pdf", 45)
    opened = []
    original = pdf._open_pdf
    monkeypatch.setattr(pdf, "_open_pdf", lambda path: opened.append(original(path)) or opened[-1])
    (total, texts, _), _ = pdf._extract_pages(path, "2-44")
    assert total == 45
    assert texts == {number: f"Synthetic Page {number} of 45" for number in range(2, 45)}
    assert len(opened) == 3
    assert all(document.raw is None for document in opened)  # closed


@pytest.mark.parametrize(("pages", "replace_after"), [("1-45", 1), ("1-45", 3), ("1-5", 1)])
def test_file_replaced_during_a_read_is_an_error(
    pages: str, replace_after: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pages of two versions must not be mixed, also when the file changes after the last time it is opened.
    path = _make_multipage_pdf(tmp_path / "long.pdf", 45)
    newer = _make_multipage_pdf(tmp_path / "newer.pdf", 46)
    opened = []
    original = pdf._open_pdf

    def open_then_replace(path: Path) -> pdfium.PdfDocument:
        opened.append(original(path))
        if len(opened) == replace_after:
            newer.replace(path)
        return opened[-1]

    monkeypatch.setattr(pdf, "_open_pdf", open_then_replace)
    with pytest.raises(DocumentError, match="changed while it was being read"):
        pdf._extract_pages(path, pages)
    assert len(opened) == replace_after
    assert all(document.raw is None for document in opened)  # closed
