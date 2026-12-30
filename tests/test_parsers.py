"""Tests for document parsers: span invariants, format semantics, Unicode, and hostile inputs."""

from __future__ import annotations

import pytest
from office_fixtures import (
    BILLION_LAUGHS_XML,
    UNICODE_COMBINING,
    UNICODE_EMOJI,
    UNICODE_SAMPLE,
    UNICODE_VIETNAMESE,
    XXE_XML,
    inject_xml_in_zip,
    make_csv,
    make_docx_rich,
    make_encrypted_ooxml,
    make_fake_pdf_bytes,
    make_high_ratio_zip,
    make_html,
    make_macro_zip,
    make_md,
    make_ole2_legacy,
    make_pptx_rich,
    make_tiny_png_bytes,
    make_too_many_members_zip,
    make_truncated_copy,
    make_txt,
    make_xlsx_rich,
    make_xlsx_rows,
    make_xlsx_sparse_million_rows,
    make_zip_bomb,
)

from deepseek_vision import parsers
from deepseek_vision.parsers import FORMATS, Block, parse
from deepseek_vision.pdf import DocumentError


def assert_valid_parts(parts, *, allow_empty_parts: bool = False):
    """Assert core invariants on all returned parts and spans."""
    assert isinstance(parts, list)
    for part in parts:
        label, text, spans = part
        assert part.label == label
        assert part.text == text
        assert part.spans == spans
        assert isinstance(label, str) and label
        assert isinstance(text, str)
        assert len(text) <= parsers.MAX_PART_CHARS
        if not allow_empty_parts and not text:
            assert spans == []
        prev_end = 0
        for span in spans:
            start, end, location, detail = span
            assert span.start == start
            assert span.end == end
            assert span.location == location
            assert span.detail == detail
            assert isinstance(start, int) and isinstance(end, int)
            assert 0 <= start < end <= len(text), f"invalid span bounds {span} for len {len(text)}"
            assert start >= prev_end, f"spans out of order or overlapping: {prev_end} > {start}"
            assert isinstance(location, str) and location
            assert isinstance(detail, dict)
            for k, v in detail.items():
                assert isinstance(k, str) and isinstance(v, str)
            prev_end = end


def test_contract_exports_and_constants():
    assert FORMATS == ("docx", "xlsx", "pptx", "html", "csv", "md", "txt")
    blk = Block("hello", [(0, 5, "line 1", {})], None)
    assert blk.text == "hello"
    assert blk.cells == [(0, 5, "line 1", {})]
    assert blk.starts_part is None
    assert parsers.MAX_FILE_BYTES == 50 * 1024 * 1024
    assert parsers.MAX_ZIP_MEMBERS == 5_000
    assert parsers.MAX_ZIP_UNCOMPRESSED_BYTES == 300 * 1024 * 1024
    assert parsers.MAX_TEXT_CHARS == 20_000_000
    assert parsers.MAX_PART_TARGET_CHARS == 20_000
    assert parsers.MAX_BLOCK_CHARS == 200_000
    assert parsers.MAX_SHEET_CELLS == 200_000
    assert parsers.MAX_SLIDES == 500


def test_unsupported_format_raises_document_error(tmp_path):
    p = make_txt(tmp_path / "note.txt", "hello")
    with pytest.raises(DocumentError, match="Unsupported format"):
        parse(p, "rtf")


def test_missing_file_raises_safe_error(tmp_path):
    missing = tmp_path / "secret_dir_name" / "nope.txt"
    with pytest.raises(DocumentError) as exc_info:
        parse(missing, "txt")
    assert str(tmp_path) not in str(exc_info.value)


def test_file_over_size_limit_refused_before_reading(tmp_path, monkeypatch):
    p = make_txt(tmp_path / "big.txt", "a" * 200)
    monkeypatch.setattr(parsers, "MAX_FILE_BYTES", 100)
    with pytest.raises(DocumentError, match="limit"):
        parse(p, "txt")


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_txt_and_md_basic_and_unicode_spans(tmp_path, fmt):
    lines = [
        "# Báo cáo tài chính",
        "",
        UNICODE_VIETNAMESE,
        UNICODE_COMBINING,
        UNICODE_EMOJI,
        UNICODE_SAMPLE,
    ]
    content = "\n".join(lines) + "\n"
    p = make_txt(tmp_path / f"sample.{fmt}", content)
    parts, warnings = parse(p, fmt)
    assert warnings == []
    assert len(parts) == 1
    assert_valid_parts(parts)

    part = parts[0]
    by_loc = {s.location: part.text[s.start : s.end] for s in part.spans}
    assert by_loc["line 1"] == "# Báo cáo tài chính"
    assert "line 2" not in by_loc  # blank line has no span
    assert by_loc["line 3"] == UNICODE_VIETNAMESE
    assert by_loc["line 4"] == UNICODE_COMBINING
    assert by_loc["line 5"] == UNICODE_EMOJI
    assert by_loc["line 6"] == UNICODE_SAMPLE


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_txt_and_md_encodings(tmp_path, fmt):
    # UTF-8 with BOM
    p_bom = tmp_path / f"bom.{fmt}"
    p_bom.write_bytes(b"\xef\xbb\xbfLine 1\r\nLine 2\r\n")
    parts, warnings = parse(p_bom, fmt)
    assert warnings == []
    assert parts[0].text[parts[0].spans[0].start : parts[0].spans[0].end] == "Line 1"
    assert parts[0].text[parts[0].spans[1].start : parts[0].spans[1].end] == "Line 2"

    # UTF-16 with BOM
    p_u16 = tmp_path / f"u16.{fmt}"
    p_u16.write_bytes("Xin chào 🌍\nDòng hai".encode("utf-16"))
    parts, warnings = parse(p_u16, fmt)
    assert warnings == []
    assert parts[0].text[parts[0].spans[0].start : parts[0].spans[0].end] == "Xin chào 🌍"
    assert parts[0].text[parts[0].spans[1].start : parts[0].spans[1].end] == "Dòng hai"

    # Windows-1252 fallback warns
    p_cp = tmp_path / f"cp1252.{fmt}"
    p_cp.write_bytes("Café — €50".encode("cp1252"))
    parts, warnings = parse(p_cp, fmt)
    assert any("cp1252" in w.lower() or "1252" in w for w in warnings)
    assert parts[0].text[parts[0].spans[0].start : parts[0].spans[0].end] == "Café — €50"


def test_txt_empty_file(tmp_path):
    p = make_txt(tmp_path / "empty.txt", "")
    parts, warnings = parse(p, "txt")
    assert warnings == []
    assert len(parts) == 1
    assert parts[0].text == ""
    assert parts[0].spans == []


def test_part_splitting_at_20000_chars(tmp_path):
    # 50 lines of 1,000 chars each => 50,000 chars => split into 3 parts (~20k, ~20k, ~10k)
    lines = [f"L{i:03d}:" + ("x" * 995) for i in range(1, 51)]
    p = make_txt(tmp_path / "long.txt", "\n".join(lines))
    parts, warnings = parse(p, "txt")
    assert warnings == []
    assert len(parts) >= 3
    assert_valid_parts(parts)
    # Reconstruct every line via spans and verify nothing was lost or split mid-line
    seen = {}
    for part in parts:
        for s in part.spans:
            seen[s.location] = part.text[s.start : s.end]
    for i, line in enumerate(lines, start=1):
        assert seen[f"line {i}"] == line


def test_single_block_over_200000_chars_refused(tmp_path):
    p = make_txt(tmp_path / "huge_line.txt", "SECRET " + "a" * 200_000)
    with pytest.raises(DocumentError, match=r"200,000") as exc_info:
        parse(p, "txt")
    assert "SECRET" not in str(exc_info.value)


def test_total_text_over_limit_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(parsers, "MAX_TEXT_CHARS", 500)
    p = make_txt(tmp_path / "over_total.txt", "\n".join(["x" * 100] * 10))
    with pytest.raises(DocumentError, match=r"500"):
        parse(p, "txt")


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_mislabelled_binary_files_rejected_for_text_formats(tmp_path, fmt):
    pdf_file = tmp_path / f"fake_pdf.{fmt}"
    pdf_file.write_bytes(make_fake_pdf_bytes())
    with pytest.raises(DocumentError, match="does not match"):
        parse(pdf_file, fmt)

    png_file = tmp_path / f"fake_png.{fmt}"
    png_file.write_bytes(make_tiny_png_bytes())
    with pytest.raises(DocumentError, match="does not match"):
        parse(png_file, fmt)

    ole_file = make_ole2_legacy(tmp_path / f"fake_ole.{fmt}", "doc")
    with pytest.raises(DocumentError, match="does not match"):
        parse(ole_file, fmt)

    nul_file = tmp_path / f"binary.{fmt}"
    nul_file.write_bytes(b"hello\x00world\x00binary")
    with pytest.raises(DocumentError, match="does not match"):
        parse(nul_file, fmt)


@pytest.mark.parametrize(
    ("delim", "rows_text"),
    [
        (",", "Item,Amount,Notes\nWidget,1250.50,Ok\nGadget,300.00,Done\n"),
        (";", "Item;Amount;Notes\nWidget;1250,50;Ok\nGadget;300,00;Done\n"),
        ("\t", "Item\tAmount\tNotes\nWidget\t1250.50\tOk\nGadget\t300.00\tDone\n"),
        ("|", "Item|Amount|Notes\nWidget|1250.50|Ok\nGadget|300.00|Done\n"),
    ],
)
def test_csv_delimiter_sniffing_and_header_locations(tmp_path, delim, rows_text):
    p = make_csv(tmp_path / "data.csv", rows_text)
    parts, warnings = parse(p, "csv")
    assert warnings == []
    assert len(parts) == 1
    assert_valid_parts(parts)
    part = parts[0]
    by_loc = {s.location: part.text[s.start : s.end] for s in part.spans}
    assert by_loc["row 1, column 1"] == "Item"
    assert by_loc["row 1, column 2"] == "Amount"
    assert by_loc["row 2, column 1 (Item)"] == "Widget"
    assert by_loc["row 2, column 2 (Amount)"] in ("1250.50", "1250,50")
    assert by_loc["row 3, column 3 (Notes)"] == "Done"


def test_csv_unicode_quoted_and_empty_cells(tmp_path):
    content = (
        f'Tên,Mô tả,Biểu tượng\n'
        f'"{UNICODE_VIETNAMESE}","{UNICODE_COMBINING}","{UNICODE_EMOJI}"\n'
        f'"A | B",,"multi\nline"\n'
    )
    p = make_csv(tmp_path / "uni.csv", content)
    parts, warnings = parse(p, "csv")
    assert warnings == []
    assert_valid_parts(parts)
    part = parts[0]
    by_loc = {s.location: part.text[s.start : s.end] for s in part.spans}
    assert by_loc["row 2, column 1 (Tên)"] == UNICODE_VIETNAMESE
    assert by_loc["row 2, column 2 (Mô tả)"] == UNICODE_COMBINING
    assert by_loc["row 2, column 3 (Biểu tượng)"] == UNICODE_EMOJI
    assert by_loc["row 3, column 1 (Tên)"] == "A | B"
    assert "row 3, column 2 (Mô tả)" not in by_loc
    assert by_loc["row 3, column 3 (Biểu tượng)"] == "multi\nline"


def test_csv_encodings_utf8_sig_utf16_and_cp1252(tmp_path):
    p_sig = tmp_path / "sig.csv"
    p_sig.write_bytes("Name,Price\nCafé,10\n".encode("utf-8-sig"))
    parts, warnings = parse(p_sig, "csv")
    assert warnings == []
    assert parts[0].text[parts[0].spans[2].start : parts[0].spans[2].end] == "Café"

    p_u16 = tmp_path / "u16.csv"
    p_u16.write_bytes("Name,Price\nPhở 🍜,50000\n".encode("utf-16"))
    parts, warnings = parse(p_u16, "csv")
    assert warnings == []
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["row 2, column 1 (Name)"] == "Phở 🍜"

    p_cp = tmp_path / "cp.csv"
    p_cp.write_bytes("Item,Price\nCafé,€12\n".encode("cp1252"))
    parts, warnings = parse(p_cp, "csv")
    assert any("cp1252" in w.lower() for w in warnings)
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["row 2, column 1 (Item)"] == "Café"
    assert by_loc["row 2, column 2 (Price)"] == "€12"


def test_csv_numeric_first_row_not_used_as_header_and_hostile(tmp_path):
    p = make_csv(tmp_path / "noheader.csv", "100,200\n300,400\n")
    parts, warnings = parse(p, "csv")
    assert warnings == []
    assert_valid_parts(parts)
    locs = [s.location for s in parts[0].spans]
    assert locs == ["row 1, column 1", "row 1, column 2", "row 2, column 1", "row 2, column 2"]

    bad = tmp_path / "fake.csv"
    bad.write_bytes(make_fake_pdf_bytes())
    with pytest.raises(DocumentError, match="does not match"):
        parse(bad, "csv")

    huge = make_csv(tmp_path / "huge.csv", "col\n" + "SECRET" + "x" * 200_005 + "\n")
    with pytest.raises(DocumentError, match=r"200,000|block") as exc_info:
        parse(huge, "csv")
    assert "SECRET" not in str(exc_info.value)


def test_html_blocks_headings_tables_and_unicode_spans(tmp_path):
    html_doc = f"""<!DOCTYPE html>
<html>
<head><title>Ignored Head Title</title></head>
<body>
  <h1>Pricing</h1>
  <p>Overview: <b>{UNICODE_VIETNAMESE}</b></p>
  <table>
    <thead><tr><th>Plan</th><th>Price</th></tr></thead>
    <tbody>
      <tr><td>{UNICODE_COMBINING}</td><td>$1,200.00</td></tr>
      <tr><td>{UNICODE_EMOJI}</td><td>$2,400.00</td></tr>
    </tbody>
  </table>
  <h2>Details</h2>
  <ul>
    <li>First item</li>
    <li>Second item</li>
  </ul>
</body>
</html>
"""
    p = make_html(tmp_path / "pricing.html", html_doc)
    parts, warnings = parse(p, "html")
    assert warnings == []
    assert len(parts) == 1
    assert_valid_parts(parts)
    part = parts[0]
    assert "Ignored Head Title" not in part.text
    by_loc = {s.location: part.text[s.start : s.end] for s in part.spans}
    assert by_loc["heading 1"] == "Pricing"
    assert by_loc['under "Pricing", paragraph 1'] == f"Overview: {UNICODE_VIETNAMESE}"
    assert by_loc['under "Pricing", table 1, row 1, cell 1'] == "Plan"
    assert by_loc['under "Pricing", table 1, row 2, cell 1'] == UNICODE_COMBINING
    assert by_loc['under "Pricing", table 1, row 2, cell 2'] == "$1,200.00"
    assert by_loc['under "Pricing", table 1, row 3, cell 1'] == UNICODE_EMOJI
    assert by_loc['under "Pricing", heading 2'] == "Details"
    assert by_loc['under "Pricing" > "Details", list item 1'] == "First item"
    assert by_loc['under "Pricing" > "Details", list item 2'] == "Second item"


def test_html_skips_invisible_keeps_aria_hidden_warns_display_none_and_images(tmp_path):
    html_doc = """<html><body>
  <script>var secret_js = "NOPE_SCRIPT";</script>
  <style>.x { content: "NOPE_STYLE"; }</style>
  <noscript>NOPE_NOSCRIPT</noscript>
  <template><p>NOPE_TEMPLATE</p></template>
  <!-- NOPE_COMMENT -->
  <div hidden>NOPE_HIDDEN_ATTR</div>
  <p style="color: red; display: none;">NOPE_DISPLAY_NONE</p>
  <p>Before <span style="DISPLAY:NONE">NOPE_INLINE_NONE</span> after</p>
  <div><span>Hello </span><span>world</span></div>
  <p><span aria-hidden="true">KEEP_ARIA_HIDDEN</span></p>
  <img src="https://example.invalid/a.png" alt="Logo">
  <img src="https://example.invalid/b.png">
</body></html>"""
    p = make_html(tmp_path / "vis.html", html_doc)
    parts, warnings = parse(p, "html")
    assert_valid_parts(parts)
    full = "\n".join(part.text for part in parts)
    for forbidden in (
        "NOPE_SCRIPT",
        "NOPE_STYLE",
        "NOPE_NOSCRIPT",
        "NOPE_TEMPLATE",
        "NOPE_COMMENT",
        "NOPE_HIDDEN_ATTR",
        "NOPE_DISPLAY_NONE",
        "NOPE_INLINE_NONE",
    ):
        assert forbidden not in full
    assert "KEEP_ARIA_HIDDEN" in full
    assert "Before after" in full
    assert "Hello world" in full
    assert any("display:none" in w.lower() for w in warnings)
    assert any("2" in w and "image" in w.lower() for w in warnings)


def test_html_hostile_deep_nesting_huge_colspan_xxe_and_mislabelled(tmp_path):
    # Deeply nested HTML must not cause RecursionError or silent corruption
    deep = make_html(tmp_path / "deep.html", "<div>" * 3000 + "<p>Deep text</p>" + "</div>" * 3000)
    with pytest.raises(DocumentError, match="depth"):
        parse(deep, "html")

    # Table with huge colspan/rowspan must finish quickly in O(1) memory
    huge_table = make_html(
        tmp_path / "colspan.html",
        '<html><body><table><tr><td colspan="100000000" rowspan="99999999">Alpha</td>'
        "<td>Beta</td></tr></table></body></html>",
    )
    parts, warnings = parse(huge_table, "html")
    assert_valid_parts(parts)
    assert parts[0].text == "Alpha | Beta"
    assert any("colspan" in w.lower() or "span" in w.lower() for w in warnings)

    # XXE / XML entity expansion payload must never fetch external files or expand entities
    xxe = make_html(
        tmp_path / "xxe.html",
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">'
        '<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]>'
        "<html><body><p>&xxe; &lol2; SafeText</p></body></html>",
    )
    parts, _ = parse(xxe, "html")
    assert_valid_parts(parts)
    assert "root:" not in parts[0].text
    assert "lolololol" not in parts[0].text
    assert "SafeText" in parts[0].text

    # Mislabelled binary file
    bad = tmp_path / "fake.html"
    bad.write_bytes(make_fake_pdf_bytes())
    with pytest.raises(DocumentError, match="does not match"):
        parse(bad, "html")


def test_docx_order_headers_footers_footnotes_tracked_changes_warnings_and_unicode(tmp_path):
    p = make_docx_rich(tmp_path / "rich.docx")
    parts, warnings = parse(p, "docx")
    assert len(parts) == 1
    assert_valid_parts(parts)
    part = parts[0]
    by_loc = {s.location: part.text[s.start : s.end] for s in part.spans}

    # Document order preserved: Heading 1 -> Paragraph -> Table -> Heading 2 -> Paragraph
    pos_h1 = part.text.index("Executive Summary")
    pos_p1 = part.text.index(UNICODE_VIETNAMESE)
    pos_tbl = part.text.index(UNICODE_COMBINING)
    pos_h2 = part.text.index("Appendix")
    pos_p2 = part.text.index(UNICODE_EMOJI)
    assert pos_h1 < pos_p1 < pos_tbl < pos_h2 < pos_p2

    # Heading, table, header, footer, footnote locations
    assert any("heading 1" in loc and val == "Executive Summary" for loc, val in by_loc.items())
    assert any("heading 2" in loc and val == "Appendix" for loc, val in by_loc.items())
    assert by_loc["table 1, row 1, cell 1"] == "Item"
    assert by_loc["table 1, row 2, cell 1"] == UNICODE_COMBINING
    assert by_loc["table 1, row 2, cell 2"] == "$1,250.00"
    assert any("header" in loc and val == "Confidential Header" for loc, val in by_loc.items())
    assert any("footer" in loc and val == "Footer Page Note" for loc, val in by_loc.items())
    assert any("footnote" in loc and val == "Footnote explanation text" for loc, val in by_loc.items())

    # Tracked insertion included, deletion excluded
    assert "Keep INSERTED_CLAUSE end." in part.text
    assert "DELETED_CLAUSE" not in part.text

    # Skipped items excluded and warned about
    assert "TEXTBOX_SKIPPED" not in part.text
    assert "HIDDEN_COMMENT" not in part.text
    joined_warnings = " | ".join(warnings).lower()
    assert "image" in joined_warnings and "1" in joined_warnings
    assert "text box" in joined_warnings
    assert "comment" in joined_warnings


def test_docx_hostile_inputs(tmp_path):
    valid = make_docx_rich(tmp_path / "valid.docx")

    # Zip bomb (>300 MB uncompressed)
    bomb = make_zip_bomb(tmp_path / "bomb.docx", uncompressed_mb=310, inner_name="word/document.xml")
    with pytest.raises(DocumentError, match="uncompressed|limit|ratio"):
        parse(bomb, "docx")

    # High compression ratio
    ratio = make_high_ratio_zip(tmp_path / "ratio.docx", size_mb=20, inner_name="word/document.xml")
    with pytest.raises(DocumentError, match="ratio"):
        parse(ratio, "docx")

    # Too many members
    many = make_too_many_members_zip(tmp_path / "many.docx", count=5005)
    with pytest.raises(DocumentError, match="members"):
        parse(many, "docx")

    # Billion laughs entity expansion
    bl = inject_xml_in_zip(valid, tmp_path / "laughs.docx", "word/document.xml", BILLION_LAUGHS_XML)
    with pytest.raises(DocumentError, match="DTD|entity"):
        parse(bl, "docx")

    # External entity (XXE)
    xxe = inject_xml_in_zip(valid, tmp_path / "xxe.docx", "word/document.xml", XXE_XML)
    with pytest.raises(DocumentError, match="DTD|entity"):
        parse(xxe, "docx")

    # Truncated file
    trunc = make_truncated_copy(valid, tmp_path / "trunc.docx")
    with pytest.raises(DocumentError, match="corrupt|truncated"):
        parse(trunc, "docx")

    # Mislabelled PDF
    fake = tmp_path / "fake.docx"
    fake.write_bytes(make_fake_pdf_bytes())
    with pytest.raises(DocumentError, match="does not match"):
        parse(fake, "docx")

    # Legacy .doc (OLE2)
    legacy = make_ole2_legacy(tmp_path / "old.doc", "doc")
    with pytest.raises(DocumentError, match="Legacy"):
        parse(legacy, "docx")

    # Encrypted OOXML
    enc = make_encrypted_ooxml(tmp_path / "enc.docx")
    with pytest.raises(DocumentError, match="encrypted|password"):
        parse(enc, "docx")

    # Macro-enabled by suffix and by embedded vbaProject.bin
    docm = tmp_path / "macro.docm"
    docm.write_bytes(valid.read_bytes())
    with pytest.raises(DocumentError, match="Macro"):
        parse(docm, "docx")

    disguised_macro = make_macro_zip(valid, tmp_path / "disguised.docx")
    with pytest.raises(DocumentError, match="Macro"):
        parse(disguised_macro, "docx")


def test_xlsx_values_formulas_dates_hidden_images_and_unicode_spans(tmp_path):
    p = make_xlsx_rich(tmp_path / "rich.xlsx")
    parts, warnings = parse(p, "xlsx")
    assert len(parts) == 3  # Q1, HiddenSheet, EmptySheet
    assert_valid_parts(parts)

    q1, hidden_part, empty_part = parts
    assert q1.label == 'sheet "Q1"'
    assert hidden_part.label == 'sheet "HiddenSheet"'
    assert empty_part.label == 'sheet "EmptySheet"'
    assert empty_part.text == ""
    assert empty_part.spans == []

    # Cell references must not be injected into part.text
    for ref in ("A1", "B2", "B4", "C4"):
        assert ref not in q1.text

    by_loc = {s.location: (q1.text[s.start : s.end], s.detail) for s in q1.spans}
    assert by_loc["A2"] == (UNICODE_VIETNAMESE, {})
    assert by_loc["B2"] == ("0.3", {})  # no float noise from 0.1 + 0.2
    assert by_loc["C2"][0] == "2026-03-15"
    assert by_loc["D2"] == (UNICODE_COMBINING, {})
    assert by_loc["B3"] == ("1250.5", {"number_format": "$#,##0.00"})
    assert by_loc["C3"][0] == "2026-03-15T14:30:00"
    assert by_loc["D3"] == (UNICODE_EMOJI, {})

    # Cached formula shows cached value + detail formula & number_format
    assert by_loc["B4"] == ("1250.8", {"formula": "=SUM(B2:B3)", "number_format": "$#,##0.00"})
    # Uncached formula shows formula text itself + warning
    assert by_loc["C4"] == ("=B3*2", {"formula": "=B3*2"})

    # Hidden sheet included
    h_loc = {s.location: hidden_part.text[s.start : s.end] for s in hidden_part.spans}
    assert h_loc["A1"] == "Secret Adjustment"
    assert h_loc["B1"] == "-50"

    # Warnings name hidden sheet, hidden row, hidden column, uncached formula, and image
    joined = " | ".join(warnings)
    assert "HiddenSheet" in joined
    assert "row" in joined.lower() and "3" in joined
    assert "column" in joined.lower() and "D" in joined
    assert "cached" in joined.lower() or "formula" in joined.lower()
    assert "image" in joined.lower() and "1" in joined


def test_xlsx_long_sheet_splits_with_row_ranges_in_label(tmp_path):
    p = make_xlsx_rows(tmp_path / "long.xlsx", "Ledger", row_count=800, col_count=4)
    parts, warnings = parse(p, "xlsx")
    assert warnings == []
    assert len(parts) >= 2
    assert_valid_parts(parts)
    assert parts[0].label.startswith('sheet "Ledger", rows 1-')
    assert parts[-1].label.endswith("-800")


def test_xlsx_hostile_sparse_limits_encrypted_legacy_macro_and_xml(tmp_path, monkeypatch):
    # Sheet claiming 1,048,576 rows (dimension + row 1,048,576) but holding only 3 rows
    sparse = make_xlsx_sparse_million_rows(tmp_path / "sparse.xlsx")
    parts, warnings = parse(sparse, "xlsx")
    assert warnings == []
    assert len(parts) == 1
    assert_valid_parts(parts)
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc == {
        "A1": "RowOne",
        "B1": "10",
        "A2": "RowTwo",
        "B2": "20",
        "A1048576": "RowLast",
        "B1048576": "30",
    }

    # Per-sheet non-empty cell limit
    small = make_xlsx_rows(tmp_path / "cells.xlsx", "Data", row_count=20, col_count=3)  # 60 cells
    monkeypatch.setattr(parsers, "MAX_SHEET_CELLS", 50)
    with pytest.raises(DocumentError, match="non-empty cells"):
        parse(small, "xlsx")
    monkeypatch.undo()

    # Encrypted workbook
    enc = make_encrypted_ooxml(tmp_path / "enc.xlsx")
    with pytest.raises(DocumentError, match="encrypted|password"):
        parse(enc, "xlsx")

    # Legacy .xls
    legacy = make_ole2_legacy(tmp_path / "old.xls", "xls")
    with pytest.raises(DocumentError, match="Legacy"):
        parse(legacy, "xlsx")

    # Macro-enabled .xlsm
    xlsm = tmp_path / "macro.xlsm"
    xlsm.write_bytes(small.read_bytes())
    with pytest.raises(DocumentError, match="Macro"):
        parse(xlsm, "xlsx")

    # Mislabelled DOCX passed as xlsx
    mis = make_docx_rich(tmp_path / "actually_docx.xlsx")
    with pytest.raises(DocumentError, match="does not match"):
        parse(mis, "xlsx")

    # Truncated xlsx
    trunc = make_truncated_copy(small, tmp_path / "trunc.xlsx")
    with pytest.raises(DocumentError, match="corrupt|truncated"):
        parse(trunc, "xlsx")

    # XXE in sheet XML
    xxe = inject_xml_in_zip(small, tmp_path / "xxe.xlsx", "xl/worksheets/sheet1.xml", XXE_XML)
    with pytest.raises(DocumentError, match="DTD|entity"):
        parse(xxe, "xlsx")


def test_pptx_slides_groups_tables_notes_images_and_unicode_spans(tmp_path):
    p = make_pptx_rich(tmp_path / "deck.pptx")
    parts, warnings = parse(p, "pptx")
    assert len(parts) == 3
    assert_valid_parts(parts)

    s1, s2, s3 = parts
    assert s1.label == "slide 1"
    assert s2.label == "slide 2"
    assert s2.text == ""
    assert s2.spans == []
    assert s3.label == "slide 3"

    # Shape order on slide 1: title -> body -> group -> table -> notes
    pos_title = s1.text.index("Quarterly Review")
    pos_body = s1.text.index(UNICODE_VIETNAMESE)
    pos_g1 = s1.text.index(f"Grouped A: {UNICODE_COMBINING}")
    pos_g2 = s1.text.index("Grouped B: $500.00")
    pos_tbl = s1.text.index(UNICODE_EMOJI)
    pos_notes = s1.text.index("Presenter note: verify Q1 numbers")
    assert pos_title < pos_body < pos_g1 < pos_g2 < pos_tbl < pos_notes

    by_loc_1 = {s.location: s1.text[s.start : s.end] for s in s1.spans}
    assert by_loc_1["title"] == "Quarterly Review"
    assert by_loc_1["table 1, row 1, cell 1"] == "Metric"
    assert by_loc_1["table 1, row 2, cell 1"] == UNICODE_EMOJI
    assert by_loc_1["table 1, row 2, cell 2"] == "$9,900.00"
    assert by_loc_1["notes"] == "Presenter note: verify Q1 numbers"

    by_loc_3 = {s.location: s3.text[s.start : s.end] for s in s3.spans}
    assert by_loc_3["title"] == "Closing"
    assert by_loc_3["notes"] == "Thank the audience"

    assert any("2" in w and "image" in w.lower() for w in warnings)


def test_pptx_hostile_inputs(tmp_path, monkeypatch):
    valid = make_pptx_rich(tmp_path / "valid.pptx")

    # Slide count limit
    monkeypatch.setattr(parsers, "MAX_SLIDES", 2)
    with pytest.raises(DocumentError, match="slides"):
        parse(valid, "pptx")
    monkeypatch.undo()

    # Zip bomb
    bomb = make_zip_bomb(tmp_path / "bomb.pptx", uncompressed_mb=310, inner_name="ppt/presentation.xml")
    with pytest.raises(DocumentError, match="uncompressed|limit|ratio"):
        parse(bomb, "pptx")

    # XXE in slide XML
    xxe = inject_xml_in_zip(valid, tmp_path / "xxe.pptx", "ppt/slides/slide1.xml", XXE_XML)
    with pytest.raises(DocumentError, match="DTD|entity"):
        parse(xxe, "pptx")

    # Truncated pptx
    trunc = make_truncated_copy(valid, tmp_path / "trunc.pptx")
    with pytest.raises(DocumentError, match="corrupt|truncated"):
        parse(trunc, "pptx")

    # Mislabelled xlsx as pptx
    mis = make_xlsx_rows(tmp_path / "actually_xlsx.pptx", "Data", row_count=5, col_count=2)
    with pytest.raises(DocumentError, match="does not match"):
        parse(mis, "pptx")

    # Legacy .ppt
    legacy = make_ole2_legacy(tmp_path / "old.ppt", "ppt")
    with pytest.raises(DocumentError, match="Legacy"):
        parse(legacy, "pptx")

    # Encrypted pptx
    enc = make_encrypted_ooxml(tmp_path / "enc.pptx")
    with pytest.raises(DocumentError, match="encrypted|password"):
        parse(enc, "pptx")

    # Macro-enabled .pptm
    pptm = tmp_path / "macro.pptm"
    pptm.write_bytes(valid.read_bytes())
    with pytest.raises(DocumentError, match="Macro"):
        parse(pptm, "pptx")


def test_all_formats_end_to_end_through_read_document_verify_quote_and_locate(tmp_path):
    """Every format works through documents.read_document (child process), verify_quote, and locate with Unicode."""
    from deepseek_vision.documents import locate, read_document
    from deepseek_vision.quotes import verify_quote

    samples = [
        ("txt", make_txt(tmp_path / "u.txt", f"{UNICODE_VIETNAMESE}\n{UNICODE_COMBINING}\n{UNICODE_EMOJI}\n")),
        ("md", make_md(tmp_path / "u.md", f"# {UNICODE_VIETNAMESE}\n{UNICODE_COMBINING}\n{UNICODE_EMOJI}\n")),
        (
            "csv",
            make_csv(
                tmp_path / "u.csv",
                f'ColA,ColB\n"{UNICODE_VIETNAMESE}","{UNICODE_COMBINING}"\n"{UNICODE_EMOJI}",100\n',
            ),
        ),
        (
            "html",
            make_html(
                tmp_path / "u.html",
                f"<html><body><h1>{UNICODE_VIETNAMESE}</h1>"
                f"<p>{UNICODE_COMBINING}</p><p>{UNICODE_EMOJI}</p></body></html>",
            ),
        ),
        ("docx", make_docx_rich(tmp_path / "u.docx")),
        ("xlsx", make_xlsx_rich(tmp_path / "u.xlsx")),
        ("pptx", make_pptx_rich(tmp_path / "u.pptx")),
    ]
    for fmt, path in samples:
        doc = read_document(path, fmt)
        assert doc.count >= 1
        texts = {num: part.text for num, part in doc.parts.items()}
        for needle in (UNICODE_VIETNAMESE, UNICODE_COMBINING, UNICODE_EMOJI):
            checked = verify_quote(needle, texts)
            assert checked["status"] == "verified", f"{fmt} failed to verify {needle!r}: {checked}"
            places = locate(doc, checked["matches"][0])
            assert places, f"{fmt} failed to locate {needle!r}"
        # Every span in every part satisfies exact slice equality and bounds
        assert_valid_parts(list(doc.parts.values()))


def test_additional_hostile_and_edge_cases(tmp_path):
    import struct
    import zipfile

    import docx
    from lxml import etree
    from pptx import Presentation

    # 1. Zip-flag encrypted OOXML (flag_bits & 0x1)
    valid_docx = make_docx_rich(tmp_path / "base.docx")
    raw_zip = bytearray(valid_docx.read_bytes())
    # Set general-purpose bit flag bit 0 on the first local file header (offset 6) and central directory entry
    raw_zip[6] |= 0x01
    cd_pos = raw_zip.find(b"PK\x01\x02")
    assert cd_pos != -1
    raw_zip[cd_pos + 8] |= 0x01
    zip_enc = tmp_path / "zip_enc.docx"
    zip_enc.write_bytes(bytes(raw_zip))
    with pytest.raises(DocumentError, match="encrypted|password|corrupt"):
        parse(zip_enc, "docx")

    # 2. Lied uncompressed size in zip header (claims 10 bytes, actually inflates to 12 MB of zeros)
    lied = tmp_path / "lied.docx"
    with zipfile.ZipFile(lied, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", b"0" * (12 * 1024 * 1024))
    lied_bytes = bytearray(lied.read_bytes())
    # Patch uncompressed size of word/document.xml in central directory and local header to 10 bytes
    big_size = struct.pack("<I", 12 * 1024 * 1024)
    small_size = struct.pack("<I", 10)
    patched = lied_bytes.replace(big_size, small_size)
    lied.write_bytes(bytes(patched))
    with pytest.raises(DocumentError, match="ratio|uncompressed|corrupt|limit"):
        parse(lied, "docx")

    # 3. Truncated UTF-16 file (odd byte count)
    bad_u16 = tmp_path / "trunc_u16.txt"
    bad_u16.write_bytes(b"\xff\xfeA\x00B")
    with pytest.raises(DocumentError, match="UTF-16"):
        parse(bad_u16, "txt")

    # 4. DOCX table with huge gridSpan must not expand memory
    doc = docx.Document()
    tbl = doc.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "Left"
    tbl.cell(0, 1).text = "Right"
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    tc_pr = tbl.cell(0, 0)._tc.get_or_add_tcPr()
    etree.SubElement(tc_pr, f"{{{w_ns}}}gridSpan", {f"{{{w_ns}}}val": "10000000"})
    p_grid = tmp_path / "gridspan.docx"
    doc.save(p_grid)
    parts, _ = parse(p_grid, "docx")
    assert_valid_parts(parts)
    assert parts[0].text == "Left | Right"

    # 5. PPTX slide exceeding 20,000 chars splits cleanly into slide 1 (part 1), (part 2)
    prs = Presentation()
    sl = prs.slides.add_slide(prs.slide_layouts[1])
    sl.shapes.title.text = "Dense Slide"
    tf = sl.placeholders[1].text_frame
    tf.text = "P001 " + ("x" * 995)
    for i in range(2, 30):
        tf.add_paragraph().text = f"P{i:03d} " + ("x" * 995)
    p_dense = tmp_path / "dense.pptx"
    prs.save(p_dense)
    parts, _ = parse(p_dense, "pptx")
    assert len(parts) >= 2
    assert parts[0].label == "slide 1 (part 1)"
    assert parts[1].label == "slide 1 (part 2)"
    assert_valid_parts(parts)

    # 6. XLSX boolean cells, -0.0, and compressed hidden row ranges (2-4, 7)
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Misc"
    ws["A1"] = True
    ws["B1"] = False
    ws["C1"] = -0.0
    for r in (2, 3, 4, 7):
        ws[f"A{r}"] = f"HiddenRow{r}"
        ws.row_dimensions[r].hidden = True
    p_misc = tmp_path / "misc.xlsx"
    wb.save(p_misc)
    parts, warnings = parse(p_misc, "xlsx")
    assert_valid_parts(parts)
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["A1"] == "TRUE"
    assert by_loc["B1"] == "FALSE"
    assert by_loc["C1"] == "0"
    assert any("2-4, 7" in w for w in warnings)


def test_html_no_gluing_across_blocks_cells_links_custom_elements_and_options(tmp_path):
    cases = [
        (
            "cell_paras",
            "<table><tr><td>Paid</td><td><p>100</p><p>200</p></td></tr></table>",
            ["Paid", "100", "200"],
            ["100200"],
        ),
        (
            "cell_divs",
            "<table><tr><td><div>12</div><div>34</div></td></tr></table>",
            ["12", "34"],
            ["1234"],
        ),
        (
            "nested_table",
            "<table><tr><td>Outer</td><td><table><tr><td>1</td><td>2</td></tr>"
            "<tr><td>3</td><td>4</td></tr></table></td></tr></table>",
            ["Outer", "1", "2", "3", "4"],
            ["1234", "12", "34"],
        ),
        (
            "link_card",
            "<a href='x'><div>Price</div><div>100</div><div>20% off</div></a>",
            ["Price", "100", "20% off"],
            ["Price100", "10020%"],
        ),
        (
            "custom_el",
            "<app-root><p>Total 50</p><p>75 items</p><table><tr><td>A</td><td>9</td></tr></table></app-root>",
            ["Total 50", "75 items", "A", "9"],
            ["5075", "itemsA", "A9"],
        ),
        (
            "my_row",
            "<my-row><div>30</div><div>40</div></my-row>",
            ["30", "40"],
            ["3040"],
        ),
        (
            "options_controls",
            "<select><option>10</option><option>20</option></select><button>Buy</button><label>Qty</label>",
            ["10", "20", "Buy", "Qty"],
            ["1020", "20Buy", "BuyQty"],
        ),
    ]
    for name, body, expected_tokens, forbidden in cases:
        p = make_html(tmp_path / f"{name}.html", f"<html><body>{body}</body></html>")
        parts, _ = parse(p, "html")
        assert_valid_parts(parts)
        full = "\n".join(pt.text for pt in parts)
        for bad in forbidden:
            assert bad not in full, f"{name}: glued {bad!r} in {full!r}"
        pos = -1
        for tok in expected_tokens:
            nxt = full.find(tok, pos + 1)
            assert nxt != -1, f"{name}: missing {tok!r} in {full!r}"
            pos = nxt

    # Custom element preserves inner paragraph & table locations
    p_custom = make_html(
        tmp_path / "custom_loc.html",
        "<html><body><app-root><p>Total 50</p><table><tr><td>A</td><td>9</td></tr></table></app-root></body></html>",
    )
    parts, _ = parse(p_custom, "html")
    locs = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert locs["paragraph 1"] == "Total 50"
    assert locs["table 1, row 1, cell 1"] == "A"
    assert locs["table 1, row 1, cell 2"] == "9"


def test_html_empty_cells_and_colspan_preserve_columns(tmp_path):
    p = make_html(
        tmp_path / "empty_cols.html",
        "<html><body><table>"
        "<tr><th>Item</th><th>2025</th><th>2026</th></tr>"
        "<tr><td>Rent</td><td></td><td>500</td></tr>"
        "<tr><th colspan='2'>Group</th><th>Total</th></tr>"
        "</table></body></html>",
    )
    parts, _ = parse(p, "html")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines[0] == "Item | 2025 | 2026"
    assert lines[1] == "Rent |  | 500"
    assert lines[2] == "Group |  | Total"
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["table 1, row 2, cell 1"] == "Rent"
    assert "table 1, row 2, cell 2" not in by_loc
    assert by_loc["table 1, row 2, cell 3"] == "500"


def test_html_superscript_after_digit_and_strikethrough_warning(tmp_path):
    p = make_html(
        tmp_path / "sup_strike.html",
        "<html><body>"
        "<p>Amount 1,000<sup>1</sup> and 10<sup>2</sup> and m<sup>2</sup></p>"
        "<p>Price <del>$100</del> <s>$90</s> $80</p>"
        "</body></html>",
    )
    parts, warnings = parse(p, "html")
    assert_valid_parts(parts)
    assert "1,000^1" in parts[0].text
    assert "10^2" in parts[0].text
    assert "m2" in parts[0].text
    assert "1,0001" not in parts[0].text
    assert "102" not in parts[0].text
    assert any("struck" in w.lower() or "strike" in w.lower() for w in warnings)


def test_html_declared_charset_and_utf8_bom_precedence(tmp_path):
    raw_1251 = "<html><head><meta charset=windows-1251></head><body><p>Итого 100</p></body></html>".encode("cp1251")
    p1 = tmp_path / "cp1251.html"
    p1.write_bytes(raw_1251)
    parts, warnings = parse(p1, "html")
    assert_valid_parts(parts)
    assert parts[0].text == "Итого 100"
    assert warnings == []

    raw_equiv = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1251"></head>'
        "<body><p>Сумма 200</p></body></html>"
    ).encode("cp1251")
    p2 = tmp_path / "equiv.html"
    p2.write_bytes(raw_equiv)
    parts2, warnings2 = parse(p2, "html")
    assert parts2[0].text == "Сумма 200"
    assert warnings2 == []

    # UTF-8 BOM must win over <meta charset=windows-1251>
    raw_bom = b"\xef\xbb\xbf" + (
        "<html><head><meta charset=windows-1251></head><body><p>Итого 300</p></body></html>"
    ).encode("utf-8")
    p3 = tmp_path / "bom_wins.html"
    p3.write_bytes(raw_bom)
    parts3, warnings3 = parse(p3, "html")
    assert parts3[0].text == "Итого 300"
    assert warnings3 == []


def test_html_random_nested_property_no_gluing_no_loss(tmp_path):
    """Property test: random nested HTML tokens come out separated, in order, exactly once."""
    import random
    import re

    rng = random.Random(20261230)
    containers = ["div", "section", "a", "my-card", "app-box", "p", "li", "button", "label"]

    for trial in range(15):
        tokens: list[str] = []

        def next_tok() -> str:
            t = f"TOK{len(tokens):04d}"
            tokens.append(t)
            return t

        def build(depth: int) -> str:
            if depth >= 4 or (depth > 0 and rng.random() < 0.35):
                kind = rng.choice(["block", "select", "table", "br_inline", "link_card"])
                if kind == "select":
                    return f"<select><option>{next_tok()}</option><option>{next_tok()}</option></select>"
                if kind == "table":
                    return (
                        f"<table><tr><td><div>{next_tok()}</div><div>{next_tok()}</div></td>"
                        f"<td>{next_tok()}</td></tr></table>"
                    )
                if kind == "br_inline":
                    return f"<div><span>{next_tok()}</span><br><b>{next_tok()}</b></div>"
                if kind == "link_card":
                    return f"<a href='x'><div>{next_tok()}</div><div>{next_tok()}</div></a>"
                return f"<div>{next_tok()}</div>"
            tag = rng.choice(containers)
            if tag == "li":
                inner = "".join(build(depth + 1) for _ in range(rng.randint(1, 3)))
                return f"<ul><li>{inner}</li></ul>"
            inner = "".join(build(depth + 1) for _ in range(rng.randint(2, 3)))
            return f"<{tag}>{inner}</{tag}>"

        body = "".join(build(0) for _ in range(4))
        p = make_html(tmp_path / f"rand_{trial}.html", f"<html><body>{body}</body></html>")
        parts, _ = parse(p, "html")
        assert_valid_parts(parts)
        full = "\n".join(pt.text for pt in parts)
        found = re.findall(r"\bTOK\d{4}\b", full)
        assert found == tokens, f"trial {trial}: mismatch\nfull={full!r}\nfound={found}\nexpected={tokens}"


def test_csv_delimiter_priority_over_decimal_commas_and_empty_cell_slots(tmp_path):
    # P5: semicolon with decimal commas (no header)
    p_semi = make_csv(tmp_path / "semi.csv", "x;1,5\ny;2,5\nz;3,5\n")
    parts, _ = parse(p_semi, "csv")
    assert_valid_parts(parts)
    assert parts[0].text == "x | 1,5\ny | 2,5\nz | 3,5"

    # P5: tab with thousands commas (fewer columns than comma!)
    p_tab = make_csv(tmp_path / "tab.tsv", "1,234\t5,678\n3,456\t7,890\n")
    parts, _ = parse(p_tab, "csv")
    assert_valid_parts(parts)
    assert parts[0].text == "1,234 | 5,678\n3,456 | 7,890"

    # P5: pipe with decimal commas
    p_pipe = make_csv(tmp_path / "pipe.csv", "Item|1,50|2,50\nRent|3,00|4,00\n")
    parts, _ = parse(p_pipe, "csv")
    assert_valid_parts(parts)
    assert parts[0].text == "Item | 1,50 | 2,50\nRent | 3,00 | 4,00"

    # P2: empty cell keeps column alignment ("Rent |  | 500") with no span for empty cell
    p_empty = make_csv(tmp_path / "empty.csv", "Item,2025,2026\nRent,,500\n")
    parts, _ = parse(p_empty, "csv")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["Item | 2025 | 2026", "Rent |  | 500"]
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["row 2, column 1 (Item)"] == "Rent"
    assert "row 2, column 2 (2025)" not in by_loc
    assert by_loc["row 2, column 3 (2026)"] == "500"


def test_docx_sdt_tables_equations_symbols_endnotes_numbering_sup_strike_vanish_and_empty_cells(tmp_path):
    import io
    import zipfile

    import docx
    from docx.oxml import parse_xml

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    w_decl = f'xmlns:w="{w_ns}"'

    d = docx.Document()
    # P6: Automatic list numbering via style ("List Number")
    d.add_paragraph("Clause one", style="List Number")
    d.add_paragraph("Clause two", style="List Number")

    # P3: w:sym + m:oMath + w:bdo + w:dir + w:customXml paragraph
    p_sym = d.add_paragraph("Area is ")
    p_sym._p.append(parse_xml(f'<w:r {w_decl}><w:sym w:font="Symbol" w:char="F0B3"/></w:r>'))
    p_sym.add_run(" 5")

    p_math = d.add_paragraph("Formula: ")
    p_math._p.append(
        parse_xml(
            '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:r><m:t>x=42</m:t></m:r></m:oMath>"
        )
    )

    p_bdo = d.add_paragraph("Dir: ")
    p_bdo._p.append(parse_xml(f'<w:bdo {w_decl} w:val="ltr"><w:r><w:t>BDO_OK</w:t></w:r></w:bdo>'))
    p_bdo._p.append(parse_xml(f'<w:dir {w_decl} w:val="ltr"><w:r><w:t> DIR_OK</w:t></w:r></w:dir>'))

    d.element.body.append(
        parse_xml(
            f'<w:customXml {w_decl} w:element="clause">'
            f"<w:p><w:r><w:t>CUSTOM_XML_TEXT</w:t></w:r></w:p></w:customXml>"
        )
    )
    d.element.body.append(
        parse_xml(
            f'<w:altChunk {w_decl} '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:id="rId99"/>'
        )
    )

    # P4: superscript after digit vs after letter
    p_sup = d.add_paragraph("Value 1,000")
    r_sup = p_sup.add_run("1")
    r_sup.font.superscript = True
    p_sup.add_run(" and m")
    r_sup2 = p_sup.add_run("2")
    r_sup2.font.superscript = True

    # P7: struck-through and hidden text
    p_sv = d.add_paragraph("Price ")
    r_strike = p_sv.add_run("$100")
    r_strike.font.strike = True
    p_sv.add_run(" ")
    r_vanish = p_sv.add_run("SECRET_VANISH")
    r_vanish.font.hidden = True
    p_sv.add_run("$80")

    # P2 & P3: table with empty cell, gridSpan=2, w:sdt-wrapped row AND w:sdt-wrapped cell
    tbl = d.add_table(rows=4, cols=3)
    for c_i, txt in enumerate(["Item", "2025", "2026"]):
        tbl.cell(0, c_i).text = txt
    tbl.cell(1, 0).text = "Rent"
    tbl.cell(1, 1).text = ""
    tbl.cell(1, 2).text = "500"
    tbl.cell(2, 0).text = "SDT_ROW"
    tbl.cell(2, 1).text = "SDT_CELL"
    tbl.cell(2, 2).text = "AFTER_SDT_CELL"
    tbl.cell(3, 0).text = "MergedHead"
    tbl.cell(3, 2).text = "TailCol"
    # Make row 3 cell 0 have gridSpan=2 and remove cell 1
    tr3 = tbl._tbl.tr_lst[3]
    tc3_0, tc3_1 = tr3.tc_lst[0], tr3.tc_lst[1]
    tc3_0.get_or_add_tcPr().append(parse_xml(f'<w:gridSpan {w_decl} w:val="2"/>'))
    tr3.remove(tc3_1)

    # Wrap row 2 cell 1 in w:sdt, AND wrap row 2 itself in w:sdt
    tr2 = tbl._tbl.tr_lst[2]
    tc2_1 = tr2.tc_lst[1]
    sdt_tc = parse_xml(f"<w:sdt {w_decl}><w:sdtContent/></w:sdt>")
    tc2_1.addprevious(sdt_tc)
    sdt_tc[0].append(tc2_1)
    sdt_tr = parse_xml(f"<w:sdt {w_decl}><w:sdtContent/></w:sdt>")
    tr2.addprevious(sdt_tr)
    sdt_tr[0].append(tr2)

    raw_buf = io.BytesIO()
    d.save(raw_buf)
    raw_buf.seek(0)

    # Inject word/endnotes.xml and relationship
    endnotes_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:endnotes {w_decl}>'
        f'<w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:t>---</w:t></w:r></w:p></w:endnote>'
        f'<w:endnote w:id="1"><w:p><w:r><w:t>Endnote legal caveat</w:t></w:r></w:p></w:endnote>'
        f"</w:endnotes>"
    ).encode("utf-8")

    out_path = tmp_path / "full_docx.docx"
    with zipfile.ZipFile(raw_buf, "r") as zin, zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/_rels/document.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rIdEndnotes" '
                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" '
                    b'Target="endnotes.xml"/></Relationships>',
                )
            elif item.filename == "[Content_Types].xml":
                data = data.replace(
                    b"</Types>",
                    b'<Override PartName="/word/endnotes.xml" '
                    b'ContentType="application/vnd.openxmlformats-officedocument.'
                    b'wordprocessingml.endnotes+xml"/></Types>',
                )
            zout.writestr(item, data)
        zout.writestr("word/endnotes.xml", endnotes_xml)

    parts, warnings = parse(out_path, "docx")
    assert_valid_parts(parts)
    full = "\n".join(pt.text for pt in parts)
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}

    # P3: equations, bdo, dir, customXml, sdt row/cell, endnotes all present
    assert "Formula: x=42" in full
    assert "BDO_OK" in full and "DIR_OK" in full
    assert "CUSTOM_XML_TEXT" in full
    assert "SDT_ROW | SDT_CELL | AFTER_SDT_CELL" in full
    assert by_loc["table 1, row 3, cell 2"] == "SDT_CELL"
    assert by_loc["table 1, row 3, cell 3"] == "AFTER_SDT_CELL"
    assert any("endnote" in loc and val == "Endnote legal caveat" for loc, val in by_loc.items())

    # P2: empty cell slot & gridSpan=2 alignment
    assert "Rent |  | 500" in full
    assert "MergedHead |  | TailCol" in full

    # P4: superscript after digit gets '^'
    assert "1,000^1" in full
    assert "1,0001" not in full
    assert "m2" in full

    # P7: hidden text skipped, struck-through warned
    assert "SECRET_VANISH" not in full
    assert "$80" in full

    # Warnings cover numbering (P6), symbol (P3), altChunk (P3), vanish (P7), strike (P7)
    joined_w = " | ".join(warnings).lower()
    assert "number" in joined_w
    assert "symbol" in joined_w or "w:sym" in joined_w
    assert "altchunk" in joined_w
    assert "hidden" in joined_w or "vanish" in joined_w
    assert "struck" in joined_w or "strike" in joined_w


def test_xlsx_empty_cells_comments_charts_textboxes_durations_big_ints_and_dtd_bin(tmp_path):
    import datetime as dt
    import zipfile

    import openpyxl
    from openpyxl.chart import BarChart, Reference
    from openpyxl.comments import Comment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Report"
    ws["A1"] = "Item"
    ws["B1"] = "2025"
    ws["C1"] = "2026"
    ws["A2"] = "Rent"
    ws["C2"] = 500  # B2 is empty -> must produce "Rent |  | 500"
    ws["A3"] = "Far"
    ws.cell(3, 150, "End")  # gap > 100 columns -> capped padding
    ws["A4"] = dt.timedelta(hours=36)
    ws["A4"].number_format = "[h]:mm"
    ws["B4"] = dt.timedelta(hours=36, minutes=5, seconds=12)
    ws["B4"].number_format = "[h]:mm:ss"
    ws["C4"] = 12345678901234567  # 17 digits stored by openpyxl as 1.234567890123457e+16
    ws["A1"].comment = Comment("excludes tax", "author")

    chart = BarChart()
    chart.add_data(Reference(ws, min_col=3, min_row=1, max_row=2))
    ws.add_chart(chart, "E5")

    p = tmp_path / "extra.xlsx"
    wb.save(p)

    # Also inject a drawing text box (<xdr:sp><xdr:txBody>...) into xl/drawings/drawing1.xml
    p2 = tmp_path / "extra_tb.xlsx"
    tb_xml = (
        b'<xdr:twoCellAnchor xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">'
        b"<xdr:sp><xdr:txBody><a:p xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\">"
        b"<a:r><a:t>BOX_TEXT</a:t></a:r></a:p></xdr:txBody></xdr:sp></xdr:twoCellAnchor>"
    )
    with zipfile.ZipFile(p, "r") as zin, zipfile.ZipFile(p2, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/drawings/drawing1.xml":
                data = data.replace(b"</xdr:wsDr>", tb_xml + b"</xdr:wsDr>").replace(
                    b"</wsDr>", tb_xml + b"</wsDr>"
                )
            zout.writestr(item, data)

    parts, warnings = parse(p2, "xlsx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines[0] == "Item | 2025 | 2026"
    assert lines[1] == "Rent |  | 500"
    assert lines[2] == "Far |  | End"
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["A4"] == "36:00"
    assert by_loc["B4"] == "36:05:12"
    assert by_loc["C4"] == "12345678901234570"

    joined_w = " | ".join(warnings).lower()
    assert "comment" in joined_w
    assert "chart" in joined_w
    assert "text box" in joined_w

    # P10: DTD inside a non-.xml member (e.g. sheet1.bin) is also refused
    p_dtd = tmp_path / "dtd_bin.xlsx"
    with zipfile.ZipFile(p, "r") as zin, zipfile.ZipFile(p_dtd, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("xl/worksheets/sheet1.bin", XXE_XML)
    with pytest.raises(DocumentError, match="DTD|entity"):
        parse(p_dtd, "xlsx")


def test_pptx_charts_hidden_slide_odd_shape_linebreaks_empty_cells_smartart_and_altcontent(tmp_path):
    from lxml import etree
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[5])
    s1.shapes.title.text = "Sales\x0bOverview"  # P11: vertical tab line break

    # P8: Chart with categories and series
    cd = CategoryChartData()
    cd.categories = ["Q1", "Q2"]
    cd.add_series("Rev", (10, 20))
    chart_shape = s1.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(4), Inches(3), cd)
    chart_shape.chart.has_title = True
    chart_shape.chart.chart_title.text_frame.text = "Quarterly Rev"

    # P2: Table with empty middle cell
    tbl = s1.shapes.add_table(2, 3, Inches(1), Inches(4.5), Inches(6), Inches(1.2)).table
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 1).text = "2025"
    tbl.cell(0, 2).text = "2026"
    tbl.cell(1, 0).text = "Rent"
    tbl.cell(1, 1).text = ""
    tbl.cell(1, 2).text = "500"

    # P9: Odd <p:sp> with neither geometry nor txBox="1" (triggers NotImplementedError on shape.shape_type)
    p_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    mc_ns = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    odd_sp = etree.fromstring(
        f'<p:sp xmlns:p="{p_ns}" xmlns:a="{a_ns}">'
        f'<p:nvSpPr><p:cNvPr id="99" name="Odd"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
        f"<p:spPr/>"
        f"<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>ODD_SHAPE_OK</a:t></a:r></a:p></p:txBody>"
        f"</p:sp>"
    )
    s1.shapes._spTree.append(odd_sp)

    # P8: SmartArt / generic graphicFrame (neither table nor chart)
    smartart_gf = etree.fromstring(
        f'<p:graphicFrame xmlns:p="{p_ns}" xmlns:a="{a_ns}">'
        f'<p:nvGraphicFramePr><p:cNvPr id="100" name="Diagram"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
        f'<p:xfrm><a:off x="0" y="0"/><a:ext cx="1000" cy="1000"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/diagram"/></a:graphic>'
        f"</p:graphicFrame>"
    )
    s1.shapes._spTree.append(smartart_gf)

    # P8: mc:AlternateContent shape on slide
    alt_el = etree.fromstring(
        f'<mc:AlternateContent xmlns:mc="{mc_ns}" xmlns:p="{p_ns}" xmlns:a="{a_ns}">'
        f'<mc:Choice Requires="p14"><p:sp><p:nvSpPr><p:cNvPr id="101" name="Alt"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
        f"<p:spPr/><p:txBody><a:bodyPr/><a:p><a:r><a:t>ALT_CONTENT_TEXT</a:t></a:r></a:p></p:txBody></p:sp></mc:Choice>"
        f"</mc:AlternateContent>"
    )
    s1.shapes._spTree.append(alt_el)

    # P8: Hidden slide
    s1._element.set("show", "0")

    p = tmp_path / "adv.pptx"
    prs.save(p)

    parts, warnings = parse(p, "pptx")
    assert_valid_parts(parts)
    text = parts[0].text
    assert "\x0b" not in text
    assert "Sales\nOverview" in text
    assert "Quarterly Rev" in text
    assert "Q1" in text and "Q2" in text and "Rev" in text and "10" in text and "20" in text
    assert "Rent |  | 500" in text
    assert "ODD_SHAPE_OK" in text
    assert "ALT_CONTENT_TEXT" in text

    joined_w = " | ".join(warnings).lower()
    assert "hidden" in joined_w and "slide 1" in joined_w
    assert "graphic" in joined_w or "smartart" in joined_w


def test_docx_and_pptx_xml_text_coverage_property(tmp_path):
    """Every text token in DOCX/PPTX XML is either returned in part.text or accounted for by a warning."""
    import zipfile

    from lxml import etree

    # DOCX coverage across body, tables, sdt, customXml, bdo, math, headers/footers, footnotes, endnotes
    p_docx = make_docx_rich(tmp_path / "cov.docx")
    parts, warnings = parse(p_docx, "docx")
    full_docx = "\n".join(pt.text for pt in parts)
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    t_tag = f"{{{w_ns}}}t"
    del_tag = f"{{{w_ns}}}del"
    txbx_tag = f"{{{w_ns}}}txbxContent"

    with zipfile.ZipFile(p_docx, "r") as zf:
        for name in zf.namelist():
            if not (name.startswith("word/") and name.endswith(".xml")):
                continue
            if name in ("word/styles.xml", "word/settings.xml", "word/fontTable.xml", "word/numbering.xml"):
                continue
            if name == "word/comments.xml":
                assert any("comment" in w.lower() for w in warnings)
                continue
            root = etree.fromstring(zf.read(name))
            for t_el in root.iter(t_tag):
                txt = (t_el.text or "").strip()
                if not txt or txt == "---":
                    continue
                ancestors = {a.tag for a in t_el.iterancestors()}
                if del_tag in ancestors:
                    assert txt not in full_docx
                elif txbx_tag in ancestors:
                    assert any("text box" in w.lower() for w in warnings)
                else:
                    assert txt in full_docx, f"DOCX XML text {txt!r} from {name} lost without warning"

    # PPTX coverage across slides, groups, tables, charts, notes
    p_pptx = make_pptx_rich(tmp_path / "cov.pptx")
    parts, warnings = parse(p_pptx, "pptx")
    full_pptx = "\n".join(pt.text for pt in parts)
    a_t_tag = "{http://schemas.openxmlformats.org/drawingml/2006/main}t"
    with zipfile.ZipFile(p_pptx, "r") as zf:
        for name in zf.namelist():
            if not (
                (name.startswith("ppt/slides/slide") or name.startswith("ppt/notesSlides/notesSlide"))
                and name.endswith(".xml")
            ):
                continue
            root = etree.fromstring(zf.read(name))
            for t_el in root.iter(a_t_tag):
                txt = (t_el.text or "").strip()
                if not txt or txt.isdigit():
                    continue
                assert txt in full_pptx, f"PPTX XML text {txt!r} from {name} lost without warning"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<table><tr><td><p>100</p><p>200</p></td><td>300</td></tr></table>", "100 200 300"),
        ("<a href=x><div>Pump</div><div>450</div></a><a href=y><h3>Fan</h3><span>90</span></a>", "Pump 450 Fan 90"),
        ("<span>1<div>2</div>3</span><b><p>4</p><p>5</p></b>", "1 2 3 4 5"),
        ("<h2><div>1</div><div>2</div></h2>", "1 2"),
        ("<x-app><p>1</p><p>2</p><table><tr><td>3</td><td>4</td></tr></table></x-app>", "1 2 3 4"),
        ("<dl><div><dt>Price</dt><dd>5<br>6</dd></div><dt>Tax</dt><dd>7</dd></dl>", "Price 5 6 Tax 7"),
        (
            "<table><tr><td>1<table><caption>2</caption><tr><td>3</td></tr></table>4</td><td>5</td></tr></table>",
            "1 2 3 4 5",
        ),
        ("<ul><li>1<li>2<ul><li>3</ul></ul><p>4<p>5", "1 2 3 4 5"),
        ("<p>1<b>2</b>3<wbr>4<!-- 9 -->5</p>", "12345"),
        # Touching inline elements get a space when both touching chars are alphanumeric and at least one is a digit
        ("<p><span>Total</span><span>100</span></p>", "Total 100"),
        ("<p><span>100</span><span>200</span></p>", "100 200"),
        ("<p>1<b>2</b><i>3</i><wbr>4<!-- 9 -->5</p>", "12 345"),
        ("<p>H<nobr>2</nobr>O and un<b>believ</b>able</p>", "H2O and unbelievable"),
        ("<p>1&nbsp;2&#32;3&#x3000;4&ampx</p><pre>5\t6\n7</pre>", "1 2 3 4&x 5 6 7"),
        ("<select><option>1<option>2</select><button>3</button> <label>4</label>", "1 2 3 4"),
        # Irregular tables
        ("<table><form><tr><td>1</td><td>2</td></tr></form></table>", "1 2"),
        ("<table><tr><form><td>1</td><td>2</td></form></tr></table>", "1 2"),
        ("<table><tbody><x-row><td>1</td><td>2</td></x-row></tbody></table>", "1 2"),
        ("<table><td>1</td><td>2</td></table>", "1 2"),
        ("<table><div>1</div><tr><td>2</td></tr></table>", "1 2"),
        # Content after </html> and multiple bodies
        ("<html><body><p>1</p></body></html><p>2</p>", "1 2"),
        ("<html><body><p>1</p></body></html><html><body><p>2</p></body></html>", "1 2"),
        # Inline layout styles, stray </p>, closed vs open <dialog>
        ('<div style="display:flex"><span>100</span><span>200</span></div>', "100 200"),
        ('<span style="display: block">1</span><span style="display: block">2</span>', "1 2"),
        ('<span style="position:absolute">100</span>200', "100 200"),
        ("100</p>200", "100 200"),
        ("<dialog>Hidden</dialog><dialog open>Shown</dialog>", "Shown"),
    ],
)
def test_html_browser_expected_words(tmp_path, html, expected):
    p = make_html(tmp_path / "page.html", html)
    parts, _ = parse(p, "html")
    assert_valid_parts(parts)
    got = " ".join(part.text for part in parts).replace(" | ", " ").split()
    assert got == expected.split()


@pytest.mark.parametrize(
    ("charset", "codec", "text"),
    [
        ("iso-8859-1", "cp1252", "100\u20ac it\u2019s"),
        ("latin1", "cp1252", "Price \u20ac100"),
        ("gb2312", "gbk", "\u4ef7\u683c\u9555"),
        ("shift_jis", "cp932", "\u2460\u4fa1\u683c"),
        ("euc-kr", "cp949", "\ub620\uac00\uaca9"),
        ("utf-16", "utf-8", "caf\u00e9"),
    ],
)
def test_html_browser_charset_aliases(tmp_path, charset, codec, text):
    html = f'<html><head><meta charset="{charset}"></head><body><p>{text}</p></body></html>'
    p = tmp_path / "charset.html"
    p.write_bytes(html.encode(codec))
    parts, _ = parse(p, "html")
    assert_valid_parts(parts)
    assert parts[0].text == text


def test_html_charset_comment_utf7_invalid_utf8_and_rowspan(tmp_path):
    # Charset inside HTML comment must be ignored
    p_cm = tmp_path / "comment_charset.html"
    p_cm.write_bytes('<!-- <meta charset="windows-1251"> --><p>Tiếng Việt</p>'.encode("utf-8"))
    parts, warnings = parse(p_cm, "html")
    assert parts[0].text == "Tiếng Việt"
    assert warnings == []

    # Non-browser charset utf-7 must not be executed as UTF-7
    p_u7 = tmp_path / "utf7.html"
    p_u7.write_bytes(b'<meta charset="utf-7"><p>+ADw-x</p>')
    parts, _ = parse(p_u7, "html")
    assert parts[0].text == "+ADw-x"

    # R4: One invalid byte in UTF-8 page replaces only the bad byte (does not turn Vietnamese into cp1252)
    p_bad = tmp_path / "bad_utf8.html"
    p_bad.write_bytes("<html><body><p>Tiếng Việt ".encode("utf-8") + b"\xff" + b"</p></body></html>")
    parts, warnings = parse(p_bad, "html")
    assert "Tiếng Việt" in parts[0].text
    assert "Tiáº¿ng" not in parts[0].text
    assert any("invalid" in w.lower() for w in warnings)

    # R5: HTML rowspan preserves column alignment on subsequent rows
    p_rs = make_html(
        tmp_path / "rowspan.html",
        "<table>"
        "<tr><th>Item</th><th>2025</th><th>2026</th></tr>"
        "<tr><td rowspan='2'>Rent</td><td>1</td><td>2</td></tr>"
        "<tr><td>3</td><td>4</td></tr>"
        "</table>",
    )
    parts, _ = parse(p_rs, "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["Item | 2025 | 2026", "Rent | 1 | 2", " | 3 | 4"]


@pytest.mark.parametrize(
    "html",
    [
        "<p>" + "1<sup>2</sup>" * 50_000 + "</p>",
        "<b>" * 200 + "<div>x</div>" + "<i>a</i>" * 25_000,
    ],
    ids=["superscripts", "nested inline tags"],
)
def test_html_linear_time_on_1mb_sup_and_nested_inline(tmp_path, html):
    import time

    p = make_html(tmp_path / "linear.html", html)
    start = time.process_time()
    parts, _ = parse(p, "html")
    elapsed = time.process_time() - start
    assert_valid_parts(parts)
    assert elapsed < 2.0


def test_csv_title_row_above_table_does_not_disqualify_semicolon_or_tab(tmp_path):
    # R2: Title line above a semicolon table with decimal commas
    p1 = make_csv(tmp_path / "titled.csv", "Report\n\nitem;q1;q2\na;1,5;2,5\nb;3,5;4,5\n")
    parts, _ = parse(p1, "csv")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines[0] == "Report"
    assert lines[1] == "item | q1 | q2"
    assert lines[2] == "a | 1,5 | 2,5"
    assert lines[3] == "b | 3,5 | 4,5"

    # Comma CSV with quoted semicolons must still choose comma (not split inside quotes)
    p3 = make_csv(tmp_path / "quoted_semi.csv", 'name,note\nx,"a;b"\ny,"c;d"\n')
    parts3, _ = parse(p3, "csv")
    assert parts3[0].text.splitlines() == ["name | note", "x | a;b", "y | c;d"]

    # Short title row containing the delimiter ("Bericht;") + decimal commas must choose semicolon
    p4 = make_csv(tmp_path / "bericht.csv", "Bericht;\nPos;2024;2023\na;1,5;2,5\nb;3,5;4,5\n")
    parts4, _ = parse(p4, "csv")
    assert parts4[0].text.splitlines() == ["Bericht", "Pos | 2024 | 2023", "a | 1,5 | 2,5", "b | 3,5 | 4,5"]

    # Comma CSV with semicolon inside an unquoted label on one row must still choose comma
    p5 = make_csv(tmp_path / "label_semi.csv", "Pos,2020,2021\nA; B,1.5,2.5\nRent,3,4\nTotal,5,6\n")
    parts5, _ = parse(p5, "csv")
    assert parts5[0].text.splitlines() == ["Pos | 2020 | 2021", "A; B | 1.5 | 2.5", "Rent | 3 | 4", "Total | 5 | 6"]


def test_docx_math_structure_gridbefore_ptab_sym_ruby_fnref_and_multirun_sup(tmp_path):
    import docx
    from docx.oxml import parse_xml

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    m_ns = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    w_decl = f'xmlns:w="{w_ns}"'
    m_decl = f'xmlns:m="{m_ns}"'

    d = docx.Document()

    # R1: OMML fraction 10/25 followed by 3^2 must not glue into "102532"
    p_eq = d.add_paragraph("Calc: ")
    p_eq._p.append(
        parse_xml(
            f"<m:oMath {m_decl}>"
            "<m:f><m:num><m:r><m:t>10</m:t></m:r></m:num><m:den><m:r><m:t>25</m:t></m:r></m:den></m:f>"
            "<m:sSup><m:e><m:r><m:t>3</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>"
            "</m:oMath>"
        )
    )

    # R6: w:ptab and w:sym between digits must not glue
    p_ptab = d.add_paragraph("12")
    p_ptab._p.append(
        parse_xml(f'<w:r {w_decl}><w:ptab w:relativeTo="margin" w:alignment="right" w:leader="none"/></w:r>')
    )
    p_ptab.add_run("34")

    p_sym = d.add_paragraph("56")
    p_sym._p.append(parse_xml(f'<w:r {w_decl}><w:sym w:font="Symbol" w:char="F0B3"/></w:r>'))
    p_sym.add_run("78")

    # R7: w:ruby, w:footnoteReference between digits, and 2-run superscript ("1,000^12", not "1,000^1^2")
    p_ruby = d.add_paragraph("Ruby: ")
    p_ruby._p.append(
        parse_xml(
            f"<w:r {w_decl}><w:ruby>"
            "<w:rt><w:r><w:t>にほん</w:t></w:r></w:rt>"
            "<w:rubyBase><w:r><w:t>日本</w:t></w:r></w:rubyBase>"
            "</w:ruby></w:r>"
        )
    )

    p_fn = d.add_paragraph("100")
    p_fn._p.append(parse_xml(f'<w:r {w_decl}><w:footnoteReference w:id="1"/></w:r>'))
    p_fn.add_run("200")

    p_sup2 = d.add_paragraph("1,000")
    r1 = p_sup2.add_run("1")
    r1.font.superscript = True
    r2 = p_sup2.add_run("2")
    r2.font.superscript = True

    # R5: w:gridBefore leaves empty leading column slot
    tbl = d.add_table(rows=2, cols=3)
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 1).text = "2025"
    tbl.cell(0, 2).text = "2026"
    tbl.cell(1, 1).text = "3"
    tbl.cell(1, 2).text = "4"
    tr1 = tbl._tbl.tr_lst[1]
    tr1.remove(tr1.tc_lst[0])
    tr1.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {w_decl} w:val="1"/>'))

    p = tmp_path / "docx_r1_r7.docx"
    d.save(p)

    parts, warnings = parse(p, "docx")
    assert_valid_parts(parts)
    full = "\n".join(pt.text for pt in parts)

    assert "10/25 3^2" in full and "102532" not in full
    assert "12\t34" in full and "1234" not in full
    assert "56 78" in full and "5678" not in full
    assert "日本" in full
    assert "100 200" in full and "100200" not in full
    assert "1,000^12" in full and "1,000^1^2" not in full
    assert " | 3 | 4" in full
    assert any("symbol" in w.lower() for w in warnings)


def test_xlsx_literal_17_digit_int_and_docx_linear_time_superscripts(tmp_path):
    import time
    import zipfile

    import docx
    import openpyxl

    # Literal <v>12345678901234567</v> in XLSX XML preserves every digit verbatim
    p_raw = tmp_path / "raw_int.xlsx"
    wb = openpyxl.Workbook()
    wb.active["A1"] = 1
    wb.save(p_raw)
    p_big = tmp_path / "big_int.xlsx"
    with zipfile.ZipFile(p_raw) as zin, zipfile.ZipFile(p_big, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<v>1</v>", b"<v>12345678901234567</v>")
            zout.writestr(item, data)
    parts, _ = parse(p_big, "xlsx")
    assert_valid_parts(parts)
    assert parts[0].text == "12345678901234567"

    # Linear time on 20,000 superscript runs in one DOCX paragraph
    p_doc = tmp_path / "many_sup.docx"
    d = docx.Document()
    d.save(p_doc)
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    sup_runs = (
        '<w:r><w:t>1</w:t></w:r>'
        '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>2</w:t></w:r>'
    ) * 20_000
    doc_xml = f'<w:document xmlns:w="{w_ns}"><w:body><w:p>{sup_runs}</w:p></w:body></w:document>'.encode()
    p_many = tmp_path / "many_sup2.docx"
    with zipfile.ZipFile(p_doc) as zin, zipfile.ZipFile(p_many, "w", compression=zipfile.ZIP_STORED) as zout:
        for item in zin.infolist():
            zout.writestr(item.filename, doc_xml if item.filename == "word/document.xml" else zin.read(item.filename))
    t0 = time.process_time()
    parts, _ = parse(p_many, "docx")
    elapsed = time.process_time() - t0
    assert_valid_parts(parts)
    assert elapsed < 2.0
    assert parts[0].text.startswith("1^2 1^2")


def test_pptx_alternate_content_preserves_order_and_inside_groups(tmp_path):
    from lxml import etree
    from pptx import Presentation
    from pptx.util import Inches

    mc_ns = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])
    tb1 = s.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    tb1.text_frame.text = "FIRST_ALT"
    tb2 = s.shapes.add_textbox(Inches(1), Inches(2), Inches(2), Inches(1))
    tb2.text_frame.text = "SECOND_NORMAL"
    grp = s.shapes.add_group_shape()
    gtb = grp.shapes.add_textbox(Inches(1), Inches(3), Inches(2), Inches(1))
    gtb.text_frame.text = "THIRD_GROUPED_ALT"

    # Wrap tb1 (slide-level) and gtb (inside group) in mc:AlternateContent
    for shape in (tb1, gtb):
        el = shape._element
        parent = el.getparent()
        alt = etree.fromstring(
            f'<mc:AlternateContent xmlns:mc="{mc_ns}">'
            '<mc:Choice Requires="a14"/><mc:Fallback/></mc:AlternateContent>'
        )
        parent.replace(el, alt)
        alt[0].append(el)

    p = tmp_path / "alt_order.pptx"
    prs.save(p)
    parts, _ = parse(p, "pptx")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["FIRST_ALT", "SECOND_NORMAL", "THIRD_GROUPED_ALT"]


def test_docx_equation_borders_grouping_parens_and_post_superscript_digits(tmp_path):
    import docx
    from docx.oxml import parse_xml

    m_ns = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    m_decl = f'xmlns:m="{m_ns}"'

    d = docx.Document()

    # S8: run "10" + m:oMath fraction 2/3 + run "5" => "10 2/3 5"
    p1 = d.add_paragraph("10")
    p1._p.append(
        parse_xml(
            f"<m:oMath {m_decl}><m:f>"
            "<m:num><m:r><m:t>2</m:t></m:r></m:num>"
            "<m:den><m:r><m:t>3</m:t></m:r></m:den>"
            "</m:f></m:oMath>"
        )
    )
    p1.add_run("5")

    # S8: m:sSup 10^6 followed by run "5" => "10^6 5"
    p2 = d.add_paragraph()
    p2._p.append(
        parse_xml(
            f"<m:oMath {m_decl}><m:sSup>"
            "<m:e><m:r><m:t>10</m:t></m:r></m:e>"
            "<m:sup><m:r><m:t>6</m:t></m:r></m:sup>"
            "</m:sSup></m:oMath>"
        )
    )
    p2.add_run("5")

    # S8: run "10" + m:acc over 8 + run "5" => "10 8 5"
    p3 = d.add_paragraph("10")
    p3._p.append(parse_xml(f"<m:oMath {m_decl}><m:acc><m:e><m:r><m:t>8</m:t></m:r></m:e></m:acc></m:oMath>"))
    p3.add_run("5")

    # S8: run "10" + superscript run "6" + run "5" => "10^6 5"
    p4 = d.add_paragraph("10")
    r_sup = p4.add_run("6")
    r_sup.font.superscript = True
    p4.add_run("5")

    # S9: compound fractions & superscripts get grouping parentheses
    p5 = d.add_paragraph()
    p5._p.append(
        parse_xml(
            f"<m:oMath {m_decl}><m:f>"
            "<m:num><m:r><m:t>a+b</m:t></m:r></m:num>"
            "<m:den><m:r><m:t>c+d</m:t></m:r></m:den>"
            "</m:f></m:oMath>"
        )
    )
    p6 = d.add_paragraph()
    p6._p.append(
        parse_xml(
            f"<m:oMath {m_decl}><m:f>"
            "<m:num><m:r><m:t>1</m:t></m:r><m:f>"
            "<m:num><m:r><m:t>2</m:t></m:r></m:num><m:den><m:r><m:t>3</m:t></m:r></m:den>"
            "</m:f></m:num>"
            "<m:den><m:r><m:t>4</m:t></m:r></m:den>"
            "</m:f></m:oMath>"
        )
    )
    p7 = d.add_paragraph()
    p7._p.append(
        parse_xml(
            f"<m:oMath {m_decl}><m:sSup>"
            "<m:e><m:r><m:t>2</m:t></m:r></m:e>"
            "<m:sup><m:r><m:t>n+1</m:t></m:r></m:sup>"
            "</m:sSup></m:oMath>"
        )
    )

    p = tmp_path / "docx_s8_s9.docx"
    d.save(p)
    parts, _ = parse(p, "docx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines == ["10 2/3 5", "10^6 5", "10 8 5", "10^6 5", "(a+b)/(c+d)", "(1 2/3)/4", "2^(n+1)"]


def test_html_vertical_align_super_and_post_superscript_digits(tmp_path):
    p = make_html(
        tmp_path / "s7_s8.html",
        "<html><body>"
        '<p>10<span style="vertical-align:super">2</span></p>'
        "<p>10<sup>6</sup>5</p>"
        '<p>10<span style="vertical-align: super">6</span>5</p>'
        "<p>10<sup>6</sup><span>5</span></p>"
        "<p>10<sup>6</sup>.</p>"
        "</body></html>",
    )
    parts, _ = parse(p, "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["10^2", "10^6 5", "10^6 5", "10^6 5", "10^6."]


def test_xlsx_richtext_superscripts_subscripts_and_stored_large_floats(tmp_path):
    import zipfile

    import openpyxl
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Nums"
    # S3 & S8: rich text superscript + trailing digit + subscript
    ws["A1"] = CellRichText("1,000", TextBlock(InlineFont(vertAlign="superscript"), "1"))
    ws["B1"] = CellRichText("10", TextBlock(InlineFont(vertAlign="superscript"), "6"), "5")
    ws["C1"] = CellRichText("H", TextBlock(InlineFont(vertAlign="subscript"), "2"), "O")
    ws["D1"] = CellRichText("10", TextBlock(InlineFont(vertAlign="subscript"), "2"))
    # S4: placeholders patched in XML to exact stored 1234567890123456.7 and 1e400
    ws["A2"] = 111
    ws["B2"] = 222

    p_raw = tmp_path / "rt_raw.xlsx"
    wb.save(p_raw)
    p = tmp_path / "rt.xlsx"
    with zipfile.ZipFile(p_raw) as zin, zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<v>111</v>", b"<v>1234567890123456.7</v>").replace(
                    b"<v>222</v>", b"<v>1e400</v>"
                )
            zout.writestr(item.filename, data)

    parts, _ = parse(p, "xlsx")
    assert_valid_parts(parts)
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc["A1"] == "1,000^1"
    assert by_loc["B1"] == "10^6 5"
    assert by_loc["C1"] == "H2O"
    assert by_loc["D1"] == "10_2"
    assert by_loc["A2"] == "1234567890123456.7"
    assert by_loc["B2"] == "1e400"


def test_pptx_baseline_superscripts_subscripts_and_xy_chart(tmp_path):
    from pptx import Presentation
    from pptx.chart.data import XyChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])

    # S3 & S8: baseline="30000" superscript, trailing digit, and negative baseline subscript
    tb = s.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2))
    p1 = tb.text_frame.paragraphs[0]
    p1.add_run().text = "1,000"
    r_sup = p1.add_run()
    r_sup.text = "1"
    r_sup._r.get_or_add_rPr().set("baseline", "30000")

    p2 = tb.text_frame.add_paragraph()
    p2.add_run().text = "10"
    r_sup2 = p2.add_run()
    r_sup2.text = "6"
    r_sup2._r.get_or_add_rPr().set("baseline", "30000")
    p2.add_run().text = "5"

    p3 = tb.text_frame.add_paragraph()
    p3.add_run().text = "10"
    r_sub = p3.add_run()
    r_sub.text = "2"
    r_sub._r.get_or_add_rPr().set("baseline", "-25000")

    p4 = tb.text_frame.add_paragraph()
    p4.add_run().text = "H"
    r_sub2 = p4.add_run()
    r_sub2.text = "2"
    r_sub2._r.get_or_add_rPr().set("baseline", "-25000")
    p4.add_run().text = "O"

    # S5: XY scatter chart with both X and Y values
    xy = XyChartData()
    ser = xy.add_series("Growth")
    ser.add_data_point(2024, 150)
    ser.add_data_point(2025, 225)
    s.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER, Inches(1), Inches(3.5), Inches(4), Inches(3), xy)

    p = tmp_path / "s3_s5.pptx"
    prs.save(p)
    parts, _ = parse(p, "pptx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines[0] == "1,000^1"
    assert lines[1] == "10^6 5"
    assert lines[2] == "10_2"
    assert lines[3] == "H2O"
    full = parts[0].text
    assert "2024" in full and "2025" in full
    assert "150" in full and "225" in full


def test_html_touching_inline_rule_preserves_formatted_numbers_and_quotes(tmp_path):
    from deepseek_vision.quotes import verify_quote

    cases = [
        ("<span>100</span><span>200</span>", "100 200"),
        ("<b>Q</b><b>1</b>", "Q 1"),
        ("<b>1,</b><b>250</b>", "1,250"),
        ("<span>12<span>.</span></span><span>99</span>", "12.99"),
        ("<b>12</b><b>.</b><b>99</b>", "12.99"),
        ("<b>$</b><b>100</b>", "$100"),
        ("<b>12</b><i>%</i>", "12%"),
        ("<b>(</b><b>5</b><b>)</b>", "(5)"),
        ("<b>-</b><b>45</b>", "-45"),
        ("<b>Hel</b><i>lo</i>", "Hello"),
        ("<b>100</b><b></b><b>200</b>", "100 200"),
        ("<b>100</b><!-- c --><b>200</b>", "100 200"),
        ("<b>€</b><b>1</b><b>.</b><b>250</b><b>,</b><b>50</b>", "€1.250,50"),
    ]
    for idx, (snippet, expected) in enumerate(cases):
        for wrap in ("<p>%s</p>", "<div>%s</div>", "<table><tr><td>%s</td></tr></table>"):
            p = make_html(tmp_path / f"ti_{idx}.html", f"<html><body>{wrap % snippet}</body></html>")
            parts, _ = parse(p, "html")
            assert_valid_parts(parts)
            assert parts[0].text == expected, f"{wrap % snippet}: got {parts[0].text!r}"

    # Formatted number across touching inline tags verifies as "1,250" and NOT as partial "250"
    p_quote = make_html(tmp_path / "split_num.html", "<html><body><p>Total <b>1,</b><b>250</b> USD</p></body></html>")
    parts, _ = parse(p_quote, "html")
    assert parts[0].text == "Total 1,250 USD"
    texts = {1: parts[0].text}
    assert verify_quote("1,250", texts)["status"] == "verified"
    assert verify_quote("250", texts)["status"] == "not_found"


@pytest.mark.parametrize("fmt", FORMATS)
def test_parse_without_file_extension(tmp_path, fmt):
    """Store files are saved without extensions (src_<id>); every format must parse identically without one."""
    import shutil

    builders = {
        "docx": lambda p: make_docx_rich(p),
        "xlsx": lambda p: make_xlsx_rich(p),
        "pptx": lambda p: make_pptx_rich(p),
        "html": lambda p: make_html(p, "<html><body><h1>Report</h1><p>Revenue <b>1,250</b></p></body></html>"),
        "csv": lambda p: make_csv(p, "item,q1,q2\nRent,100,200\n"),
        "md": lambda p: make_md(p, "# Summary\n\nTotal: 42\n"),
        "txt": lambda p: make_txt(p, "Line 1\nLine 2\n"),
    }
    with_ext = builders[fmt](tmp_path / f"sample.{fmt}")
    no_ext = tmp_path / f"src_{fmt}_0123456789"
    shutil.copyfile(with_ext, no_ext)

    parts_ext, warn_ext = parse(with_ext, fmt)
    parts_no_ext, warn_no_ext = parse(no_ext, fmt)
    assert_valid_parts(parts_no_ext)
    assert parts_no_ext == parts_ext
    assert warn_no_ext == warn_ext

    if fmt in ("docx", "xlsx", "pptx"):
        macro_no_ext = make_macro_zip(with_ext, tmp_path / f"src_{fmt}_macro")
        with pytest.raises(DocumentError, match="Macro-enabled"):
            parse(macro_no_ext, fmt)


def test_audit_g1_01_pptx_vertical_merge_keeps_empty_slot(tmp_path):
    """Audit item 1 (v_e3): PPTX vMerge cells keep an empty slot; hMerge-only stays skipped."""
    from pptx import Presentation
    from pptx.util import Inches

    rows = [
        ["Region", "Product", "2025", "2026"],
        ["North", "Widget", "10", "20"],
        ["", "Gadget", "30", "40"],
        ["South", "Widget", "50", "60"],
    ]
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[6])
    t1 = s1.shapes.add_table(4, 4, Inches(1), Inches(1), Inches(6), Inches(2)).table
    for r in range(4):
        for c in range(4):
            t1.cell(r, c).text = rows[r][c]
    t1.cell(1, 0).merge(t1.cell(2, 0))

    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    t2 = s2.shapes.add_table(3, 4, Inches(1), Inches(1), Inches(6), Inches(2)).table
    for r in range(3):
        for c in range(4):
            t2.cell(r, c).text = "" if (r in (0, 1) and c in (0, 1) and (r, c) != (0, 0)) else f"r{r+1}c{c+1}"
    t2.cell(0, 0).merge(t2.cell(1, 1))

    p = tmp_path / "merge.pptx"
    prs.save(p)
    parts, _ = parse(p, "pptx")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines()[2] == " | Gadget | 30 | 40"
    assert parts[1].text.splitlines()[1] == " |  | r2c3 | r2c4"


def test_audit_g1_02_docx_footnotes_endnotes_word_numbering_and_zero_id(tmp_path):
    """Audit item 2 (v_e6): skip notes only by w:type and number by document-order body references."""
    import zipfile

    import docx

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ct_fn = "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
    ct_en = "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"
    rel_fn = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
    rel_en = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes"

    def build_doc(name: str, id_a: int, id_b: int, seps: tuple[int, int] | None, *, include_extra: bool = False):
        base = tmp_path / f"_base_{name}"
        d = docx.Document()
        d.add_paragraph("placeholder")
        d.save(base)

        extra_refs = ""
        extra_notes = ""
        if include_extra:
            extra_refs = (
                f'<w:r><w:footnoteReference w:customMarkFollows="1" w:id="9"/></w:r>'
                f'<w:r><w:endnoteReference w:id="0"/></w:r>'
            )
            extra_notes = (
                '<w:footnote w:type="continuationNotice" w:id="8">'
                "<w:p><w:r><w:t>Continued...</w:t></w:r></w:p></w:footnote>"
                '<w:footnote w:id="9"><w:p><w:r><w:t>Custom star note.</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="10"><w:p><w:r><w:t>Orphan note.</w:t></w:r></w:p></w:footnote>'
            )

        body_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{w_ns}" xmlns:r="{r_ns}"><w:body>'
            f"<w:p><w:r><w:t>Total price 1,250.50</w:t></w:r>"
            f'<w:r><w:footnoteReference w:id="{id_a}"/></w:r>'
            f"<w:r><w:t> and more</w:t></w:r>"
            f'<w:r><w:footnoteReference w:id="{id_b}"/></w:r>'
            f"{extra_refs}<w:r><w:t>.</w:t></w:r></w:p>"
            f"</w:body></w:document>"
        ).encode("utf-8")

        sep_xml = ""
        if seps is not None:
            sep_xml = (
                f'<w:footnote w:type="separator" w:id="{seps[0]}"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                f'<w:footnote w:type="continuationSeparator" w:id="{seps[1]}">'
                f"<w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>"
            )
        fn_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?><w:footnotes xmlns:w="{w_ns}">'
            f"{sep_xml}"
            f'<w:footnote w:id="{id_a}"><w:p><w:r><w:t>Excludes a penalty of USD 45,000.</w:t></w:r></w:p></w:footnote>'
            f'<w:footnote w:id="{id_b}"><w:p><w:r><w:t>Second note.</w:t></w:r></w:p></w:footnote>'
            f"{extra_notes}</w:footnotes>"
        ).encode("utf-8")
        en_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?><w:endnotes xmlns:w="{w_ns}">'
            f'<w:endnote w:id="0"><w:p><w:r><w:t>First endnote from zero.</w:t></w:r></w:p></w:endnote>'
            f'<w:endnote w:id="5"><w:p><w:r><w:t>Unreferenced endnote.</w:t></w:r></w:p></w:endnote>'
            f"</w:endnotes>"
        ).encode("utf-8")

        dst = tmp_path / name
        with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    data = body_xml
                elif item.filename == "[Content_Types].xml":
                    add = f'<Override PartName="/word/footnotes.xml" ContentType="{ct_fn}"/>'
                    if include_extra:
                        add += f'<Override PartName="/word/endnotes.xml" ContentType="{ct_en}"/>'
                    data = data.replace(b"</Types>", add.encode("utf-8") + b"</Types>")
                elif item.filename == "word/_rels/document.xml.rels":
                    add = f'<Relationship Id="rIdFn99" Type="{rel_fn}" Target="footnotes.xml"/>'
                    if include_extra:
                        add += f'<Relationship Id="rIdEn99" Type="{rel_en}" Target="endnotes.xml"/>'
                    data = data.replace(b"</Relationships>", add.encode("utf-8") + b"</Relationships>")
                zout.writestr(item.filename, data)
            zout.writestr("word/footnotes.xml", fn_xml)
            if include_extra:
                zout.writestr("word/endnotes.xml", en_xml)
        return dst

    for fname, id_a, id_b, seps in (
        ("fn_google.docx", 0, 1, None),
        ("fn_word.docx", 1, 2, (-1, 0)),
        ("fn_libre.docx", 2, 3, (0, 1)),
    ):
        p = build_doc(fname, id_a, id_b, seps)
        parts, _ = parse(p, "docx")
        assert_valid_parts(parts)
        by_text = {parts[0].text[s.start : s.end]: s.location for s in parts[0].spans}
        assert by_text.get("Excludes a penalty of USD 45,000.") == "footnote 1", (fname, by_text)
        assert by_text.get("Second note.") == "footnote 2", (fname, by_text)

    p_extra = build_doc("fn_extra.docx", 0, 2, None, include_extra=True)
    parts, _ = parse(p_extra, "docx")
    assert_valid_parts(parts)
    by_text = {parts[0].text[s.start : s.end]: s.location for s in parts[0].spans}
    assert "Continued..." not in parts[0].text
    assert by_text["Custom star note."] == "footnote without number"
    assert by_text["Orphan note."] == "footnote without number"
    assert by_text["First endnote from zero."] == "endnote 1"
    assert by_text["Unreferenced endnote."] == "endnote without number"


def test_audit_g1_03_xlsx_empty_string_formula_result_not_uncached(tmp_path):
    """Audit item 3 (v_e2): XLSX formula with t='str' and empty <v> is empty (no formula text, no warning)."""
    import re
    import zipfile

    import openpyxl

    raw = tmp_path / "raw.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoice"
    ws.append(["Item", "Qty", "Price", "Amount"])
    ws.append(["Bolt", 2, 5, '=IF(B2="","",B2*C2)'])
    ws.append([None, None, None, '=IF(B3="","",B3*C3)'])
    ws.append(["Total", None, None, "=SUM(D2:D3)"])
    ws.append(['=IF(D4>1000,"Discount 5% approved","")'])
    ws.append(["Uncached", None, None, "=1+1"])
    wb.save(raw)

    dst = tmp_path / "blank.xlsx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                t = data.decode("utf-8")
                for ref, typ, val in (
                    ("D2", "", "10"),
                    ("D3", ' t="str"', ""),
                    ("D4", "", "10"),
                    ("A5", ' t="str"', ""),
                ):
                    t, n = re.subn(
                        rf'<c r="{ref}"([^>]*?)(?: t="\w+")?><f>(.*?)</f><v\s*/?>(?:</v>)?</c>',
                        rf'<c r="{ref}"\1{typ}><f>\2</f><v>{val}</v></c>',
                        t,
                    )
                    assert n == 1
                data = t.encode("utf-8")
            zout.writestr(item.filename, data)

    parts, warnings = parse(dst, "xlsx")
    assert_valid_parts(parts)
    full = parts[0].text
    assert "Discount 5% approved" not in full
    assert 'IF(B3=""' not in full
    assert "=1+1" in full
    assert any("1 formula cell(s) without cached values" in w for w in warnings), warnings


def test_audit_g1_04_xlsx_unescapes_x000d_and_drops_control_chars(tmp_path):
    """Audit item 4 (v_e11): decode _xHHHH_ escapes on XLSX text cells, normalize CRLF/CR, drop control chars."""
    import zipfile

    import openpyxl

    from deepseek_vision.quotes import verify_quote

    raw = tmp_path / "raw_esc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "@@A1"
    ws["B1"] = "@@B1"
    wb.save(raw)

    dst = tmp_path / "crlf.xlsx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if b"@@A1" in data:
                data = data.replace(
                    b"@@A1",
                    b"Total due_x000D_\nUSD 1,250.50_x000D_\nNet 30 days_x0007_\tOK",
                ).replace(b"@@B1", b"part_x0041_5")
            zout.writestr(item.filename, data)

    parts, _ = parse(dst, "xlsx")
    assert_valid_parts(parts)
    txt = parts[0].text
    assert "_x000D_" not in txt
    assert "\r" not in txt
    assert "\x07" not in txt
    assert "partA5" in txt
    assert "\tOK" in txt
    texts = {1: txt}
    assert verify_quote("USD 1,250.50", texts)["status"] == "verified"
    assert verify_quote("Total due", texts)["status"] == "verified"


def test_audit_g1_05_xlsx_strict_open_xml_raises_document_error(tmp_path):
    """Audit item 5 (v_e10): Strict Open XML workbook with zero readable sheets raises DocumentError."""
    import zipfile

    import openpyxl

    raw = tmp_path / "raw_strict.xlsx"
    wb = openpyxl.Workbook()
    wb.active.append(["Total due", 1250.5])
    wb.save(raw)

    subs = [
        (
            b"http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            b"http://purl.oclc.org/ooxml/spreadsheetml/main",
        ),
        (
            b"http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            b"http://purl.oclc.org/ooxml/officeDocument/relationships",
        ),
        (b"http://schemas.openxmlformats.org/drawingml/2006/main", b"http://purl.oclc.org/ooxml/drawingml/main"),
    ]
    dst = tmp_path / "strict.xlsx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            for a, b in subs:
                data = data.replace(a, b)
            if item.filename == "xl/workbook.xml":
                data = data.replace(b"<workbook ", b'<workbook conformance="strict" ')
            zout.writestr(item.filename, data)

    with pytest.raises(
        DocumentError,
        match=r"No worksheet of this workbook could be read\. If it was saved as Strict Open XML",
    ):
        parse(dst, "xlsx")


def test_audit_g1_06_xlsx_east_asian_builtin_date_formats(tmp_path):
    """Audit item 6 (v_e12): built-in East Asian date numFmtId 27-36 and 50-58 decode to ISO dates."""
    import re
    import zipfile

    import openpyxl

    raw = tmp_path / "raw_cjk.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Invoice date"])
    for c in range(2, 7):
        ws.cell(1, c, 46387)
    wb.save(raw)

    dst = tmp_path / "cjk.xlsx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/styles.xml":
                t = data.decode("utf-8")
                xf = "".join(
                    f'<xf numFmtId="{i}" fontId="0" fillId="0" borderId="0" applyNumberFormat="1" xfId="0"/>'
                    for i in (14, 31, 57, 58, 32)
                )
                t, n = re.subn(
                    r"<cellXfs[^>]*>.*?</cellXfs>",
                    f'<cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>{xf}</cellXfs>',
                    t,
                    flags=re.S,
                )
                assert n == 1
                data = t.encode("utf-8")
            elif item.filename == "xl/worksheets/sheet1.xml":
                t = data.decode("utf-8")
                for i, ref in enumerate(("B1", "C1", "D1", "E1", "F1"), 1):
                    t, n = re.subn(rf'<c r="{ref}"[^>]*>', f'<c r="{ref}" s="{i}">', t)
                    assert n == 1
                data = t.encode("utf-8")
            zout.writestr(item.filename, data)

    parts, _ = parse(dst, "xlsx")
    assert_valid_parts(parts)
    assert parts[0].text == "Invoice date | 2026-12-31 | 2026-12-31 | 2026-12-31 | 2026-12-31 | 2026-12-31"


def test_audit_g1_07_xlsx_wide_column_gaps_up_to_100_and_sheet_cap(tmp_path):
    """Audit item 7 (v_e12/13): pad gaps up to 100 (leading too), cap per-sheet padding, warn when shortened."""
    import openpyxl

    p = tmp_path / "gap.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Item"] + [f"M{i}" for i in range(1, 25)])
    ws["A2"] = "Bonus"
    ws["Y2"] = 12000  # gap of 23 empty cells
    ws["AE3"] = 999  # leading gap of 30 empty cells
    ws2 = wb.create_sheet("Far")
    ws2["A1"] = "Start"
    ws2.cell(1, 150, "FarVal")  # gap of 148 (> 100)
    wb.save(p)

    parts, warnings = parse(p, "xlsx")
    assert_valid_parts(parts)
    budget_lines = parts[0].text.splitlines()
    assert budget_lines[1].split(" | ") == ["Bonus"] + [""] * 23 + ["12000"]
    assert budget_lines[2].split(" | ") == [""] * 30 + ["999"]
    assert not any('Sheet "Budget"' in w and "far apart" in w for w in warnings)
    assert any(
        w == 'Sheet "Far" has cells that are far apart; some empty places between them are left out, '
        "so values there may stand under another header. Use the cell locations."
        for w in warnings
    ), warnings


def test_audit_g1_08_pptx_charts_multilevel_date_categories_and_number_format(tmp_path):
    """Audit item 8 (v_e17 & v_e1E): multi-level cats, date cats (1900/1904), integer cats, and number_format detail."""
    import datetime as dt
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[6])
    cd1 = CategoryChartData(number_format="0%")
    for y in ("2025", "2026"):
        c = cd1.add_category(y)
        c.add_sub_category("Q1")
        c.add_sub_category("Q2")
    cd1.add_series("Margin", (0.105, 0.112, 0.2, 0.25))
    s1.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(4), cd1)

    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    cd2 = CategoryChartData()
    cd2.categories = [dt.date(2026, 1, 31), dt.date(2026, 2, 28)]
    cd2.add_series("Sales", (5, 6))
    s2.shapes.add_chart(XL_CHART_TYPE.LINE, Inches(1), Inches(1), Inches(6), Inches(4), cd2)

    s3 = prs.slides.add_slide(prs.slide_layouts[6])
    cd3 = CategoryChartData()
    cd3.categories = [2025, 2026]
    cd3.add_series("Units", (10, 20))
    s3.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(4), cd3)

    raw = tmp_path / "raw_charts.pptx"
    prs.save(raw)

    # Also patch chart3 with a data label c:numFmt sourceLinked="0" override and chart2 with a 1904 variant check
    dst = tmp_path / "charts.pptx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "ppt/charts/chart3.xml":
                data = data.replace(
                    b"</c:ser>",
                    b'<c:dLbls><c:numFmt formatCode="#,##0" sourceLinked="0"/></c:dLbls></c:ser>',
                )
            zout.writestr(item.filename, data)

    parts, _ = parse(dst, "pptx")
    assert_valid_parts(parts)
    # Slide 1: multi-level categories joined outer-first + 0% number_format detail
    assert " | 2025 Q1 | 2025 Q2 | 2026 Q1 | 2026 Q2" in parts[0].text
    by_loc_1 = {s.location: (parts[0].text[s.start : s.end], s.detail) for s in parts[0].spans}
    assert by_loc_1["chart 1, series 1 (Margin), 2026 Q1"] == ("0.2", {"number_format": "0%"})

    # Slide 2: date categories as ISO dates, General format omitted from detail
    assert "2026-01-31" in parts[1].text and "2026-02-28" in parts[1].text
    assert "46053" not in parts[1].text
    by_loc_2 = {s.location: (parts[1].text[s.start : s.end], s.detail) for s in parts[1].spans}
    assert by_loc_2["chart 1, series 1 (Sales), 2026-01-31"] == ("5", {})

    # Slide 3: integer numeric categories without .0 + dLbls numFmt sourceLinked="0"
    assert "2025 | 2026" in parts[2].text and "2025.0" not in parts[2].text
    by_loc_3 = {s.location: (parts[2].text[s.start : s.end], s.detail) for s in parts[2].spans}
    assert by_loc_3["chart 1, series 1 (Units), 2025"] == ("10", {"number_format": "#,##0"})


def test_audit_g1_09_html_table_empty_tr_rowgroup_and_rowspan_zero(tmp_path):
    """Audit item 9 (v_e19): empty <tr> consumes rowspans, rowspans end at rowgroup end, rowspan='0' spans group."""
    html_emptytr = (
        "<!doctype html><html><body><table>"
        "<tr><th>Region</th><th>Item</th><th>Q1</th><th>Q2</th></tr>"
        "<tr><td rowspan=2>North</td><td rowspan=2>Widget</td><td rowspan=2>10</td><td rowspan=2>20</td></tr>"
        "<tr></tr>"
        "<tr><td>South</td><td>Gadget</td><td>30</td><td>40</td></tr>"
        "</table></body></html>"
    )
    parts, _ = parse(make_html(tmp_path / "emptytr.html", html_emptytr), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines()[-1] == "South | Gadget | 30 | 40"
    assert any(
        s.location == "table 1, row 4, cell 1" and parts[0].text[s.start : s.end] == "South" for s in parts[0].spans
    )

    html_thead = (
        "<!doctype html><html><body><table>"
        "<thead><tr><th rowspan=2>Region</th><th>Q1</th><th>Q2</th></tr></thead>"
        "<tbody><tr><td>South</td><td>30</td><td>40</td></tr>"
        "<tr><td>North</td><td>31</td><td>41</td></tr></tbody>"
        "</table></body></html>"
    )
    parts, _ = parse(make_html(tmp_path / "thead.html", html_thead), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["Region | Q1 | Q2", "South | 30 | 40", "North | 31 | 41"]

    html_zero = (
        "<!doctype html><html><body><table><tbody>"
        "<tr><td rowspan=0>North</td><td>Widget</td><td>10</td></tr>"
        "<tr><td>Gadget</td><td>30</td></tr>"
        "<tr><td>Bolt</td><td>50</td></tr>"
        "</tbody><tbody><tr><td>South</td><td>Nut</td><td>70</td></tr></tbody></table></body></html>"
    )
    parts, _ = parse(make_html(tmp_path / "zero.html", html_zero), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == [
        "North | Widget | 10",
        " | Gadget | 30",
        " | Bolt | 50",
        "South | Nut | 70",
    ]


def test_audit_g1_10_csv_excel_sep_hint_line(tmp_path):
    """Audit item 10 (v_e23): Excel 'sep=;' first line sets delimiter, is omitted, and next line is row 1 header."""
    p = make_csv(tmp_path / "sep.csv", "sep=;\nItem;Price\nWidget;12,50\n")
    parts, _ = parse(p, "csv")
    assert_valid_parts(parts)
    assert parts[0].text == "Item | Price\nWidget | 12,50"
    by_text = {parts[0].text[s.start : s.end]: s.location for s in parts[0].spans}
    assert by_text["Item"] == "row 1, column 1"
    assert by_text["Widget"] == "row 2, column 1 (Item)"
    assert by_text["12,50"] == "row 2, column 2 (Price)"


def test_audit_g1_11_long_table_splits_at_150_blocks(tmp_path):
    """Audit item 11 (v_n4): end a part after 150 blocks or 20,000 chars, whichever comes first."""
    assert parsers.MAX_PART_TARGET_BLOCKS == 150
    rows_csv = ["Item,Description,Qty,Unit price,Amount"] + [
        f"SKU-{1000+i},Steel bracket {i},{10+i%5},1.25,{(10+i%5)*1.25:.2f}" for i in range(400)
    ]
    p_csv = make_csv(tmp_path / "inv400.csv", "\n".join(rows_csv) + "\n")
    parts_csv, _ = parse(p_csv, "csv")
    assert_valid_parts(parts_csv)
    assert len(parts_csv) == 3
    assert len(parts_csv[0].text.splitlines()) == 150
    assert len(parts_csv[1].text.splitlines()) == 150
    assert len(parts_csv[2].text.splitlines()) == 101

    p_xlsx = make_xlsx_rows(tmp_path / "inv400.xlsx", "Invoice", 401)
    parts_xlsx, _ = parse(p_xlsx, "xlsx")
    assert_valid_parts(parts_xlsx)
    assert len(parts_xlsx) == 3
    assert len(parts_xlsx[0].text.splitlines()) == 150


def test_audit_g2_12_html_real_nested_tables_in_cells(tmp_path):
    """Audit item 12 (v_e4): HTML outer rows holding a real nested table walk cells as blocks; 1-col stays inline."""
    import time

    item = (
        "<table>"
        "<tr><th>Item</th><th>Qty</th><th>Free</th><th>Price</th><th>Amount</th></tr>"
        "<tr><td>Widget</td><td>2</td><td></td><td>5.00</td><td>10.00</td></tr>"
        "<tr><td>Gadget</td><td></td><td>3</td><td>7.00</td><td>0.00</td></tr>"
        '<tr><td colspan="4">Total</td><td>10.00</td></tr>'
        "</table>"
    )
    plain = make_html(tmp_path / "plain.html", f"<html><body>{item}</body></html>")
    layout = make_html(
        tmp_path / "layout.html",
        f'<html><body><table width="600" role="presentation"><tr><td>{item}</td></tr></table></body></html>',
    )
    layout_nbsp = make_html(
        tmp_path / "layout_nbsp.html",
        f'<html><body><table><tr><td>{item.replace("<td></td>", "<td>&nbsp;</td>")}</td></tr></table></body></html>',
    )
    parts_plain, _ = parse(plain, "html")
    for p_lay in (layout, layout_nbsp):
        parts_lay, _ = parse(p_lay, "html")
        assert_valid_parts(parts_lay)
        assert parts_lay[0].text == parts_plain[0].text
        assert "Widget | 2 |  | 5.00 | 10.00" in parts_lay[0].text
        assert "Total |  |  |  | 10.00" in parts_lay[0].text
        locs = {parts_lay[0].text[s.start : s.end]: s.location for s in parts_lay[0].spans}
        assert "row 2, cell 4" in locs["5.00"]

    span = (
        "<table><tr><th>Region</th><th>Product</th><th>2025</th><th>2026</th></tr>"
        '<tr><td rowspan="2">North</td><td>Widget</td><td>10</td><td>20</td></tr>'
        "<tr><td>Gadget</td><td>30</td><td>40</td></tr></table>"
    )
    p_span = make_html(tmp_path / "layout2.html", f"<html><body><table><tr><td>{span}</td></tr></table></body></html>")
    parts_span, _ = parse(p_span, "html")
    assert_valid_parts(parts_span)
    assert " | Gadget | 30 | 40" in parts_span[0].text.splitlines()

    # Common invoice template: header rows hold nested 2-col table, item rows stay rows of outer table
    invoice_html = (
        "<html><body><table>"
        '<tr><td colspan="2"><table><tr><td>ACME Logo</td><td>Invoice #: 123</td></tr></table></td></tr>'
        '<tr><td colspan="2"><table><tr><td>Bill To</td><td>Client Corp</td></tr></table></td></tr>'
        "<tr><td>Website design</td><td>$300.00</td></tr>"
        "<tr><td>Hosting</td><td>$50.00</td></tr>"
        "</table></body></html>"
    )
    parts_inv, _ = parse(make_html(tmp_path / "invoice.html", invoice_html), "html")
    assert_valid_parts(parts_inv)
    inv_lines = parts_inv[0].text.splitlines()
    assert "ACME Logo | Invoice #: 123" in inv_lines
    assert "Website design | $300.00" in inv_lines
    assert "Hosting | $50.00" in inv_lines

    # 60 nested wrapper tables around one item table: fast, exact rows, every text once
    wrapped = item
    for _ in range(60):
        wrapped = f"<table><tr><td>{wrapped}</td></tr></table>"
    t0 = time.monotonic()
    parts_60, _ = parse(make_html(tmp_path / "deep60.html", f"<html><body>{wrapped}</body></html>"), "html")
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"60 nested tables took {elapsed:.2f}s"
    assert_valid_parts(parts_60)
    assert parts_60[0].text == parts_plain[0].text
    assert parts_60[0].text.count("Widget") == 1

    # Item row whose first cell holds a 1-column table stays one row with its amounts
    one_col_html = (
        "<html><body><table>"
        "<tr><td><table><tr><td>Widget</td></tr><tr><td>Size M</td></tr></table></td><td>$10.00</td></tr>"
        "</table></body></html>"
    )
    parts_1c, _ = parse(make_html(tmp_path / "onecol.html", one_col_html), "html")
    assert_valid_parts(parts_1c)
    assert parts_1c[0].text == "Widget\nSize M | $10.00"
    assert [s.location for s in parts_1c[0].spans] == ["table 1, row 1, cell 1", "table 1, row 1, cell 2"]

    # Outer table rowspan is still consumed by a layout row that holds a real table
    rs_outer_html = (
        "<html><body><table>"
        '<tr><td rowspan="2">Side</td><td>Info</td></tr>'
        "<tr><td><table><tr><td>K</td><td>V</td></tr></table></td></tr>"
        "<tr><td>After</td><td>99</td></tr>"
        "</table></body></html>"
    )
    parts_rs, _ = parse(make_html(tmp_path / "rs_outer.html", rs_outer_html), "html")
    assert_valid_parts(parts_rs)
    assert parts_rs[0].text.splitlines()[-1] == "After | 99"


def test_audit_g2_13_docx_real_nested_tables_in_cells(tmp_path):
    """Audit item 13 (v_e9): DOCX outer rows holding a real nested table walk cells via _docx_iter_container."""
    import docx

    from deepseek_vision.quotes import verify_quote

    d = docx.Document()
    outer = d.add_table(2, 2)
    outer.cell(0, 0).text = "Seller"
    cell = outer.cell(0, 1)
    cell.text = ""
    rows = [["Item", "Qty", "Price", "Amount"], ["Widget", "", "1", "250"], ["Gadget", "2", "5", "10"]]
    inner = cell.add_table(3, 4)
    for r in range(3):
        for c in range(4):
            inner.cell(r, c).text = rows[r][c]
    # Second row of outer table has only a 1-column nested table -> stays one row
    outer.cell(1, 0).text = ""
    one_col = outer.cell(1, 0).add_table(2, 1)
    one_col.cell(0, 0).text = "Bolt"
    one_col.cell(1, 0).text = "10mm"
    outer.cell(1, 1).text = "$5.00"

    p = tmp_path / "nested.docx"
    d.save(p)
    parts, _ = parse(p, "docx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert "Widget |  | 1 | 250" in lines
    assert "Gadget | 2 | 5 | 10" in lines
    assert "Bolt 10mm | $5.00" in lines
    by_loc = {s.location: parts[0].text[s.start : s.end] for s in parts[0].spans}
    assert by_loc.get("table 1, row 1, cell 2, table 1, row 2, cell 4") == "250"
    assert verify_quote("1 250", {1: parts[0].text})["status"] == "not_found"


def test_audit_g3_14_docx_objects_watermarks_and_xlsx_smartart(tmp_path):
    """Audit item 14 (v_e7 & v_e7x): DOCX chart/SmartArt/OLE/watermark warnings and XLSX SmartArt warning."""
    import zipfile

    import docx
    import openpyxl

    ns = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:cx="http://schemas.microsoft.com/office/drawing/2014/chartex" '
        'xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:v="urn:schemas-microsoft-com:vml" '
        'xmlns:o="urn:schemas-microsoft-com:office:office"'
    )

    def build_docx_with_body(name: str, body_inner: str):
        base = tmp_path / f"_b_{name}"
        d = docx.Document()
        d.add_paragraph("x")
        d.save(base)
        dst = tmp_path / name
        doc_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns}><w:body>{body_inner}</w:body></w:document>'
        with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = doc_xml.encode("utf-8") if item.filename == "word/document.xml" else zin.read(item.filename)
                zout.writestr(item.filename, data)
        return dst

    def inline_obj(uri: str, inner: str) -> str:
        return (
            "<w:r><w:drawing><wp:inline><a:graphic>"
            f'<a:graphicData uri="{uri}">{inner}</a:graphicData>'
            "</a:graphic></wp:inline></w:drawing></w:r>"
        )

    # Chart (including AlternateContent with cx:chart Choice and c:chart Fallback -> counted once)
    chart_body = (
        "<w:p><w:r><w:t>Revenue</w:t></w:r></w:p>"
        "<w:p>" + inline_obj("http://schemas.openxmlformats.org/drawingml/2006/chart", '<c:chart r:id="r1"/>') + "</w:p>"
        "<w:p><w:r><mc:AlternateContent>"
        '<mc:Choice Requires="cx1"><w:drawing><wp:inline><a:graphic>'
        '<a:graphicData uri="http://schemas.microsoft.com/office/drawing/2014/chartex"><cx:chart r:id="r2"/>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing></mc:Choice>"
        '<mc:Fallback><w:drawing><wp:inline><a:graphic>'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart r:id="r3"/>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing></mc:Fallback>"
        "</mc:AlternateContent></w:r></w:p>"
    )
    _, w_chart = parse(build_docx_with_body("d_chart.docx", chart_body), "docx")
    assert any("2 chart(s)" in w for w in w_chart), w_chart

    # SmartArt
    smart_obj = inline_obj("http://schemas.openxmlformats.org/drawingml/2006/diagram", '<dgm:relIds r:dm="r1"/>')
    smart_body = f"<w:p><w:r><w:t>Process</w:t></w:r></w:p><w:p>{smart_obj}</w:p>"
    _, w_smart = parse(build_docx_with_body("d_smart.docx", smart_body), "docx")
    assert any("1 SmartArt" in w for w in w_smart), w_smart

    # Embedded OLE objects: counted as embedded objects, preview v:imagedata NOT counted as image
    ole = (
        '<w:r><w:object><v:shape id="s1"><v:imagedata r:id="r1"/></v:shape>'
        '<o:OLEObject Type="Embed" ProgID="Excel.Sheet.12" ShapeID="s1" r:id="r2"/></w:object></w:r>'
    )
    _, w_ole = parse(build_docx_with_body("d_ole.docx", f"<w:p>{ole}</w:p><w:p>{ole}</w:p>"), "docx")
    assert any("2 embedded object(s)" in w for w in w_ole), w_ole
    assert not any("image(s)" in w for w in w_ole), w_ole

    # Watermark / WordArt text goes into warning itself
    wm_body = (
        '<w:p><w:r><w:pict><v:shape id="wm1"><v:textpath string="DRAFT"/></v:shape></w:pict></w:r></w:p>'
        "<w:p><w:r><w:t>Contract</w:t></w:r></w:p>"
    )
    _, w_wm = parse(build_docx_with_body("d_water.docx", wm_body), "docx")
    assert 'Watermark or WordArt, not in the text: "DRAFT".' in w_wm, w_wm

    # XLSX SmartArt in xl/drawings/drawing1.xml (v_e7x)
    raw_x = tmp_path / "_smart.xlsx"
    wb = openpyxl.Workbook()
    wb.active["A1"] = "Process"
    wb.save(raw_x)
    xdr = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
    drawing_xml = (
        f'<xdr:wsDr xmlns:xdr="{xdr}" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<xdr:twoCellAnchor><xdr:graphicFrame><a:graphic>'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/diagram">'
        '<dgm:relIds xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:dm="rId1"/>'
        "</a:graphicData></a:graphic></xdr:graphicFrame></xdr:twoCellAnchor></xdr:wsDr>"
    ).encode("utf-8")
    smart_x = tmp_path / "smart.xlsx"
    with zipfile.ZipFile(raw_x, "r") as zin, zipfile.ZipFile(smart_x, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            zout.writestr(item.filename, zin.read(item.filename))
        zout.writestr("xl/drawings/drawing1.xml", drawing_xml)
    _, w_xsmart = parse(smart_x, "xlsx")
    assert any("1 SmartArt" in w for w in w_xsmart), w_xsmart


def test_audit_g3_15_docx_legacy_form_fields_checkbox_and_dropdown(tmp_path):
    """Audit item 15 (v_e7 part 6): DOCX legacy FORMCHECKBOX and FORMDROPDOWN read in place."""
    import zipfile

    import docx

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    def field(ff: str, code: str) -> str:
        return (
            f'<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="F"/>{ff}</w:ffData></w:fldChar></w:r>'
            f'<w:r><w:instrText xml:space="preserve"> {code} </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>'
        )

    body = (
        "<w:p><w:r><w:t>Accepted </w:t></w:r>"
        + field('<w:checkBox><w:sizeAuto/><w:default w:val="0"/><w:checked/></w:checkBox>', "FORMCHECKBOX")
        + "<w:r><w:t> Payment within </w:t></w:r>"
        + field(
            '<w:ddList><w:result w:val="1"/><w:listEntry w:val="30 days"/><w:listEntry w:val="60 days"/></w:ddList>',
            "FORMDROPDOWN",
        )
        + "<w:r><w:t> of invoice</w:t></w:r></w:p>"
        + "<w:p><w:r><w:t>Opt-in </w:t></w:r>"
        + field('<w:checkBox><w:default w:val="0"/></w:checkBox>', "FORMCHECKBOX")
        + "<w:r><w:t> Default </w:t></w:r>"
        + field(
            '<w:ddList><w:listEntry w:val="First"/><w:listEntry w:val="Second"/></w:ddList>',
            "FORMDROPDOWN",
        )
        + "</w:p>"
    )
    base = tmp_path / "_b_form.docx"
    d = docx.Document()
    d.add_paragraph("x")
    d.save(base)
    dst = tmp_path / "d_form.docx"
    doc_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{w_ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = doc_xml.encode("utf-8") if item.filename == "word/document.xml" else zin.read(item.filename)
            zout.writestr(item.filename, data)

    parts, _ = parse(dst, "docx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert lines[0] == "Accepted \u2612 Payment within 60 days of invoice"
    assert lines[1] == "Opt-in \u2610 Default First"


def test_audit_g3_16_docx_style_inherited_formatting_vanish_strike_vertalign(tmp_path):
    """Audit item 16 (v_e8): vanish/strike/dstrike/vertAlign inherited from rStyle and pStyle via basedOn."""
    import zipfile

    import docx

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    extra_styles = (
        '<w:style w:type="character" w:styleId="FnRefBase"><w:name w:val="fn base"/>'
        '<w:rPr><w:vertAlign w:val="superscript"/></w:rPr></w:style>'
        '<w:style w:type="character" w:styleId="FootnoteReference"><w:name w:val="footnote reference"/>'
        '<w:basedOn w:val="FnRefBase"/></w:style>'
        '<w:style w:type="character" w:styleId="Old"><w:name w:val="Old"/><w:rPr><w:strike/></w:rPr></w:style>'
        '<w:style w:type="character" w:styleId="Hid"><w:name w:val="Hid"/><w:rPr><w:vanish/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="HidP"><w:name w:val="HidP"/><w:rPr><w:vanish/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="HidPChild"><w:name w:val="HidPChild"/>'
        '<w:basedOn w:val="HidP"/></w:style>'
    )
    body = (
        '<w:p><w:r><w:t>Revenue 2026: 1,250</w:t></w:r>'
        '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:t>1</w:t></w:r>'
        "<w:r><w:t> thousand</w:t></w:r></w:p>"
        '<w:p><w:r><w:rPr><w:rStyle w:val="Old"/></w:rPr><w:t>Price USD 100</w:t></w:r>'
        "<w:r><w:t> USD 80 </w:t></w:r>"
        '<w:r><w:rPr><w:rStyle w:val="Hid"/></w:rPr><w:t>secret 999</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="HidPChild"/></w:pPr><w:r><w:t>Floor price 300</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="HidP"/></w:pPr>'
        '<w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t>Visible override</w:t></w:r></w:p>'
    )
    base = tmp_path / "_b_st.docx"
    d = docx.Document()
    d.add_paragraph("x")
    d.save(base)
    dst = tmp_path / "st.docx"
    doc_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{w_ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                data = doc_xml.encode("utf-8")
            elif item.filename == "word/styles.xml":
                data = data.replace(b"</w:styles>", extra_styles.encode("utf-8") + b"</w:styles>")
            zout.writestr(item.filename, data)

    parts, warnings = parse(dst, "docx")
    assert_valid_parts(parts)
    txt = parts[0].text
    assert "Revenue 2026: 1,250^1 thousand" in txt
    assert "secret 999" not in txt
    assert "Floor price 300" not in txt
    assert "Visible override" in txt
    assert any("2 hidden text run(s)" in w for w in warnings), warnings
    assert any("1 struck-through text run(s)" in w for w in warnings), warnings


def test_audit_g3_17_docx_webhidden_toc_page_numbers_kept_no_warning(tmp_path):
    """Audit item 17 (v_e21): DOCX w:webHidden (Word TOC page numbers) is not hidden text."""
    import docx
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    from deepseek_vision.quotes import verify_quote

    d = docx.Document()
    p = d.add_paragraph()

    def make_run(text=None, *, web=False, fld=None, instr=None, tab=False):
        r = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        if web:
            rpr.append(OxmlElement("w:webHidden"))
        r.append(rpr)
        if fld:
            e = OxmlElement("w:fldChar")
            e.set(qn("w:fldCharType"), fld)
            r.append(e)
        if instr:
            e = OxmlElement("w:instrText")
            e.text = instr
            r.append(e)
        if tab:
            r.append(OxmlElement("w:tab"))
        if text:
            e = OxmlElement("w:t")
            e.text = text
            r.append(e)
        return r

    h = OxmlElement("w:hyperlink")
    h.set(qn("w:anchor"), "_Toc1")
    for el in [
        make_run("1. Payment terms"),
        make_run(tab=True, web=True),
        make_run(fld="begin", web=True),
        make_run(instr=" PAGEREF _Toc1 \\h ", web=True),
        make_run(fld="separate", web=True),
        make_run("12", web=True),
        make_run(fld="end", web=True),
    ]:
        h.append(el)
    p._p.append(h)
    dst = tmp_path / "toc.docx"
    d.save(dst)

    parts, warnings = parse(dst, "docx")
    assert_valid_parts(parts)
    assert warnings == []
    assert verify_quote("1. Payment terms 12", {1: parts[0].text})["status"] == "verified"


def test_audit_g3_18_pptx_equations_a14m_and_alternate_content(tmp_path):
    """Audit item 18 (v_e16): PPTX a14:m equations in place with digit separation, never Choice+Fallback."""
    import zipfile

    from lxml import etree
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])
    s.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.text = "Plain first box"
    raw = tmp_path / "_eq.pptx"
    prs.save(raw)

    ns = (
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" '
        'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
    )
    eq = (
        "<a14:m><m:oMath><m:r><m:t>Q</m:t></m:r><m:r><m:t>=</m:t></m:r>"
        "<m:f><m:num><m:r><m:t>45000</m:t></m:r></m:num><m:den><m:r><m:t>12</m:t></m:r></m:den></m:f>"
        "</m:oMath></a14:m>"
    )
    eq_num = (
        "<a14:m><m:oMath><m:f><m:num><m:r><m:t>2</m:t></m:r></m:num>"
        "<m:den><m:r><m:t>3</m:t></m:r></m:den></m:f></m:oMath></a14:m>"
    )

    def sp(idx: int, para: str) -> str:
        return (
            f'<p:sp><p:nvSpPr><p:cNvPr id="{idx}" name="Box {idx}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
            f"<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>{para}</p:txBody></p:sp>"
        )

    eq_para = f"<a:p><a:r><a:t>Break-even volume </a:t></a:r>{eq}<a:r><a:t> units</a:t></a:r></a:p>"
    extra = (
        "<mc:AlternateContent>"
        f'<mc:Choice Requires="a14">{sp(9, eq_para)}</mc:Choice>'
        f'<mc:Fallback>{sp(9, "<a:p><a:r><a:t>FALLBACK_DUPLICATE</a:t></a:r></a:p>")}</mc:Fallback>'
        "</mc:AlternateContent>"
        + sp(10, f"<a:p><a:r><a:t>10</a:t></a:r>{eq_num}<a:r><a:t>5</a:t></a:r></a:p>")
    )
    dst = tmp_path / "eq.pptx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "ppt/slides/slide1.xml":
                t = data.decode("utf-8")
                pos = t.index("</p:spTree>")
                frag = etree.fromstring(f"<x {ns}>{extra}</x>")
                injected = "".join(etree.tostring(c).decode("utf-8") for c in frag)
                data = (t[:pos] + injected + t[pos:]).encode("utf-8")
            zout.writestr(item.filename, data)

    parts, _ = parse(dst, "pptx")
    assert_valid_parts(parts)
    lines = parts[0].text.splitlines()
    assert "Break-even volume Q= 45000/12 units" in lines
    assert "10 2/3 5" in lines
    assert "FALLBACK_DUPLICATE" not in parts[0].text


def test_audit_g3_19_struck_and_hidden_warnings_pptx_html_xlsx(tmp_path):
    """Audit item 19 (v_e18): struck & hidden content warnings across PPTX, HTML, and XLSX."""
    import openpyxl
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont
    from openpyxl.styles import Font
    from pptx import Presentation
    from pptx.util import Inches

    # PPTX: hidden shape + struck runs in text box and table cell
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])
    b_hid = s.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
    b_hid.text_frame.text = "Old draft: price USD 999"
    b_hid._element.nvSpPr.cNvPr.set("hidden", "1")
    b_st = s.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1))
    r1 = b_st.text_frame.paragraphs[0].add_run()
    r1.text = "USD 100"
    r1._r.get_or_add_rPr().set("strike", "sngStrike")
    b_st.text_frame.paragraphs[0].add_run().text = " USD 80"
    tbl = s.shapes.add_table(1, 2, Inches(1), Inches(3), Inches(5), Inches(1)).table
    tbl.cell(0, 0).text = "Fee"
    rt = tbl.cell(0, 1).text_frame.paragraphs[0].add_run()
    rt.text = "50"
    rt._r.get_or_add_rPr().set("strike", "dblStrike")
    p_pptx = tmp_path / "strike.pptx"
    prs.save(p_pptx)
    parts_p, warn_p = parse(p_pptx, "pptx")
    assert_valid_parts(parts_p)
    assert "Old draft: price USD 999" in parts_p[0].text
    assert "USD 100 USD 80" in parts_p[0].text
    assert any("1 hidden shape(s)" in w for w in warn_p), warn_p
    assert any("2 struck-through" in w for w in warn_p), warn_p

    # HTML: inline text-decoration/text-decoration-line line-through + visibility:hidden/collapse
    h_css = make_html(
        tmp_path / "st_css.html",
        '<html><body><p>Price <span style="text-decoration: line-through red">USD 100</span> '
        '<span style="text-decoration-line: line-through">EUR 90</span> USD 80</p>'
        '<p style="text-decoration:line-through">Old row</p>'
        '<p>Keep <span style="visibility:hidden">SECRET_VIS</span> '
        '<span style="visibility: collapse">SECRET_COL</span> end</p></body></html>',
    )
    parts_h, warn_h = parse(h_css, "html")
    assert_valid_parts(parts_h)
    assert "USD 100" in parts_h[0].text and "Old row" in parts_h[0].text
    assert "SECRET_VIS" not in parts_h[0].text and "SECRET_COL" not in parts_h[0].text
    assert any("3 struck-through" in w for w in warn_h), warn_h
    assert any("2 element(s)" in w for w in warn_h), warn_h

    # XLSX: struck cell font + struck rich-text run -> one warning counting 2 cells
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Rent"
    ws["B1"] = 500
    ws["B1"].font = Font(strike=True)
    ws["A2"] = CellRichText(TextBlock(InlineFont(strike=True), "USD 100"), " USD 80")
    p_xlsx = tmp_path / "strike.xlsx"
    wb.save(p_xlsx)
    parts_x, warn_x = parse(p_xlsx, "xlsx")
    assert_valid_parts(parts_x)
    assert "500" in parts_x[0].text and "USD 100 USD 80" in parts_x[0].text
    assert any("2 struck-through cell(s)" in w for w in warn_x), warn_x


def test_audit_g3_20_html_visible_input_values_and_selected_options(tmp_path):
    """Audit item 20 (v_n8): read visible <input> values at place; for <select> read only selected options if any."""
    html = """<!doctype html><html><body><h1>Invoice 77</h1><form>
<p>Qty: <input type="text" value="12"> Unit price: <input type="number" value="250.00" readonly></p>
<p>Total due: <input value="3,000.00" disabled></p>
<p>Date: <input type="date" value="2026-12-31"> Email: <input type="email" value="a@b.test"></p>
<p>Currency: <select><option>USD</option><option selected>EUR</option></select></p>
<p>Unselected: <select><option>Alpha</option><option>Beta</option></select></p>
<p>Notes: <textarea>pay within 30 days</textarea></p>
<input type="hidden" value="SECRET_TOK">
<input type="password" value="SECRET_PW">
<input type="submit" value="SEND_BTN">
<input type="checkbox" value="CHK_VAL" checked>
<input type="search" value="SEARCH_VAL">
</form></body></html>"""
    parts, _ = parse(make_html(tmp_path / "form.html", html), "html")
    assert_valid_parts(parts)
    txt = parts[0].text
    expected_vals = ("12", "250.00", "3,000.00", "2026-12-31", "a@b.test", "EUR", "Alpha", "Beta", "pay within 30 days")
    for expected in expected_vals:
        assert expected in txt, (expected, txt)
    for forbidden in ("USD", "SECRET_TOK", "SECRET_PW", "SEND_BTN", "CHK_VAL", "SEARCH_VAL"):
        assert forbidden not in txt, (forbidden, txt)


def test_audit_g4_24_pptx_charts_3d_axes_dispunits_bubble_and_dlbl(tmp_path):
    """Audit item 24: 3D/stock/surface/ofPie charts, per-plot errors, axis titles, dispUnits, bubbles, custom dLbl."""
    import re
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import BubbleChartData, CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE as X
    from pptx.util import Inches

    def build_patched(name: str, kind, patch_fn, *, title: str = "Sales"):
        prs = Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[6])
        cd = CategoryChartData()
        cd.categories = ["2025", "2026"]
        cd.add_series("Revenue", (1250.5, 1300.25))
        cd.add_series("Cost", (900, 950))
        ch = s.shapes.add_chart(kind, 0, 0, Inches(5), Inches(3), cd).chart
        if title:
            ch.has_title = True
            ch.chart_title.text_frame.text = title
        raw = tmp_path / f"_raw_{name}"
        prs.save(raw)
        out = tmp_path / name
        with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if re.search(r"charts/chart[^/]*\.xml$", item.filename):
                    data = patch_fn(data.decode("utf-8")).encode("utf-8")
                zout.writestr(item.filename, data)
        return out

    # a) 3D, ofPie, stock, surface charts must extract all values (even with a title) and emit no unreadable warning
    for fname, kind, old_tag, new_tag in (
        ("bar3d.pptx", X.COLUMN_CLUSTERED, "c:barChart", "c:bar3DChart"),
        ("line3d.pptx", X.LINE, "c:lineChart", "c:line3DChart"),
        ("pie3d.pptx", X.PIE, "c:pieChart", "c:pie3DChart"),
        ("ofpie.pptx", X.PIE, "c:pieChart", "c:ofPieChart"),
        ("stock.pptx", X.LINE, "c:lineChart", "c:stockChart"),
        ("surface.pptx", X.LINE, "c:lineChart", "c:surfaceChart"),
        ("surface3d.pptx", X.LINE, "c:lineChart", "c:surface3DChart"),
    ):
        p = build_patched(fname, kind, lambda t, o=old_tag, n=new_tag: t.replace(o, n))
        parts, warnings = parse(p, "pptx")
        assert_valid_parts(parts)
        assert "Sales" in parts[0].text
        assert "Revenue | 1250.5 | 1300.25" in parts[0].text, (fname, parts[0].text)
        assert warnings == [], (fname, warnings)

    # b) Unreadable plot inside a chart that ALSO has a title and a readable plot counts once in skipped charts
    def add_broken_plot(xml_text: str) -> str:
        return xml_text.replace("</c:barChart>", "</c:barChart><c:radarChart><c:ser><c:val/></c:ser></c:radarChart>")

    p_combo = build_patched(
        "combo_bad.pptx",
        X.COLUMN_CLUSTERED,
        lambda t: t.replace("</c:barChart>", "</c:barChart><c:unknownFutureChart/>"),
    )
    # Also test a plot whose tag is in xCharts? Use a malformed barChart with missing plotArea/broken ser, or
    # test a chart with ONLY an unsupported plot + title so title is read AND unreadable chart warning fires!
    p_unreadable = build_patched(
        "unreadable_with_title.pptx",
        X.COLUMN_CLUSTERED,
        lambda t: re.sub(r"<c:barChart>.*?</c:barChart>", "<c:bogusChart/>", t, flags=re.S),
    )
    parts_u, warn_u = parse(p_unreadable, "pptx")
    assert_valid_parts(parts_u)
    assert "Sales" in parts_u[0].text
    assert "Skipped 1 unreadable chart(s) in PPTX." in warn_u, warn_u
    assert p_combo.exists()  # combo sanity check below
    parts_c, warn_c = parse(p_combo, "pptx")
    assert "Revenue | 1250.5 | 1300.25" in parts_c[0].text
    assert "Skipped 1 unreadable chart(s) in PPTX." in warn_c, warn_c

    # c) Axis titles + f) custom data label text
    prs_ax = Presentation()
    s_ax = prs_ax.slides.add_slide(prs_ax.slide_layouts[6])
    cd_ax = CategoryChartData()
    cd_ax.categories = ["2025", "2026"]
    cd_ax.add_series("Revenue", (1250.5, 1300.25))
    ch_ax = s_ax.shapes.add_chart(X.COLUMN_CLUSTERED, 0, 0, Inches(5), Inches(3), cd_ax).chart
    ch_ax.has_title = True
    ch_ax.chart_title.text_frame.text = "Sales"
    ch_ax.value_axis.has_title = True
    ch_ax.value_axis.axis_title.text_frame.text = "USD million"
    ch_ax.category_axis.has_title = True
    ch_ax.category_axis.axis_title.text_frame.text = "Fiscal year"
    dl = ch_ax.plots[0].series[0].points[1].data_label
    dl.has_text_frame = True
    dl.text_frame.text = "restated"
    p_ax = tmp_path / "axes.pptx"
    prs_ax.save(p_ax)
    parts_ax, warn_ax = parse(p_ax, "pptx")
    assert_valid_parts(parts_ax)
    lines_ax = parts_ax[0].text.splitlines()
    assert lines_ax[:3] == ["Sales", "Fiscal year", "USD million"]
    by_loc_ax = {s.location: parts_ax[0].text[s.start : s.end] for s in parts_ax[0].spans}
    assert by_loc_ax["chart 1, axis title 1"] == "Fiscal year"
    assert by_loc_ax["chart 1, axis title 2"] == "USD million"
    assert "Skipped 1 data label(s) with their own text in charts." in warn_ax, warn_ax

    # d) Display units on value axis: omit that axis's title and warn
    p_du = tmp_path / "dispunits.pptx"
    with zipfile.ZipFile(p_ax, "r") as zin, zipfile.ZipFile(p_du, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if re.search(r"charts/chart[^/]*\.xml$", item.filename):
                data = data.replace(
                    b"</c:valAx>",
                    b'<c:dispUnits><c:builtInUnit val="thousands"/></c:dispUnits></c:valAx>',
                )
            zout.writestr(item.filename, data)
    parts_du, warn_du = parse(p_du, "pptx")
    assert_valid_parts(parts_du)
    assert "Fiscal year" in parts_du[0].text
    assert "USD million" not in parts_du[0].text
    assert (
        "1 chart(s) show their values in display units such as thousands or millions; "
        "the full stored values are given."
    ) in warn_du, warn_du

    # e) Bubble chart sizes row after values
    prs_b = Presentation()
    s_b = prs_b.slides.add_slide(prs_b.slide_layouts[6])
    cd_b = BubbleChartData()
    ser_b = cd_b.add_series("Deals")
    ser_b.add_data_point(1.5, 20, 7)
    ser_b.add_data_point(2.5, 30, 9)
    s_b.shapes.add_chart(X.BUBBLE, 0, 0, Inches(5), Inches(3), cd_b)
    p_b = tmp_path / "bubble.pptx"
    prs_b.save(p_b)
    parts_b, warn_b = parse(p_b, "pptx")
    assert_valid_parts(parts_b)
    assert warn_b == []
    assert "Deals (size) | 7 | 9" in parts_b[0].text.splitlines()
    by_loc_b = {s.location: parts_b[0].text[s.start : s.end] for s in parts_b[0].spans}
    assert by_loc_b["chart 1, series 1 (Deals), size 1"] == "7"
    assert by_loc_b["chart 1, series 1 (Deals), size 2"] == "9"


def test_audit_g4_21_html_outdated_charset_label_with_valid_utf8(tmp_path):
    """Audit item 21: UTF-8 HTML with non-UTF-8 <meta charset> decodes as UTF-8 and warns; real old charsets stay."""
    # Valid UTF-8 bytes with outdated non-UTF-8 charset labels -> read as UTF-8 + 1 warning
    vn_text = "Tổng cộng 1.250.000 đồng"
    for label in ("iso-8859-1", "windows-1252", "gb2312", "shift_jis"):
        raw = f'<html><head><meta charset="{label}"></head><body><p>{vn_text}</p></body></html>'.encode("utf-8")
        p = tmp_path / f"utf8_as_{label}.html"
        p.write_bytes(raw)
        parts, warnings = parse(p, "html")
        assert_valid_parts(parts)
        assert parts[0].text == vn_text
        assert warnings == [
            f"The page names the charset {label}, but its bytes are valid UTF-8; it was read as UTF-8."
        ]

    # Real legacy encodings and pure ASCII must keep existing decoding with NO new warning
    legacy_cases = [
        ("windows-1252", "cp1252", "Café für Ärzte – 5 €"),
        ("gb2312", "gbk", "联通 新闻 体育"),
        ("shift_jis", "cp932", "請求書 合計"),
        ("windows-1251", "cp1251", "Итого 100"),
        ("iso-8859-1", "ascii", "Pure ASCII 12345"),
    ]
    for label, codec, expected in legacy_cases:
        raw = f'<html><head><meta charset="{label}"></head><body><p>{expected}</p></body></html>'.encode(codec)
        p = tmp_path / f"real_{label}.html"
        p.write_bytes(raw)
        parts, warnings = parse(p, "html")
        assert_valid_parts(parts)
        assert parts[0].text == expected
        assert warnings == [], (label, warnings)


def test_audit_g4_22_xlsx_unopenable_workbook_error_advice(tmp_path):
    """Audit item 22: load_workbook failure gives actionable re-save advice."""
    import zipfile

    import openpyxl

    raw = tmp_path / "raw_badstyle.xlsx"
    wb = openpyxl.Workbook()
    wb.active["A1"] = "Hello"
    wb.save(raw)

    # Corrupt styles.xml with invalid XML attribute/structure so _validate_ooxml_zip passes but load_workbook fails
    bad = tmp_path / "badstyle.xlsx"
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(bad, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/styles.xml":
                data = b"<styleSheet><broken"
            zout.writestr(item.filename, data)

    with pytest.raises(
        DocumentError,
        match=(
            r"^The xlsx file is corrupt or could not be opened\. "
            r"If it opens in Excel or LibreOffice, save it again there as \.xlsx and use the new copy\.$"
        ),
    ):
        parse(bad, "xlsx")


def test_audit_g4_23_large_rowspan_and_colspan_up_to_100(tmp_path):
    """Audit item 23: HTML rowspan up to MAX_TABLE_COLSPAN and HTML/DOCX/PPTX colspan/gridBefore up to 100."""
    import docx
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from pptx import Presentation
    from pptx.util import Inches

    # a) HTML rowspan 60 and 300: rows 51+ start with empty cell, row after group not shifted
    for n in (60, 300):
        body = "".join(
            f"<tr>{f'<td rowspan={n}>North</td>' if i == 0 else ''}<td>item{i}</td><td>{i}.00</td></tr>"
            for i in range(n)
        )
        html = (
            f"<table><tr><th>Region</th><th>Item</th><th>Amount</th></tr>{body}"
            "<tr><td>South</td><td>x</td><td>9</td></tr></table>"
        )
        parts, warnings = parse(make_html(tmp_path / f"rs_{n}.html", html), "html")
        assert_valid_parts(parts)
        assert warnings == []
        lines = "\n".join(pt.text for pt in parts).splitlines()
        assert lines[0] == "Region | Item | Amount"
        assert lines[1] == "North | item0 | 0.00"
        assert all(line.startswith(" | ") for line in lines[2:-1]), f"rowspan {n} shifted rows"
        assert lines[-1] == "South | x | 9"

    # b) HTML colspan 60 puts next cell in column 61
    cs_html = "<table><tr><td colspan=60>a</td><td>b</td></tr></table>"
    parts_cs, _ = parse(make_html(tmp_path / "cs60.html", cs_html), "html")
    assert_valid_parts(parts_cs)
    assert parts_cs[0].text.count(" | ") + 1 == 61
    assert parts_cs[0].text.endswith(" | b")

    # DOCX gridSpan 60 and gridBefore 60 followed by a cell
    d = docx.Document()
    tbl = d.add_table(2, 2)
    tbl.cell(0, 0).text = "Wide"
    tbl.cell(0, 1).text = "AfterSpan"
    tbl.cell(1, 0).text = "AfterBefore"
    tbl.cell(1, 1).text = ""
    gs = OxmlElement("w:gridSpan")
    gs.set(qn("w:val"), "60")
    tbl.cell(0, 0)._tc.get_or_add_tcPr().append(gs)
    gb = OxmlElement("w:gridBefore")
    gb.set(qn("w:val"), "60")
    tbl.rows[1]._tr.get_or_add_trPr().append(gb)
    p_docx = tmp_path / "span60.docx"
    d.save(p_docx)
    parts_d, _ = parse(p_docx, "docx")
    assert_valid_parts(parts_d)
    d_lines = parts_d[0].text.splitlines()
    assert d_lines[0].count(" | ") + 1 == 61 and d_lines[0].endswith(" | AfterSpan")
    assert d_lines[1].count(" | ") + 1 == 61 and d_lines[1].endswith(" | AfterBefore")

    # PPTX gridSpan 60 followed by a cell
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])
    ptbl = s.shapes.add_table(1, 2, Inches(1), Inches(1), Inches(6), Inches(1)).table
    ptbl.cell(0, 0).text = "Wide"
    ptbl.cell(0, 1).text = "AfterSpan"
    ptbl._tbl.tr_lst[0].tc_lst[0].set("gridSpan", "60")
    p_pptx = tmp_path / "span60.pptx"
    prs.save(p_pptx)
    parts_p, _ = parse(p_pptx, "pptx")
    assert_valid_parts(parts_p)
    assert parts_p[0].text.count(" | ") + 1 == 61 and parts_p[0].text.endswith(" | AfterSpan")


def test_audit_h1_input_separation_and_no_gluing(tmp_path):
    """HTML review H1 (f1): inputs without readable value separate neighbors; alnum borders get a space."""
    from deepseek_vision.quotes import verify_quote

    cases = [
        (
            '<p>Payment terms (days): <input type="radio" name="t">30'
            '<input type="radio" name="t" checked>60<input type="radio" name="t">90</p>',
            "Payment terms (days): 30 60 90",
            ("30", "60", "90"),
            ("306090",),
        ),
        (
            '<table><tr><td>Pallet</td><td><input type="checkbox">80'
            '<input type="checkbox" checked>120</td><td>500</td></tr></table>',
            "Pallet | 80 120 | 500",
            ("80", "120"),
            ("80120",),
        ),
        ('<p>Open 500<input type="submit" value="Pay">20 left</p>', "Open 500 20 left", ("500",), ("50020",)),
        ('<p>Net 1<input type="text">2<input type="text">3</p>', "Net 1 2 3", ("2",), ("123",)),
        (
            '<p>Insured: <input type="radio">Yes<input type="radio" checked>No</p>',
            "Insured: Yes No",
            ("Yes",),
            ("YesNo",),
        ),
        (
            '<table><tr><td>Qty</td><td><input value="10"><span>20</span></td></tr></table>',
            "Qty | 10 20",
            ("10",),
            ("1020",),
        ),
        ('<p><input value="John"><input value="Smith"></p>', "John Smith", ("Smith",), ("JohnSmith",)),
        ('<p><input value="John"><span>Smith</span></p>', "John Smith", ("John", "Smith"), ("JohnSmith",)),
        ('<div><input value="John"><span>Smith</span></div>', "John Smith", ("John", "Smith"), ("JohnSmith",)),
        ('<p><span>John</span><input value="Smith"></p>', "John Smith", ("John", "Smith"), ("JohnSmith",)),
        (
            '<p>Price $<input value="99.00">, tax <input value="10">%</p>',
            "Price $99.00, tax 10%",
            ("$99.00", "10%"),
            (),
        ),
        ('<p>10<input type="hidden" value="x">20</p>', "1020", ("1020",), ()),
    ]
    for idx, (html, expected, good_q, bad_q) in enumerate(cases):
        parts, _ = parse(make_html(tmp_path / f"h1_{idx}.html", html), "html")
        assert_valid_parts(parts)
        assert parts[0].text == expected, (html, parts[0].text)
        texts = {1: parts[0].text}
        for q in good_q:
            assert verify_quote(q, texts)["status"] == "verified", (html, q)
        for q in bad_q:
            assert verify_quote(q, texts)["status"] == "not_found", (html, q)


def test_audit_h2_visibility_hidden_keeps_place_in_table_and_line(tmp_path):
    """HTML review H2 (f2): visibility:hidden/collapse keeps empty cell/row/inline space; display:none removes it."""
    h_corner = (
        '<table><tr><th style="visibility:hidden">x</th><th>Q1</th><th>Q2</th></tr>'
        "<tr><td>North</td><td>10</td><td>20</td></tr></table>"
    )
    parts, warnings = parse(make_html(tmp_path / "h2_corner.html", h_corner), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == [" | Q1 | Q2", "North | 10 | 20"]
    assert any("1 element(s)" in w for w in warnings), warnings

    h_disc = (
        "<table><tr><th>Item</th><th>Discount</th><th>Amount</th></tr>"
        '<tr><td>Widget</td><td style="visibility:hidden">0</td><td>100</td></tr>'
        "<tr><td>Gadget</td><td>5</td><td>95</td></tr></table>"
    )
    parts, warnings = parse(make_html(tmp_path / "h2_disc.html", h_disc), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["Item | Discount | Amount", "Widget |  | 100", "Gadget | 5 | 95"]
    assert any("1 element(s)" in w for w in warnings), warnings

    h_row = (
        '<table><tr><td rowspan="2">North</td><td>Widget</td><td>10</td></tr>'
        '<tr style="visibility:collapse"><td>Gadget</td><td>20</td></tr>'
        "<tr><td>South</td><td>Widget</td><td>30</td></tr></table>"
    )
    parts, warnings = parse(make_html(tmp_path / "h2_row.html", h_row), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == ["North | Widget | 10", "South | Widget | 30"]
    assert any("1 element(s)" in w for w in warnings), warnings

    h_line_vis = '<p>Net 30<span style="visibility:hidden">45</span>60</p>'
    parts, warnings = parse(make_html(tmp_path / "h2_line_vis.html", h_line_vis), "html")
    assert_valid_parts(parts)
    assert parts[0].text == "Net 30 60"
    assert any("1 element(s)" in w for w in warnings), warnings

    h_line_none = '<p>Net 30<span style="display:none">45</span>60</p>'
    parts, warnings = parse(make_html(tmp_path / "h2_line_none.html", h_line_none), "html")
    assert_valid_parts(parts)
    assert parts[0].text == "Net 3060"

    h_ctrl = (
        '<table><tr><th>Item</th><th style="display:none">Cost</th><th>Amount</th></tr>'
        '<tr><td>Widget</td><td style="display:none">60</td><td>100</td></tr></table>'
    )
    parts, _ = parse(make_html(tmp_path / "h2_ctrl.html", h_ctrl), "html")
    assert parts[0].text.splitlines() == ["Item | Amount", "Widget | 100"]


def test_audit_h3_line_through_on_table_rows_groups_and_inline_cells(tmp_path):
    """HTML review H3 (f3): line-through on tr, thead/tbody/tfoot, table, and inline 1-col table tr/td warns."""
    s_attr = ' style="text-decoration:line-through"'
    head = "<tr><th>Item</th><th>Amount</th></tr>"
    row = "<tr><td>Widget</td><td>100</td></tr>"
    cases = [
        f"<table>{head}{row}<tr{s_attr}><td>Gadget</td><td>200</td></tr></table>",
        f"<table><thead{s_attr}>{head}</thead><tbody>{row}</tbody></table>",
        f"<table><thead>{head}</thead><tbody{s_attr}>{row}</tbody></table>",
        f"<table><tfoot><tr{s_attr}><td>Total</td><td>100</td></tr></tfoot></table>",
        f"<table{s_attr}>{head}{row}</table>",
        (
            f"<table>{head}<tr><td>Widget</td><td><table><tr><td{s_attr}>100</td></tr>"
            "<tr><td>90</td></tr></table></td></tr></table>"
        ),
        (
            f"<table>{head}<tr><td>Widget</td><td><table><tr{s_attr}><td>100</td></tr>"
            "<tr><td>90</td></tr></table></td></tr></table>"
        ),
    ]
    for idx, html in enumerate(cases):
        parts, warnings = parse(make_html(tmp_path / f"h3_{idx}.html", html), "html")
        assert_valid_parts(parts)
        assert any("struck-through" in w for w in warnings), (idx, html, warnings)


def test_audit_h4_html_rowspan_overlap_and_blank_spans_fast(tmp_path):
    """HTML review H4 (f6 & f7): overlapping colspan/rowspan keeps alignment; blank large spans stay fast."""
    import time

    overlap_html = (
        "<table><tr><th>Item</th><th>Net</th><th>Gross</th></tr>"
        '<tr><td>Widget</td><td>10</td><td rowspan="2">12</td></tr>'
        '<tr><td colspan="3">Section B</td></tr>'
        "<tr><td>Gadget</td><td>20</td><td>24</td></tr></table>"
    )
    parts, _ = parse(make_html(tmp_path / "h4_overlap.html", overlap_html), "html")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines()[-1] == "Gadget | 20 | 24"

    blank_1 = (
        "<table><tr>" + "<td colspan=100 rowspan=1000>" * 1000 + "</tr>"
        + "<tr></tr>" * 999 + "</table><p>Total 90</p>"
    )
    blank_2 = "<table>" + "<tr><td rowspan=1000 colspan=100>" * 3000 + "</table><p>Total 90</p>"
    for idx, html in enumerate((blank_1, blank_2)):
        t0 = time.monotonic()
        parts, _ = parse(make_html(tmp_path / f"h4_blank_{idx}.html", html), "html")
        elapsed = time.monotonic() - t0
        assert elapsed < 10.0, f"blank span case {idx} took {elapsed:.2f}s"
        assert_valid_parts(parts)
        assert parts[0].text == "Total 90"


def test_audit_h5_empty_struck_block_no_false_warning(tmp_path):
    """HTML review H5 (f4): struck blocks without visible text must not emit a struck-through warning."""
    no_warn_cases = [
        "<del><p></p></del><p>Total 90</p>",
        '<div>Price <s><div style="display:none">100</div></s> 90</div>',
        '<div style="text-decoration:line-through"><div></div></div><p>Total 90</p>',
        '<table style="text-decoration:line-through"><tr><td></td></tr></table><p>Total 90</p>',
        '<table><tr style="text-decoration:line-through"><td></td></tr><tr><td>Total 90</td></tr></table>',
        "<p>Price <s></s> 90</p>",
    ]
    for idx, html in enumerate(no_warn_cases):
        parts, warnings = parse(make_html(tmp_path / f"h5_{idx}.html", html), "html")
        assert_valid_parts(parts)
        assert not any("struck-through" in w for w in warnings), (idx, html, warnings)


def test_audit_o1_pptx_multilevel_categories_empty_cells_and_linear_time(tmp_path):
    """Office review O1 (f_mlvl): multi-level categories preserve empty slots, run in O(N), cap hostile ptCount."""
    import re
    import time
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    def make_mlvl(name: str, rows: list[tuple[str, str, int | None]], *, pt_count: int | None = None):
        cd = CategoryChartData()
        cd.categories = [str(i) for i in range(len(rows))]
        cd.add_series("Sales", [r[2] for r in rows])
        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[6]).shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(4), cd
        )
        raw = tmp_path / f"_raw_{name}"
        prs.save(raw)
        lvl_inner = (
            "<c:lvl>"
            + "".join(f'<c:pt idx="{i}"><c:v>{r[1]}</c:v></c:pt>' for i, r in enumerate(rows) if r[1])
            + "</c:lvl>"
        )
        lvl_outer = (
            "<c:lvl>"
            + "".join(f'<c:pt idx="{i}"><c:v>{r[0]}</c:v></c:pt>' for i, r in enumerate(rows) if r[0])
            + "</c:lvl>"
        )
        cnt = pt_count if pt_count is not None else len(rows)
        cat_xml = (
            f"<c:cat><c:multiLvlStrRef><c:f>Sheet1!$A$2:$B${len(rows) + 1}</c:f>"
            f'<c:multiLvlStrCache><c:ptCount val="{cnt}"/>{lvl_inner}{lvl_outer}'
            "</c:multiLvlStrCache></c:multiLvlStrRef></c:cat>"
        )
        out = tmp_path / name
        with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if re.match(r"ppt/charts/chart.*\.xml$", item.filename):
                    data = re.sub(r"<c:cat>.*?</c:cat>", cat_xml, data.decode("utf-8"), flags=re.S).encode("utf-8")
                zout.writestr(item.filename, data)
        return out

    # A. Empty row between groups: 30 must be under Q2 Plan, 40 under Q2 Actual
    rows_a = [("Q1", "Plan", 10), ("", "Actual", 20), ("", "", None), ("Q2", "Plan", 30), ("", "Actual", 40)]
    p_a = make_mlvl("ml_a.pptx", rows_a)
    parts_a, _ = parse(p_a, "pptx")
    assert_valid_parts(parts_a)
    by_val_a = {parts_a[0].text[s.start : s.end]: s.location for s in parts_a[0].spans if "(Sales)" in s.location}
    assert by_val_a["30"] == "chart 1, series 1 (Sales), Q2 Plan"
    assert by_val_a["40"] == "chart 1, series 1 (Sales), Q2 Actual"

    # B. Total row without inner label
    rows_b = [("North", "Gadget", 10), ("", "Widget", 20), ("Total", "", 30), ("South", "Gadget", 40)]
    p_b = make_mlvl("ml_b.pptx", rows_b)
    parts_b, _ = parse(p_b, "pptx")
    by_val_b = {parts_b[0].text[s.start : s.end]: s.location for s in parts_b[0].spans if "(Sales)" in s.location}
    assert by_val_b["30"] == "chart 1, series 1 (Sales), Total"
    assert by_val_b["40"] == "chart 1, series 1 (Sales), South Gadget"

    # C. Opening balance without outer label
    p_c = make_mlvl("ml_c.pptx", [("", "Opening", 100), ("2025", "Q1", 20), ("", "Q2", 30)])
    parts_c, _ = parse(p_c, "pptx")
    by_val_c = {parts_c[0].text[s.start : s.end]: s.location for s in parts_c[0].spans if "(Sales)" in s.location}
    assert by_val_c["100"] == "chart 1, series 1 (Sales), Opening"
    assert by_val_c["30"] == "chart 1, series 1 (Sales), 2025 Q2"

    # D. 1,600 labels must finish well under 1 second
    p_d = make_mlvl("ml_d.pptx", [(f"g{i}" if i % 4 == 0 else "", f"d{i}", i) for i in range(1600)])
    t0 = time.monotonic()
    parts_d, _ = parse(p_d, "pptx")
    assert time.monotonic() - t0 < 2.0
    assert_valid_parts(parts_d)

    # Hostile ptCount=999999999 must be capped cleanly without OOM or timeout
    p_h = make_mlvl("ml_hostile.pptx", [("Q1", "Plan", 10), ("", "Actual", 20)], pt_count=999_999_999)
    t0 = time.monotonic()
    parts_h, _ = parse(p_h, "pptx")
    assert time.monotonic() - t0 < 2.0
    assert_valid_parts(parts_h)


def test_audit_o2_xlsx_small_gaps_always_padded_and_5m_cap_warning(tmp_path):
    """Office review O2 (f_padcap): gaps <= 20 never hit sheet cap; far-apart warning explains header shift."""
    import openpyxl

    p = tmp_path / "export.xlsx"
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Orders")
    ws.append([f"H{c + 1}" for c in range(24)])
    filled = [0, 4, 8, 12, 16, 20, 23]
    for r in range(1, 6501):
        row = [None] * 24
        for c in filled:
            row[c] = r * 100 + c
        ws.append(row)
    wb.save(p)

    parts, warnings = parse(p, "xlsx")
    assert_valid_parts(parts)
    assert warnings == []
    lines = "\n".join(pt.text for pt in parts).splitlines()
    for check_r in (1, 5882, 5883, 6500):
        idxs = [i for i, v in enumerate(lines[check_r].split(" | ")) if v]
        assert idxs == filled, (check_r, idxs)

    p_far = tmp_path / "far_warn.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.title = "S"
    ws2["A1"] = "Start"
    ws2.cell(1, 150, "Far")
    wb2.save(p_far)
    _, w_far = parse(p_far, "xlsx")
    assert w_far == [
        'Sheet "S" has cells that are far apart; some empty places between them are left out, '
        "so values there may stand under another header. Use the cell locations."
    ]


def test_audit_o3_xlsx_x005f_decoded_once_shared_inline_and_formula(tmp_path):
    """Office review O3 (f_x005f): _x005F_ literal escapes in shared, inline, and formula strings decode once."""
    import zipfile

    import openpyxl

    names = ["Due_x0020_Date", "Unit_x0020_Price", "Net_x002e_Total", "A_x0031_0"]
    raw = tmp_path / "raw_x5f.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Due_x005F_x0020_Date"
    ws["B1"] = "Unit_x005F_x0020_Price"
    wb.save(raw)

    # Build a workbook containing shared strings, inlineStr, and t="str" formula result with _x005F_
    ss_items = "".join(f"<si><t>{n.replace('_x', '_x005F_x')}</t></si>" for n in names)
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(names)}" uniqueCount="{len(names)}">{ss_items}</sst>'
    ).encode("utf-8")
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        + "".join(f'<row r="{i + 1}"><c r="A{i + 1}" t="s"><v>{i}</v></c></row>' for i in range(len(names)))
        + '<row r="5"><c r="A5" t="inlineStr"><is><t>Due_x005F_x0020_Date</t></is></c>'
        '<c r="B5" t="str"><f>A1</f><v>Unit_x005F_x0020_Price</v></c></row>'
        "</sheetData></worksheet>"
    ).encode("utf-8")
    dst = tmp_path / "fields.xlsx"
    ct_add = (
        b'<Override PartName="/xl/sharedStrings.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
    )
    rel_add = (
        b'<Relationship Id="rIdSS9" '
        b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        b'Target="sharedStrings.xml"/>'
    )
    with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = sheet_xml
            elif item.filename == "[Content_Types].xml" and b"sharedStrings.xml" not in data:
                data = data.replace(b"</Types>", ct_add + b"</Types>")
            elif item.filename == "xl/_rels/workbook.xml.rels" and b"sharedStrings.xml" not in data:
                data = data.replace(b"</Relationships>", rel_add + b"</Relationships>")
            zout.writestr(item.filename, data)
        zout.writestr("xl/sharedStrings.xml", ss_xml)

    parts, warnings = parse(dst, "xlsx")
    assert_valid_parts(parts)
    assert warnings == []
    lines = parts[0].text.splitlines()
    assert lines[:4] == names
    assert lines[4] == "Due_x0020_Date | Unit_x0020_Price"


def test_audit_o4_pptx_pie_label_percent_format_ignored_when_showval_zero(tmp_path):
    """Office review O4/O9 (f_pie/v4_pie): ignore percent-only dLbls numFmt (showVal=0 or missing+showPercent=1)."""
    import re
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    cd = CategoryChartData(number_format='"$"0.0')
    cd.categories = ["Coffee", "Tea", "Cocoa"]
    cd.add_series("Sales", (4.3, 2.5, 1.2))
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    plot = slide.shapes.add_chart(XL_CHART_TYPE.PIE, Inches(1), Inches(1), Inches(6), Inches(4), cd).chart.plots[0]
    plot.has_data_labels = True
    labels = plot.data_labels
    labels.number_format = "0.0%"
    labels.number_format_is_linked = False
    labels.show_percentage = True
    labels.show_value = False
    p = tmp_path / "pie.pptx"
    prs.save(p)

    parts, _ = parse(p, "pptx")
    assert_valid_parts(parts)
    val_details = [s.detail for s in parts[0].spans if "(Sales)" in s.location]
    assert val_details == [{"number_format": '"$"0.0'}] * 3

    def make_pie_with_dlbls(name: str, dlbls_xml: str):
        prs_i = Presentation()
        s_i = prs_i.slides.add_slide(prs_i.slide_layouts[6])
        s_i.shapes.add_chart(XL_CHART_TYPE.PIE, Inches(1), Inches(1), Inches(6), Inches(4), cd)
        raw_i = tmp_path / f"_raw_{name}"
        prs_i.save(raw_i)
        out_i = tmp_path / name
        with zipfile.ZipFile(raw_i, "r") as zin, zipfile.ZipFile(out_i, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                b = zin.read(item.filename)
                if re.match(r"ppt/charts/chart.*\.xml$", item.filename):
                    b = re.sub(r"<c:cat>", lambda _m: dlbls_xml + "<c:cat>", b.decode("utf-8"), count=1).encode("utf-8")
                zout.writestr(item.filename, b)
        return out_i

    # O9: Office 2007 form (showPercent="1" or valueless <c:showPercent/>, no c:showVal) -> ignore 0.0% label format
    for fname, flags in (
        ("pie_2007_val1.pptx", '<c:showCatName val="1"/><c:showPercent val="1"/>'),
        ("pie_2007_noval.pptx", "<c:showPercent/>"),
    ):
        dlbls = f'<c:dLbls><c:numFmt formatCode="0.0%" sourceLinked="0"/>{flags}</c:dLbls>'
        parts_i, _ = parse(make_pie_with_dlbls(fname, dlbls), "pptx")
        assert_valid_parts(parts_i)
        details_i = [s.detail for s in parts_i[0].spans if "(Sales)" in s.location]
        assert details_i == [{"number_format": '"$"0.0'}] * 3, (fname, details_i)

    # Control: showVal="1" together with showPercent="1" -> label format IS used
    dlbls_both = (
        '<c:dLbls><c:numFmt formatCode="#,##0.00" sourceLinked="0"/>'
        '<c:showVal val="1"/><c:showPercent val="1"/></c:dLbls>'
    )
    parts_both, _ = parse(make_pie_with_dlbls("pie_both.pptx", dlbls_both), "pptx")
    assert_valid_parts(parts_both)
    details_both = [s.detail for s in parts_both[0].spans if "(Sales)" in s.location]
    assert details_both == [{"number_format": "#,##0.00"}] * 3


def test_audit_o5_docx_textbox_table_not_nested_and_nested_only_scan(tmp_path):
    """Office review O5 (f_docx_nested): textboxes do not trigger nested-table unwrapping; plain tables stay fast."""
    import zipfile

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ns = (
        f'xmlns:w="{w_ns}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
        'xmlns:v="urn:schemas-microsoft-com:vml"'
    )
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006"

    def par(text: str) -> str:
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def row(*cells: str) -> str:
        return "<w:tr>" + "".join(f"<w:tc>{c}</w:tc>" for c in cells) + "</w:tr>"

    def table(*rows: str) -> str:
        return "<w:tbl>" + "".join(rows) + "</w:tbl>"

    inner = f"<w:txbxContent>{table(row(par('Checked'), par('yes')))}<w:p/></w:txbxContent>"
    box = (
        '<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic>'
        f'<a:graphicData uri="wps"><wps:wsp><wps:txbx>{inner}</wps:txbx></wps:wsp></a:graphicData>'
        "</a:graphic></wp:anchor></w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict><v:shape><v:textbox>{inner}</v:textbox></v:shape></w:pict></mc:Fallback>"
        "</mc:AlternateContent></w:r>"
    )
    body = table(
        row(par("Item"), par("Qty"), par("Price"), par("Amount")),
        row(f"<w:p>{box}<w:r><w:t>Widget</w:t></w:r></w:p>", par("2"), par("5.00"), par("10.00")),
        row(par("Gadget"), par("3"), par("4.00"), par("12.00")),
    )
    p = tmp_path / "txbx_tbl.docx"
    ct = (
        f'<Types xmlns="{pkg}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    rels = (
        f'<Relationships xmlns="{pkg}/relationships">'
        f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zout:
        zout.writestr("[Content_Types].xml", ct)
        zout.writestr("_rels/.rels", rels)
        zout.writestr("word/document.xml", f"<w:document {ns}><w:body>{body}<w:sectPr/></w:body></w:document>")

    parts, warnings = parse(p, "docx")
    assert_valid_parts(parts)
    assert parts[0].text.splitlines() == [
        "Item | Qty | Price | Amount",
        "Widget | 2 | 5.00 | 10.00",
        "Gadget | 3 | 4.00 | 12.00",
    ]
    assert any("1 text box(es)" in w for w in warnings), warnings


def test_audit_o6_pptx_chart_na_value_linked_title_and_area3d(tmp_path):
    """Office review O6 (f_lost): #N/A value stays in place, linked chart title is read, area3DChart is read."""
    import re
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    def build_chart(name: str, kind, change_fn, *, title: str | None = None):
        cd = CategoryChartData()
        cd.categories = ["Q1", "Q2", "Q3", "Q4"]
        cd.add_series("Actual", (10, 20, 30, 40))
        cd.add_series("Forecast", (11, 21, 31, 41))
        cd.add_series("Budget", (12, 22, 32, 42))
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        ch = slide.shapes.add_chart(kind, Inches(1), Inches(1), Inches(6), Inches(4), cd).chart
        if title:
            ch.has_title = True
            ch.chart_title.text_frame.text = title
        raw = tmp_path / f"_r_{name}"
        prs.save(raw)
        dst = tmp_path / name
        with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if re.match(r"ppt/charts/chart.*\.xml$", item.filename):
                    data = change_fn(data.decode("utf-8")).encode("utf-8")
                zout.writestr(item.filename, data)
        return dst

    # A. #N/A in Forecast Q2 keeps Forecast and Budget intact
    p_na = build_chart("na.pptx", XL_CHART_TYPE.LINE, lambda s: re.sub(r"<c:v>21(\.0)?</c:v>", "<c:v>#N/A</c:v>", s))
    parts_na, warn_na = parse(p_na, "pptx")
    assert_valid_parts(parts_na)
    assert warn_na == []
    assert "Forecast | 11 | #N/A | 31 | 41" in parts_na[0].text
    assert "Budget | 12 | 22 | 32 | 42" in parts_na[0].text

    # B. Linked chart title (<c:strRef>) is read
    link = (
        '<c:tx><c:strRef><c:f>Sheet1!$A$1</c:f><c:strCache><c:ptCount val="1"/>'
        '<c:pt idx="0"><c:v>Sales 2025 in USD million</c:v></c:pt></c:strCache></c:strRef></c:tx>'
    )
    p_link = build_chart(
        "linked_title.pptx",
        XL_CHART_TYPE.LINE,
        lambda s: re.sub(r"<c:tx>\s*<c:rich>.*?</c:rich>\s*</c:tx>", link, s, count=1, flags=re.S),
        title="x",
    )
    parts_l, warn_l = parse(p_link, "pptx")
    assert warn_l == []
    assert parts_l[0].text.splitlines()[0] == "Sales 2025 in USD million"

    # C. 3-D area chart extracts all series
    p_a3d = build_chart("area3d.pptx", XL_CHART_TYPE.AREA, lambda s: s.replace("c:areaChart", "c:area3DChart"))
    parts_a3d, warn_a3d = parse(p_a3d, "pptx")
    assert warn_a3d == []
    assert "Actual | 10 | 20 | 30 | 40" in parts_a3d[0].text
    assert "Budget | 12 | 22 | 32 | 42" in parts_a3d[0].text


def test_audit_o7_pptx_sparse_bubble_size_xval_and_hostile_ptcount_cap(tmp_path):
    """Office review O7 (f_bubble): missing bubbleSize/xVal keeps empty slot; hostile idx/ptCount capped at 100k."""
    import re
    import time
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import BubbleChartData, XyChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    def build_sparse(name: str, kind, data, elem: str, *, hostile_ptcount: bool = False):
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_chart(kind, Inches(1), Inches(1), Inches(6), Inches(4), data)
        raw = tmp_path / f"_r_{name}"
        prs.save(raw)
        dst = tmp_path / name
        with zipfile.ZipFile(raw, "r") as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                b = zin.read(item.filename)
                if re.match(r"ppt/charts/chart.*\.xml$", item.filename):
                    t = b.decode("utf-8")
                    t, n = re.subn(rf'(<c:{elem}>.*?)<c:pt idx="1">.*?</c:pt>', r"\1", t, count=1, flags=re.S)
                    assert n == 1
                    if hostile_ptcount:
                        pat = rf'(<c:{elem}>.*?)<c:ptCount val="\d+"/>'
                        t = re.sub(pat, r'\1<c:ptCount val="999999999"/>', t, count=1, flags=re.S)
                    b = t.encode("utf-8")
                zout.writestr(item.filename, b)
        return dst

    bdata = BubbleChartData()
    bser = bdata.add_series("Deals")
    for x, y, sz in ((1, 10, 100), (2, 20, 200), (3, 30, 300), (4, 40, 400)):
        bser.add_data_point(x, y, sz)
    p_b = build_sparse("sparse_b.pptx", XL_CHART_TYPE.BUBBLE, bdata, "bubbleSize")
    parts_b, _ = parse(p_b, "pptx")
    assert_valid_parts(parts_b)
    assert "Deals (size) | 100 |  | 300 | 400" in parts_b[0].text.splitlines()
    by_val_b = {parts_b[0].text[s.start : s.end]: s.location for s in parts_b[0].spans if "size" in s.location}
    assert by_val_b["300"] == "chart 1, series 1 (Deals), size 3"

    xdata = XyChartData()
    xser = xdata.add_series("Test")
    for x, y in ((1, 10), (2, 20), (3, 30), (4, 40)):
        xser.add_data_point(x, y)
    p_x = build_sparse("sparse_x.pptx", XL_CHART_TYPE.XY_SCATTER, xdata, "xVal")
    parts_x, _ = parse(p_x, "pptx")
    assert_valid_parts(parts_x)
    assert "Test (x) | 1 |  | 3 | 4" in parts_x[0].text.splitlines()

    p_h = build_sparse("hostile_b.pptx", XL_CHART_TYPE.BUBBLE, bdata, "bubbleSize", hostile_ptcount=True)
    t0 = time.monotonic()
    parts_h, _ = parse(p_h, "pptx")
    assert time.monotonic() - t0 < 2.0
    assert_valid_parts(parts_h)


def test_audit_o8_pptx_no_false_hidden_or_autofield_dlbl_warnings(tmp_path):
    """Office review O8 (f_hidden): hidden pic/empty OLE frame and [VALUE]-only labels give no false warnings."""
    import re
    import zipfile

    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.oxml import parse_xml
    from pptx.util import Inches

    # A. Hidden empty think-cell OLE graphicFrame -> no "hidden shape(s)" warning
    prs_a = Presentation()
    sa = prs_a.slides.add_slide(prs_a.slide_layouts[6])
    sa.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text_frame.text = "Revenue 2025"
    sa.shapes._spTree.append(
        parse_xml(
            '<p:graphicFrame xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:nvGraphicFramePr><p:cNvPr id="77" name="think-cell" hidden="1"/>'
            "<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>"
            '<p:xfrm><a:off x="0" y="0"/><a:ext cx="1" cy="1"/></p:xfrm><a:graphic>'
            '<a:graphicData uri="http://schemas.openxmlformats.org/presentationml/2006/ole">'
            '<p:oleObj name="tc" r:id="rId9"><p:embed/></p:oleObj></a:graphicData></a:graphic></p:graphicFrame>'
        )
    )
    pa = tmp_path / "hidden_ole.pptx"
    prs_a.save(pa)
    _, wa = parse(pa, "pptx")
    assert not any("hidden shape" in w for w in wa), wa

    # B. Data label with ONLY automatic [VALUE] field -> no skipped-label warning; text next to field DOES warn
    cd = CategoryChartData()
    cd.categories = ["North", "South"]
    cd.add_series("Sales", (10, 20))
    prs_b = Presentation()
    prs_b.slides.add_slide(prs_b.slide_layouts[6]).shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, Inches(6), Inches(4), cd
    )
    raw_b = tmp_path / "_rb.pptx"
    prs_b.save(raw_b)
    show_flags = '<c:showVal val="1"/><c:showCatName val="0"/>'
    lbl_auto = (
        '<c:dLbls><c:dLbl><c:idx val="0"/><c:tx><c:rich><a:bodyPr/><a:p>'
        '<a:fld id="{0F1E2D3C-0000-4000-8000-000000000001}" type="VALUE"><a:t>[VALUE]</a:t></a:fld>'
        f"</a:p></c:rich></c:tx>{show_flags}</c:dLbl>{show_flags}</c:dLbls>"
    )
    lbl_mixed = lbl_auto.replace("</a:fld></a:p>", "</a:fld><a:r><a:t> est.</a:t></a:r></a:p>")
    for fname, lbl, expect_warn in (("auto_lbl.pptx", lbl_auto, False), ("mixed_lbl.pptx", lbl_mixed, True)):
        dst = tmp_path / fname
        with zipfile.ZipFile(raw_b, "r") as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                b = zin.read(item.filename)
                if re.match(r"ppt/charts/chart.*\.xml$", item.filename):
                    b = b.replace(b"<c:cat>", lbl.encode("utf-8") + b"<c:cat>", 1)
                zout.writestr(item.filename, b)
        _, wb_w = parse(dst, "pptx")
        has_w = any("data label(s) with their own text" in w for w in wb_w)
        assert has_w is expect_warn, (fname, wb_w)

    # C. Hidden picture -> image warning only, no "hidden shape(s)" warning
    png = tmp_path / "dot.png"
    png.write_bytes(make_tiny_png_bytes())
    prs_c = Presentation()
    sc = prs_c.slides.add_slide(prs_c.slide_layouts[6])
    sc.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text_frame.text = "Revenue 2025"
    sc.shapes.add_picture(str(png), Inches(1), Inches(3))._element.nvPicPr.cNvPr.set("hidden", "1")
    pc = tmp_path / "hidden_pic.pptx"
    prs_c.save(pc)
    _, wc = parse(pc, "pptx")
    assert not any("hidden shape" in w for w in wc), wc
    assert any("1 image(s)" in w for w in wc), wc


def test_audit_h6_indented_inner_table_keeps_columns_and_matches_compact(tmp_path):
    """HTML review H6 (mail.py/ws.py): indented inner tables keep row columns and match compact form."""
    head = (
        "<!doctype html><html><body>\n<h1>Order 1001</h1>\n<table>\n  <thead>\n    <tr>\n"
        "      <th>Product</th>\n      <th>Qty</th>\n      <th>Price</th>\n    </tr>\n  </thead>\n  <tbody>\n"
    )
    end = "  </tbody>\n</table>\n</body></html>"

    def outer_row(cell_html: str, qty: int, price: str) -> str:
        return (
            f"    <tr>\n      <td>\n{cell_html}\n      </td>\n"
            f"      <td>{qty}</td>\n      <td>{price}</td>\n    </tr>\n"
        )

    def one_col(*vals: str) -> str:
        inner = "".join(f"          <tr>\n            <td>{v}</td>\n          </tr>\n" for v in vals)
        return f"        <table>\n{inner}        </table>"

    def pic_name(val: str) -> str:
        return (
            '        <table>\n          <tr>\n            <td><img src="p.png"></td>\n'
            f"            <td>{val}</td>\n          </tr>\n        </table>"
        )

    # Shop e-mail with one-column inner table in product cell
    mail_1 = (
        head
        + outer_row(one_col("Blue mug", "SKU 4711"), 2, "19.80")
        + outer_row(one_col("Tea pot"), 1, "35.00")
        + end
    )
    parts_1, warn_1 = parse(make_html(tmp_path / "mail_one.html", mail_1), "html")
    assert_valid_parts(parts_1)
    assert warn_1 == []
    assert parts_1[0].text == "Order 1001\nProduct | Qty | Price\nBlue mug\nSKU 4711 | 2 | 19.80\nTea pot | 1 | 35.00"
    by_val_1 = {parts_1[0].text[s.start : s.end]: s.location for s in parts_1[0].spans}
    assert by_val_1["35.00"] == 'under "Order 1001", table 1, row 3, cell 3'

    # Shop e-mail with picture+name inner table in product cell
    mail_2 = (
        head
        + outer_row(pic_name("Blue mug"), 2, "19.80")
        + outer_row(pic_name("Tea pot"), 1, "35.00")
        + end
    )
    parts_2, warn_2 = parse(make_html(tmp_path / "mail_pic.html", mail_2), "html")
    assert_valid_parts(parts_2)
    assert parts_2[0].text == "Order 1001\nProduct | Qty | Price\nBlue mug | 2 | 19.80\nTea pot | 1 | 35.00"
    by_val_2 = {parts_2[0].text[s.start : s.end]: s.location for s in parts_2[0].spans}
    assert by_val_2["35.00"] == 'under "Order 1001", table 1, row 3, cell 3'
    assert any("2 image(s)" in w for w in warn_2), warn_2

    # Compact vs indented forms must produce identical text, locations, and warnings across 7 inner-table kinds
    inner_cases = [
        ("empty_first", "<table><tr><td></td><td>Express</td></tr></table>"),
        ("checkbox_first", '<table><tr><td><input type="checkbox" checked></td><td>Express</td></tr></table>'),
        ("picture_first", '<table><tr><td><img src="x.png"></td><td>Express</td></tr></table>'),
        ("vis_hidden_first", '<table><tr><td style="visibility:hidden">x</td><td>Express</td></tr></table>'),
        ("three_rows_one_col", "<table><tr><td>Line 1</td></tr><tr><td>Line 2</td></tr><tr><td>Line 3</td></tr></table>"),
        ("two_text_cells", "<table><tr><td>Net</td><td>10</td></tr><tr><td>Tax</td><td>2</td></tr></table>"),
        ("struck_cell", '<table><tr><td style="text-decoration:line-through">100</td></tr><tr><td>90</td></tr></table>'),
    ]
    for name, inner_compact in inner_cases:
        inner_indented = (
            inner_compact.replace("<table>", "\n      <table>\n")
            .replace("<tr>", "        <tr>\n")
            .replace("</tr>", "        </tr>\n")
            .replace("<td", "          <td")
            .replace("</td>", "</td>\n")
            .replace("</table>", "      </table>\n    ")
        )
        compact_html = f"<table><tr><td>Order 1</td><td>{inner_compact}</td><td>5.00</td></tr></table>"
        indented_html = (
            f"<table>\n  <tr>\n    <td>Order 1</td>\n    <td>{inner_indented}</td>\n"
            "    <td>5.00</td>\n  </tr>\n</table>"
        )
        pc_p, pc_w = parse(make_html(tmp_path / f"h6_c_{name}.html", compact_html), "html")
        pi_p, pi_w = parse(make_html(tmp_path / f"h6_i_{name}.html", indented_html), "html")
        assert_valid_parts(pc_p)
        assert_valid_parts(pi_p)
        assert pc_p == pi_p, (name, pc_p[0].text, pi_p[0].text)
        assert pc_w == pi_w, (name, pc_w, pi_w)
        if name in ("empty_first", "checkbox_first", "picture_first", "vis_hidden_first"):
            assert pi_p[0].text == "Order 1 | Express | 5.00", (name, pi_p[0].text)
        if name == "struck_cell":
            assert pi_w == ["Found 1 struck-through text element(s) (<del>/<s>); their text was included."]


def test_audit_o10_xlsx_shared_workbook_padding_budget(tmp_path, monkeypatch):
    """Office review O10: XLSX wide-gap padding budget is shared across all sheets; gaps <= 20 stay full."""
    from openpyxl import Workbook

    monkeypatch.setattr(parsers, "_MAX_XLSX_PAD", 60)

    wb = Workbook()
    ws1 = wb.active
    ws1.title = "First"
    # Two rows with gap = 30 (cols 1 and 32): uses all 60 empty cells of the workbook budget.
    ws1.cell(row=1, column=1, value="r1")
    ws1.cell(row=1, column=32, value="end1")
    ws1.cell(row=2, column=1, value="r2")
    ws1.cell(row=2, column=32, value="end2")

    ws2 = wb.create_sheet("Second")
    # Row 1: wide gap = 30 (cols 1 and 32) exceeds the exhausted workbook budget -> shortened + warning.
    ws2.cell(row=1, column=1, value="s2_wide")
    ws2.cell(row=1, column=32, value="far")
    # Row 2: gap = 20 (cols 1 and 22) is always padded in full and not counted against the budget.
    ws2.cell(row=2, column=1, value="s2_20")
    ws2.cell(row=2, column=22, value="near")

    p = tmp_path / "shared_pad_budget.xlsx"
    wb.save(p)

    parts, warnings = parse(p, "xlsx")
    assert_valid_parts(parts)
    assert len(parts) == 2

    first_lines = parts[0].text.splitlines()
    assert len(first_lines) == 2
    assert first_lines[0].split(" | ") == ["r1"] + [""] * 30 + ["end1"]
    assert first_lines[1].split(" | ") == ["r2"] + [""] * 30 + ["end2"]

    second_lines = parts[1].text.splitlines()
    assert len(second_lines) == 2
    assert second_lines[0] == "s2_wide |  | far"
    assert second_lines[1].split(" | ") == ["s2_20"] + [""] * 20 + ["near"]

    assert len(warnings) == 1, warnings
    assert 'Sheet "Second"' in warnings[0] and "far apart" in warnings[0], warnings
    assert not any('Sheet "First"' in w for w in warnings), warnings
