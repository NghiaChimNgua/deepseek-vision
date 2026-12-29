"""Tests for document parsers: span invariants, format semantics, Unicode, and hostile inputs."""

from __future__ import annotations

import pytest
from office_fixtures import (
    UNICODE_COMBINING,
    UNICODE_EMOJI,
    UNICODE_SAMPLE,
    UNICODE_VIETNAMESE,
    make_csv,
    make_fake_pdf_bytes,
    make_html,
    make_md,
    make_ole2_legacy,
    make_tiny_png_bytes,
    make_txt,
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
