"""Tests for document parsers: span invariants, format semantics, Unicode, and hostile inputs."""

from __future__ import annotations

import pytest
from office_fixtures import (
    UNICODE_COMBINING,
    UNICODE_EMOJI,
    UNICODE_SAMPLE,
    UNICODE_VIETNAMESE,
    make_fake_pdf_bytes,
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
