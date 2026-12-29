"""Programmatic document and hostile-input fixtures for parser tests (no binary files in repo)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

# Realistic multilingual Unicode text: Vietnamese (precomposed + combining accents) and emoji (incl. ZWJ).
UNICODE_VIETNAMESE = "Tổng doanh thu quý 1: 1.250.000 VNĐ — Công ty Cổ phần Ánh Dương"
UNICODE_COMBINING = "Cafe\u0301 & pho\u031b\u0309 (e\u0302\u0301 + a\u0306\u0300)"
UNICODE_EMOJI = "Status: ✅ 🚀 📊 Family: 👨‍👩‍👧‍👦 🇻🇳"
UNICODE_SAMPLE = f"{UNICODE_VIETNAMESE} | {UNICODE_COMBINING} | {UNICODE_EMOJI}"

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def make_txt(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_md(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_csv(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_html(path: Path, html_text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(html_text.encode(encoding))
    return path


def make_fake_pdf_bytes() -> bytes:
    return b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def make_ole2_legacy(path: Path, kind: str = "doc") -> Path:
    """Create a minimal OLE2-header binary blob mimicking legacy .doc/.xls/.ppt."""
    marker = {
        "doc": "WordDocument",
        "xls": "Workbook",
        "ppt": "PowerPoint Document",
    }.get(kind, "Workbook")
    data = OLE2_MAGIC + b"\x00" * 504 + marker.encode("utf-16-le") + b"\x00" * 256
    path.write_bytes(data)
    return path


def make_encrypted_ooxml(path: Path) -> Path:
    """Create a minimal OLE2-wrapped MS-OFFCRYPTO encrypted Office container."""
    data = (
        OLE2_MAGIC
        + b"\x00" * 504
        + "EncryptionInfo".encode("utf-16-le")
        + b"\x00" * 64
        + "EncryptedPackage".encode("utf-16-le")
        + b"\x00" * 256
    )
    path.write_bytes(data)
    return path


def make_zip_bomb(path: Path, uncompressed_mb: int = 320, inner_name: str = "word/document.xml") -> Path:
    """Create a small compressed zip whose inner member inflates past MAX_ZIP_UNCOMPRESSED_BYTES."""
    chunk = b"A" * (1024 * 1024)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        with zf.open(inner_name, "w") as out:
            for _ in range(uncompressed_mb):
                out.write(chunk)
    return path


def make_high_ratio_zip(path: Path, size_mb: int = 20, inner_name: str = "word/document.xml") -> Path:
    """Create a zip under the 300 MB uncompressed cap but with extreme compression ratio (>500:1)."""
    payload = b"0" * (size_mb * 1024 * 1024)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(inner_name, payload)
    return path


def make_too_many_members_zip(path: Path, count: int = 5005) -> Path:
    """Create a zip exceeding MAX_ZIP_MEMBERS."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for i in range(count):
            zf.writestr(f"m/{i}.xml", b"<a/>")
    return path


def inject_xml_in_zip(src: Path, dst: Path, member: str, replacement: bytes) -> Path:
    """Copy an OOXML zip to dst, replacing one member's bytes."""
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = replacement if item.filename == member else zin.read(item.filename)
            zout.writestr(item, data)
    return dst


def make_truncated_copy(src: Path, dst: Path, fraction: float = 0.4) -> Path:
    """Write only the first fraction of bytes of src to dst."""
    raw = src.read_bytes()
    dst.write_bytes(raw[: max(1, int(len(raw) * fraction))])
    return dst


def make_tiny_png_bytes() -> bytes:
    """Return a valid 1x1 PNG in memory without external files."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (1, 1), color=(255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


BILLION_LAUGHS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
  <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
]>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body><w:p><w:r><w:t>&lol4;</w:t></w:r></w:p></w:body>
</w:document>
"""

XXE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE foo [
  <!ENTITY xxe SYSTEM "file:///etc/passwd">
]>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body>
</w:document>
"""


def make_docx_rich(path: Path) -> Path:
    """Create a DOCX with headings, tables in order, headers/footers, footnotes, tracked changes, and skipped items."""
    import docx
    from lxml import etree

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    wp_ns = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    wps_ns = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"

    doc = docx.Document()
    sec = doc.sections[0]
    sec.header.paragraphs[0].text = "Confidential Header"
    sec.footer.paragraphs[0].text = "Footer Page Note"

    doc.add_heading("Executive Summary", level=1)
    doc.add_paragraph(UNICODE_VIETNAMESE)

    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Item"
    table.cell(0, 1).text = "Amount"
    table.cell(1, 0).text = UNICODE_COMBINING
    table.cell(1, 1).text = "$1,250.00"

    doc.add_heading("Appendix", level=2)
    doc.add_paragraph(UNICODE_EMOJI)

    # Tracked insertion + tracked deletion in one paragraph
    p_track = doc.add_paragraph("Keep ")
    ins = etree.SubElement(p_track._p, f"{{{w_ns}}}ins", {f"{{{w_ns}}}id": "1"})
    r_ins = etree.SubElement(ins, f"{{{w_ns}}}r")
    t_ins = etree.SubElement(r_ins, f"{{{w_ns}}}t")
    t_ins.text = "INSERTED_CLAUSE"
    dele = etree.SubElement(p_track._p, f"{{{w_ns}}}del", {f"{{{w_ns}}}id": "2"})
    r_del = etree.SubElement(dele, f"{{{w_ns}}}r")
    t_del = etree.SubElement(r_del, f"{{{w_ns}}}delText")
    t_del.text = "DELETED_CLAUSE"
    r_end = etree.SubElement(p_track._p, f"{{{w_ns}}}r")
    t_end = etree.SubElement(r_end, f"{{{w_ns}}}t")
    t_end.text = " end."

    # Embedded image (should be skipped with warning)
    doc.add_picture(io.BytesIO(make_tiny_png_bytes()))

    # Text box inside a paragraph (should be skipped with warning)
    p_tb = doc.add_paragraph()
    r_tb = etree.SubElement(p_tb._p, f"{{{w_ns}}}r")
    drawing = etree.SubElement(r_tb, f"{{{w_ns}}}drawing")
    inline = etree.SubElement(drawing, f"{{{wp_ns}}}inline")
    txbx = etree.SubElement(inline, f"{{{wps_ns}}}txbx")
    txbx_content = etree.SubElement(txbx, f"{{{w_ns}}}txbxContent")
    tb_p = etree.SubElement(txbx_content, f"{{{w_ns}}}p")
    tb_r = etree.SubElement(tb_p, f"{{{w_ns}}}r")
    tb_t = etree.SubElement(tb_r, f"{{{w_ns}}}t")
    tb_t.text = "TEXTBOX_SKIPPED"

    # Comment reference
    p_cm = doc.add_paragraph("Paragraph with comment.")
    r_cm = etree.SubElement(p_cm._p, f"{{{w_ns}}}r")
    etree.SubElement(r_cm, f"{{{w_ns}}}commentReference", {f"{{{w_ns}}}id": "0"})

    raw_buf = io.BytesIO()
    doc.save(raw_buf)
    raw_buf.seek(0)

    # Inject footnotes.xml, comments.xml, and relationships into the package
    footnotes_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:footnotes xmlns:w="{w_ns}">'
        f'<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:t>---</w:t></w:r></w:p></w:footnote>'
        f'<w:footnote w:id="1"><w:p><w:r><w:t>Footnote explanation text</w:t></w:r></w:p></w:footnote>'
        f"</w:footnotes>"
    ).encode("utf-8")
    comments_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:comments xmlns:w="{w_ns}">'
        f'<w:comment w:id="0" w:author="Reviewer"><w:p><w:r><w:t>HIDDEN_COMMENT</w:t></w:r></w:p></w:comment>'
        f"</w:comments>"
    ).encode("utf-8")

    with zipfile.ZipFile(raw_buf, "r") as zin, zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/_rels/document.xml.rels":
                rel_extra = (
                    b'<Relationship Id="rIdFootnotes" '
                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" '
                    b'Target="footnotes.xml"/>'
                    b'<Relationship Id="rIdComments" '
                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" '
                    b'Target="comments.xml"/>'
                )
                data = data.replace(b"</Relationships>", rel_extra + b"</Relationships>")
            elif item.filename == "[Content_Types].xml":
                ct_extra = (
                    b'<Override PartName="/word/footnotes.xml" '
                    b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>'
                    b'<Override PartName="/word/comments.xml" '
                    b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
                )
                data = data.replace(b"</Types>", ct_extra + b"</Types>")
            zout.writestr(item, data)
        zout.writestr("word/footnotes.xml", footnotes_xml)
        zout.writestr("word/comments.xml", comments_xml)
    return path


def make_macro_zip(src: Path, dst: Path) -> Path:
    """Copy a valid OOXML file and inject word/vbaProject.bin to simulate a macro-bearing document."""
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("word/vbaProject.bin", b"FAKE_VBA_MACRO")
    return dst


def make_xlsx_rich(path: Path) -> Path:
    """Create an XLSX with float-noise numbers, dates, cached & uncached formulas, hidden items, and an image."""
    import datetime as dt

    import openpyxl
    from openpyxl.drawing.image import Image as XlImage

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Q1"
    ws["A1"] = "Item"
    ws["B1"] = "Amount"
    ws["C1"] = "Date"
    ws["D1"] = "Note"

    ws["A2"] = UNICODE_VIETNAMESE
    ws["B2"] = 0.1 + 0.2  # 0.30000000000000004
    ws["C2"] = dt.date(2026, 3, 15)
    ws["D2"] = UNICODE_COMBINING

    ws["A3"] = "Subtotal"
    ws["B3"] = 1250.5
    ws["B3"].number_format = "$#,##0.00"
    ws["C3"] = dt.datetime(2026, 3, 15, 14, 30, 0)
    ws["D3"] = UNICODE_EMOJI
    ws.row_dimensions[3].hidden = True

    ws["A4"] = "Cached Total"
    ws["B4"] = "=SUM(B2:B3)"
    ws["B4"].number_format = "$#,##0.00"
    ws["C4"] = "=B3*2"
    ws.column_dimensions["D"].hidden = True

    ws.add_image(XlImage(io.BytesIO(make_tiny_png_bytes())), "E1")

    ws_hidden = wb.create_sheet("HiddenSheet")
    ws_hidden.sheet_state = "hidden"
    ws_hidden["A1"] = "Secret Adjustment"
    ws_hidden["B1"] = -50

    wb.create_sheet("EmptySheet")

    raw_buf = io.BytesIO()
    wb.save(raw_buf)
    raw_buf.seek(0)

    # Inject a cached value for B4 (<f>SUM(B2:B3)</f><v>1250.8</v>) while leaving C4 uncached.
    with zipfile.ZipFile(raw_buf, "r") as zin, zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(
                    b"<f>SUM(B2:B3)</f><v/>",
                    b"<f>SUM(B2:B3)</f><v>1250.8</v>",
                ).replace(
                    b"<f>SUM(B2:B3)</f><v></v>",
                    b"<f>SUM(B2:B3)</f><v>1250.8</v>",
                )
            zout.writestr(item, data)
    return path


def make_xlsx_sparse_million_rows(path: Path) -> Path:
    """Create an XLSX whose sheet claims A1:XFD1048576 and holds only 3 rows (1, 2, and 1,048,576)."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sparse"
    ws["A1"] = "RowOne"
    ws["B1"] = 10
    ws["A2"] = "RowTwo"
    ws["B2"] = 20
    raw_buf = io.BytesIO()
    wb.save(raw_buf)
    raw_buf.seek(0)

    with zipfile.ZipFile(raw_buf, "r") as zin, zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(
                    b'<dimension ref="A1:B2"/>',
                    b'<dimension ref="A1:XFD1048576"/>',
                ).replace(
                    b"</sheetData>",
                    b'<row r="1048576"><c r="A1048576" t="inlineStr"><is><t>RowLast</t></is></c>'
                    b'<c r="B1048576" t="n"><v>30</v></c></row></sheetData>',
                )
            zout.writestr(item, data)
    return path


def make_xlsx_rows(path: Path, sheet_name: str, row_count: int, col_count: int = 3) -> Path:
    """Create a write_only XLSX with row_count * col_count cells cleanly and quickly."""
    import openpyxl

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_name)
    for r in range(1, row_count + 1):
        ws.append([f"R{r}C{c}_item_value" if c == 1 else r * c for c in range(1, col_count + 1)])
    wb.save(path)
    return path


def make_pptx_rich(path: Path) -> Path:
    """Create a PPTX with titles, body text, grouped shapes, tables, pictures, empty slide, and speaker notes."""
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    # Slide 1: rich content
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "Quarterly Review"
    s1.placeholders[1].text = UNICODE_VIETNAMESE

    grp = s1.shapes.add_group_shape()
    tb1 = grp.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    tb1.text_frame.text = f"Grouped A: {UNICODE_COMBINING}"
    tb2 = grp.shapes.add_textbox(Inches(4), Inches(2), Inches(3), Inches(1))
    tb2.text_frame.text = "Grouped B: $500.00"
    grp.shapes.add_picture(io.BytesIO(make_tiny_png_bytes()), Inches(1), Inches(3), Inches(1), Inches(1))

    tbl_shape = s1.shapes.add_table(2, 2, Inches(1), Inches(4), Inches(6), Inches(1.5))
    tbl = tbl_shape.table
    tbl.cell(0, 0).text = "Metric"
    tbl.cell(0, 1).text = "Value"
    tbl.cell(1, 0).text = UNICODE_EMOJI
    tbl.cell(1, 1).text = "$9,900.00"

    s1.shapes.add_picture(io.BytesIO(make_tiny_png_bytes()), Inches(7), Inches(1), Inches(1), Inches(1))
    s1.notes_slide.notes_text_frame.text = "Presenter note: verify Q1 numbers"

    # Slide 2: completely blank slide
    prs.slides.add_slide(prs.slide_layouts[6])

    # Slide 3: closing slide with notes
    s3 = prs.slides.add_slide(prs.slide_layouts[5])
    s3.shapes.title.text = "Closing"
    s3.notes_slide.notes_text_frame.text = "Thank the audience"

    prs.save(path)
    return path
