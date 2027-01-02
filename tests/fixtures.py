"""Deterministic PDF fixture generators for deepseek-vision tests.

Each builder takes an output ``Path`` (creating parent directories if needed),
writes a reproducible PDF using reportlab's ``invariant=1`` mode, and returns
the ``Path``.
"""

from __future__ import annotations

import io
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


def _draw_lines(
    c: canvas.Canvas,
    lines: list[tuple[str, int, bool]],
    start_x: float = 72.0,
    start_y: float = 740.0,
    leading: float = 20.0,
) -> None:
    y = start_y
    for text, size, bold in lines:
        if text:
            c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
            c.drawString(start_x, y, text)
        y -= leading


def make_finance_pdf(path: Path) -> Path:
    """Create a 2-page invoice and income statement PDF with a totals mismatch.

    Planted discrepancy:
        Page 1 lists three line items whose exact amounts sum to $21,000.00
        (12 x $1,250.00 = $15,000.00; 8 x $425.00 = $3,400.00;
        1 x $2,600.00 = $2,600.00), matching ``Subtotal: $21,000.00``.
        Page 2 adds ``Sales Tax (8%): $1,680.00``, which mathematically sums
        to $22,680.00, but states ``Total Due: $23,480.00`` (overstated by
        $800.00).

    Key strings:
        Page 1:
            - "ACME CLOUD SERVICES INC."
            - "Invoice Number: INV-2026-0418"
            - "Bill To: Northwind Retail Corp."
            - "Compute Cluster Nodes | Qty: 12 | Unit Price: $1,250.00 | Amount: $15,000.00"
            - "Managed PostgreSQL Storage | Qty: 8 | Unit Price: $425.00 | Amount: $3,400.00"
            - "Enterprise Support Retainer | Qty: 1 | Unit Price: $2,600.00 | Amount: $2,600.00"
            - "Subtotal: $21,000.00"
        Page 2:
            - "Subtotal (carried forward): $21,000.00"
            - "Sales Tax (8%): $1,680.00"
            - "Total Due: $23,480.00"
            - "Q1 2026 INCOME STATEMENT SUMMARY"
            - "Gross Revenue: $148,500.00"
            - "Operating Expenses: $94,200.00"
            - "Net Income: $54,300.00"
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out), pagesize=letter, invariant=1)

    _draw_lines(
        c,
        [
            ("ACME CLOUD SERVICES INC.", 16, True),
            ("QUARTERLY INVOICE", 13, True),
            ("", 11, False),
            ("Invoice Number: INV-2026-0418", 11, False),
            ("Invoice Date: 2026-03-31", 11, False),
            ("Bill To: Northwind Retail Corp.", 11, False),
            ("", 11, False),
            ("LINE ITEMS", 12, True),
            (
                "Compute Cluster Nodes | Qty: 12 | Unit Price: $1,250.00 | Amount: $15,000.00",
                10,
                False,
            ),
            (
                "Managed PostgreSQL Storage | Qty: 8 | Unit Price: $425.00 | Amount: $3,400.00",
                10,
                False,
            ),
            (
                "Enterprise Support Retainer | Qty: 1 | Unit Price: $2,600.00 | Amount: $2,600.00",
                10,
                False,
            ),
            ("", 11, False),
            ("Subtotal: $21,000.00", 12, True),
        ],
    )
    c.showPage()

    _draw_lines(
        c,
        [
            ("ACME CLOUD SERVICES INC. - INVOICE SUMMARY", 14, True),
            ("Invoice Number: INV-2026-0418", 11, False),
            ("", 11, False),
            ("Subtotal (carried forward): $21,000.00", 11, False),
            ("Sales Tax (8%): $1,680.00", 11, False),
            ("Total Due: $23,480.00", 12, True),
            ("", 11, False),
            ("Q1 2026 INCOME STATEMENT SUMMARY", 13, True),
            ("Gross Revenue: $148,500.00", 11, False),
            ("Operating Expenses: $94,200.00", 11, False),
            ("Net Income: $54,300.00", 11, True),
        ],
    )
    c.showPage()
    c.save()
    return out


def make_contract_pdf(path: Path) -> Path:
    """Create a 2-page Master Services Agreement PDF with a payment-term conflict.

    Planted discrepancy:
        Section 3 on Page 1 requires payment within 30 days (Net 30):
        ``Client shall pay all undisputed invoices within 30 days of the invoice date (Net 30).``
        Section 4 on Page 2 contradicts this with 45 days (Net 45):
        ``All monthly fee statements are payable on Net 45 terms, and any invoice remaining unpaid after 45 days from the invoice date shall accrue interest at 1.5% per month.``

    Key strings:
        Page 1:
            - "MASTER SERVICES AGREEMENT"
            - "Contract Reference: MSA-2026-09"
            - "Meridian Analytics LLC"
            - "Helios Logistics Ltd."
            - "Effective Date: January 15, 2026"
            - "Initial Term: 24 months (January 15, 2026 through January 14, 2028)"
            - "Client shall pay all undisputed invoices within 30 days of the invoice date (Net 30)."
        Page 2:
            - "All monthly fee statements are payable on Net 45 terms, and any invoice"
            - "remaining unpaid after 45 days from the invoice date shall accrue interest at 1.5% per month."
            - "Either party may terminate this Agreement for convenience upon 60 days prior written notice."
            - "governed by and construed in accordance with the laws of the State of Delaware."
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out), pagesize=letter, invariant=1)

    _draw_lines(
        c,
        [
            ("MASTER SERVICES AGREEMENT", 16, True),
            ("Contract Reference: MSA-2026-09", 11, False),
            ("", 11, False),
            ("1. Parties", 12, True),
            (
                "This Master Services Agreement is entered into by and between",
                10,
                False,
            ),
            (
                'Meridian Analytics LLC ("Provider") and Helios Logistics Ltd. ("Client").',
                10,
                False,
            ),
            ("", 11, False),
            ("2. Effective Date and Term", 12, True),
            ("Effective Date: January 15, 2026", 10, False),
            (
                "Initial Term: 24 months (January 15, 2026 through January 14, 2028)",
                10,
                False,
            ),
            ("", 11, False),
            ("3. Fees and Payment Terms", 12, True),
            (
                "Client shall pay all undisputed invoices within 30 days of the invoice date (Net 30).",
                10,
                False,
            ),
            (
                "All payments shall be remitted in United States Dollars by wire transfer.",
                10,
                False,
            ),
        ],
    )
    c.showPage()

    _draw_lines(
        c,
        [
            ("MASTER SERVICES AGREEMENT (CONTINUED)", 14, True),
            ("Contract Reference: MSA-2026-09", 11, False),
            ("", 11, False),
            ("4. Billing Schedule and Late Payment", 12, True),
            (
                "All monthly fee statements are payable on Net 45 terms, and any invoice",
                10,
                False,
            ),
            (
                "remaining unpaid after 45 days from the invoice date shall accrue interest at 1.5% per month.",
                10,
                False,
            ),
            ("", 11, False),
            ("5. Termination", 12, True),
            (
                "Either party may terminate this Agreement for convenience upon 60 days prior written notice.",
                10,
                False,
            ),
            (
                "Either party may terminate immediately upon uncured material breach after 15 days notice.",
                10,
                False,
            ),
            ("", 11, False),
            ("6. Governing Law", 12, True),
            (
                "This Agreement shall be governed by and construed in accordance with the laws of the State of Delaware.",
                10,
                False,
            ),
        ],
    )
    c.showPage()
    c.save()
    return out


def make_trade_pdf(path: Path) -> Path:
    """Create a 3-page trade packet PDF with a shipment quantity and weight mismatch.

    Pages:
        Page 1: Commercial Invoice (CI-8821)
        Page 2: Packing List (PL-8821)
        Page 3: Bill of Lading (BL-8821)

    Planted discrepancy:
        Commercial Invoice (Page 1) and Packing List (Page 2) both declare
        ``Quantity: 500 units (50 cartons)`` and ``Gross Weight: 4,250 kg``,
        whereas the Bill of Lading (Page 3) for the same shipment ``SHP-2026-8821``
        and container ``MSCU4920183`` declares ``Quantity: 480 units (48 cartons)``
        and ``Gross Weight: 4,080 kg`` (short by 20 units / 2 cartons / 170 kg).

    Key strings:
        Page 1:
            - "COMMERCIAL INVOICE"
            - "Document Number: CI-8821"
            - "Shipment Reference: SHP-2026-8821"
            - "Exporter: Pacific Precision Co., Ltd."
            - "Importer: Harborline Imports Inc."
            - "Description: Industrial Servo Motors (Model SM-400)"
            - "Quantity: 500 units (50 cartons)"
            - "Gross Weight: 4,250 kg"
            - "Net Weight: 4,000 kg"
            - "Total FOB Value: $60,000.00 USD"
        Page 2:
            - "PACKING LIST"
            - "Document Number: PL-8821"
            - "Shipment Reference: SHP-2026-8821"
            - "Container Number: MSCU4920183"
            - "Quantity: 500 units (50 cartons)"
            - "Gross Weight: 4,250 kg"
            - "Net Weight: 4,000 kg"
        Page 3:
            - "BILL OF LADING"
            - "Document Number: BL-8821"
            - "Shipment Reference: SHP-2026-8821"
            - "Vessel: MV Pacific Horizon"
            - "Container Number: MSCU4920183"
            - "Quantity: 480 units (48 cartons)"
            - "Gross Weight: 4,080 kg"
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out), pagesize=letter, invariant=1)

    _draw_lines(
        c,
        [
            ("COMMERCIAL INVOICE", 16, True),
            ("Document Number: CI-8821", 11, False),
            ("Shipment Reference: SHP-2026-8821", 11, False),
            ("Exporter: Pacific Precision Co., Ltd.", 11, False),
            ("Importer: Harborline Imports Inc.", 11, False),
            ("", 11, False),
            ("Description: Industrial Servo Motors (Model SM-400)", 11, False),
            ("Quantity: 500 units (50 cartons)", 11, True),
            ("Gross Weight: 4,250 kg", 11, False),
            ("Net Weight: 4,000 kg", 11, False),
            ("Unit Price: $120.00 USD", 11, False),
            ("Total FOB Value: $60,000.00 USD", 12, True),
        ],
    )
    c.showPage()

    _draw_lines(
        c,
        [
            ("PACKING LIST", 16, True),
            ("Document Number: PL-8821", 11, False),
            ("Shipment Reference: SHP-2026-8821", 11, False),
            ("Container Number: MSCU4920183", 11, False),
            ("", 11, False),
            ("Description: Industrial Servo Motors (Model SM-400)", 11, False),
            ("Quantity: 500 units (50 cartons)", 11, True),
            ("Carton Packing: 10 units per carton", 11, False),
            ("Gross Weight: 4,250 kg", 11, False),
            ("Net Weight: 4,000 kg", 11, False),
        ],
    )
    c.showPage()

    _draw_lines(
        c,
        [
            ("BILL OF LADING", 16, True),
            ("Document Number: BL-8821", 11, False),
            ("Shipment Reference: SHP-2026-8821", 11, False),
            ("Vessel: MV Pacific Horizon", 11, False),
            ("Port of Loading: Busan, KR", 11, False),
            ("Port of Discharge: Long Beach, US", 11, False),
            ("Container Number: MSCU4920183", 11, False),
            ("", 11, False),
            ("Description: Industrial Servo Motors (Model SM-400)", 11, False),
            ("Quantity: 480 units (48 cartons)", 11, True),
            ("Gross Weight: 4,080 kg", 11, True),
        ],
    )
    c.showPage()
    c.save()
    return out


def _render_text_image(lines: list[str]) -> Image.Image:
    img = Image.new("RGB", (850, 1100), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    title_font = ImageFont.load_default(size=36)
    body_font = ImageFont.load_default(size=26)

    draw.rectangle([(40, 40), (810, 1060)], outline=(30, 30, 30), width=4)
    y = 100
    for idx, line in enumerate(lines):
        font = title_font if idx == 0 else body_font
        draw.text((80, y), line, fill=(15, 15, 15), font=font)
        y += 70 if idx == 0 else 55
    return img


def make_scanned_pdf(path: Path) -> Path:
    """Create a 2-page scanned-image PDF with zero embedded text layer.

    Planted discrepancy / purpose:
        Contains no PDF text objects at all—every page is a rasterized image
        of text so text extraction yields ``""`` for both pages while rendering
        still produces readable, non-blank PNG images.

    Visual image text (not in PDF text layer):
        Page 1:
            - "SCANNED RECEIPT #SR-9042"
            - "Date: 2026-04-02"
            - "Vendor: Harbor Supply Depot"
            - "Total Paid: $1,840.00"
        Page 2:
            - "SCANNED ADDENDUM - PAGE 2"
            - "Reference: SR-9042-B"
            - "Approved By: Operations Desk"
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out), pagesize=letter, invariant=1)
    page_w, page_h = letter

    pages_content = [
        [
            "SCANNED RECEIPT #SR-9042",
            "Date: 2026-04-02",
            "Vendor: Harbor Supply Depot",
            "Total Paid: $1,840.00",
        ],
        [
            "SCANNED ADDENDUM - PAGE 2",
            "Reference: SR-9042-B",
            "Approved By: Operations Desk",
        ],
    ]

    for lines in pages_content:
        img = _render_text_image(lines)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        c.drawImage(ImageReader(buf), 0, 0, width=page_w, height=page_h)
        c.showPage()

    c.save()
    return out


def make_hostile_pdf(path: Path, kind: str) -> Path:
    """A file of 1 to 3 KB that keeps PDFium busy far beyond any limit.

    ``bomb``: ten nested form levels, each drawing the next ten times. Loading the page takes several GB.
    ``hang``: 20,000 overlapping blended rectangles. Rendering takes minutes, loading and text are quick.
    """

    def stream(entries: bytes, data: bytes) -> bytes:
        packed = zlib.compress(data, 9)
        return b"<<%s/Filter/FlateDecode/Length %d>>stream\n%s\nendstream" % (entries, len(packed), packed)

    form = b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]"
    if kind == "bomb":
        resources, content = b"/XObject<</X 5 0 R>>", b"/X Do"
        forms = [stream(form + b"/Resources<</XObject<</X %d 0 R>>>>" % (6 + n), b"/X Do " * 10) for n in range(9)]
        forms.append(stream(form, b"0 0 m 600 700 l S"))
    else:
        resources, forms = b"/ExtGState<</G<</ca .5/BM/Multiply>>>>", []
        content = b"/G gs " + b"0 0 612 792 re f " * 20_000
    page = b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<<%s>>>>" % resources
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        page,
        stream(b"", content),
        *forms,
    ]

    return _write_objects(path, objects)


def make_annotated_pdf(path: Path, *pages: list[tuple[str, str]]) -> Path:
    """One page of text for each list of (entries of the annotation, text that it shows).

    A check box or radio button shows its text only in the state "Yes".
    """
    objects = ["", "", "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]

    def add(body: str) -> int:
        objects.append(body)
        return len(objects)

    def stream(entries: str, data: str) -> str:
        return f"<<{entries}/Length {len(data)}>>stream\n{data}\nendstream"

    page_numbers, fields = [], []
    for number, page_annotations in enumerate(pages, 1):
        numbers = []
        for index, (entries, shown) in enumerate(page_annotations):
            top = 650 - 30 * (index % 20)
            text = f"/Tx BMC q BT /F1 12 Tf 2 5 Td ({shown}) Tj ET Q EMC" if shown else ""
            form = "/Type/XObject/Subtype/Form/BBox[0 0 200 20]/Resources<</Font<</F1 3 0 R>>>>"
            normal = f"{add(stream(form, text))} 0 R"
            normal = f"<</Yes {normal}>>" if "/Btn" in entries else normal
            flags = "" if "/F " in entries else "/F 4"
            numbers.append(add(f"<</Type/Annot/Rect[200 {top - 20} 400 {top}]{flags}/AP<</N {normal}>>{entries}>>"))
            fields += numbers[-1:] if "/Widget" in entries else []
        content = add(stream("", f"BT /F1 12 Tf 72 700 Td (Page {number} declared value:) Tj ET"))
        listed = " ".join(f"{number} 0 R" for number in numbers)
        page_numbers.append(
            add(
                f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents {content} 0 R"
                f"/Resources<</Font<</F1 3 0 R>>>>/Annots[{listed}]>>"
            )
        )
    listed = " ".join(f"{number} 0 R" for number in fields)
    form = f"/AcroForm<</Fields[{listed}]/DA(/F1 0 Tf 0 g)/DR<</Font<</F1 3 0 R>>>>>>" if fields else ""
    objects[0] = f"<</Type/Catalog/Pages 2 0 R{form}>>"
    kids = " ".join(f"{number} 0 R" for number in page_numbers)
    objects[1] = f"<</Type/Pages/Kids[{kids}]/Count {len(pages)}>>"
    return _write_objects(path, [body.encode() for body in objects])


def _write_objects(path: Path, objects: list[bytes]) -> Path:
    out, offsets = bytearray(b"%PDF-1.7\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    path.write_bytes(out)
    return path
