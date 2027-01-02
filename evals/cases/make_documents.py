"""Generate deterministic synthetic binary documents (PDF, DOCX, XLSX) for evals/cases/.

Run from the repository root:
    uv run python evals/cases/make_documents.py

Running this script multiple times produces byte-identical files by using
ReportLab's invariant mode, fixed OOXML core document timestamps, and
normalized ZIP metadata.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import zipfile
from pathlib import Path

import docx
import openpyxl
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

CASES_DIR = Path(__file__).resolve().parent
FIXED_DT = dt.datetime(2026, 1, 1, 0, 0, 0)
FIXED_ISO = b"2026-01-01T00:00:00Z"
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_CORE_TS_RE = re.compile(rb"(<dcterms:(?:created|modified)\b[^>]*>)[^<]+(</dcterms:(?:created|modified)>)")


def _write_deterministic_zip(
    raw_bytes: bytes,
    dest: Path,
    replacements: dict[str, list[tuple[bytes, bytes]]] | None = None,
) -> None:
    """Repack an OOXML zip with sorted entries and fixed timestamps so output is byte-identical."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin:
        names = sorted(zin.namelist())
        entries: list[tuple[str, bytes]] = []
        for name in names:
            data = zin.read(name)
            if name == "docProps/core.xml":
                data = _CORE_TS_RE.sub(rb"\g<1>" + FIXED_ISO + rb"\g<2>", data)
            if replacements and name in replacements:
                for old, new in replacements[name]:
                    assert old in data, f"Expected bytes {old!r} not found in {name}"
                    data = data.replace(old, new, 1)
            entries.append((name, data))

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in entries:
            info = zipfile.ZipInfo(filename=name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            zout.writestr(info, data)


def _draw_lines(
    c: canvas.Canvas,
    lines: list[tuple[str, int, bool]],
    start_x: float = 72.0,
    start_y: float = 740.0,
    leading: float = 18.0,
) -> None:
    y = start_y
    for text, size, bold in lines:
        if text:
            c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
            c.drawString(start_x, y, text)
        y -= leading


def make_finance_accounting_negatives(path: Path) -> None:
    """Case 1: PDF with accounting parentheses, minus signs, credit notes, and totals."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setAuthor("deepseek-vision")
    c.setTitle("Q4 2026 Statement of Account")
    _draw_lines(
        c,
        [
            ("ALDERBROOK COMPONENTS LTD.", 15, True),
            ("QUARTERLY STATEMENT OF ACCOUNT - Q4 2026", 12, True),
            ("", 10, False),
            ("Account Reference: ACC-2026-Q4-019", 10, False),
            ("Statement Date: 2026-12-31", 10, False),
            ("", 10, False),
            ("RECEIVABLES RECONCILIATION", 11, True),
            ("Gross Sales Revenue: $12,400.00", 10, False),
            ("Returns and Allowances: ($1,250.00)", 10, False),
            ("Volume Rebate Adjustment: -$420.50", 10, False),
            ("Credit Note CN-2026-19 (damaged shipment): ($329.50)", 10, False),
            ("Net Receivable Balance: $10,400.00", 11, True),
            ("", 10, False),
            ("SERVICE FEE SUMMARY", 11, True),
            ("Service Fee Income: $5,000.00", 10, False),
            ("Credit Note CN-2026-22 (billing correction): -$600.00", 10, False),
            ("Net Service Income: $4,600.00", 11, True),
        ],
    )
    c.showPage()
    c.save()


def make_finance_periods_units(path: Path) -> None:
    """Case 3: XLSX with two sheets, two periods (FY 2025, FY 2026), and two units."""
    wb = openpyxl.Workbook()
    wb.properties.creator = "deepseek-vision"
    wb.properties.lastModifiedBy = "deepseek-vision"
    wb.properties.created = FIXED_DT
    wb.properties.modified = FIXED_DT

    ws1 = wb.active
    ws1.title = "Consolidated USD"
    ws1["A1"] = "Consolidated Revenue Summary (in millions of USD, except per-share data)"
    ws1["A2"] = "Line Item"
    ws1["B2"] = "FY 2025"
    ws1["C2"] = "FY 2026"

    ws1["A3"] = "Product Revenue"
    ws1["B3"] = 124.5
    ws1["C3"] = 142.8
    ws1["A4"] = "Service Revenue"
    ws1["B4"] = 35.5
    ws1["C4"] = 47.2
    ws1["A5"] = "Total Revenue"
    ws1["B5"] = "=SUM(B3:B4)"
    ws1["C5"] = "=SUM(C3:C4)"
    ws1["A6"] = "Earnings Per Share"
    ws1["B6"] = 2.15
    ws1["C6"] = 2.6

    for ref in ("B3", "C3", "B4", "C4", "B5", "C5"):
        ws1[ref].number_format = "$#,##0.0"
    for ref in ("B6", "C6"):
        ws1[ref].number_format = "$#,##0.00"

    ws2 = wb.create_sheet("Vietnam Sub VND")
    ws2["A1"] = "Báo cáo doanh thu công ty con (Đơn vị: triệu đồng)"
    ws2["A2"] = "Chỉ tiêu"
    ws2["B2"] = "FY 2025"
    ws2["C2"] = "FY 2026"
    ws2["A3"] = "Doanh thu bán hàng"
    ws2["B3"] = 18500
    ws2["C3"] = 22400
    ws2["A4"] = "Doanh thu dịch vụ"
    ws2["B4"] = 4200
    ws2["C4"] = 5100
    ws2["A5"] = "Tổng doanh thu"
    ws2["B5"] = "=SUM(B3:B4)"
    ws2["C5"] = "=SUM(C3:C4)"

    for ref in ("B3", "C3", "B4", "C4", "B5", "C5"):
        ws2[ref].number_format = "#,##0"

    buf = io.BytesIO()
    wb.save(buf)

    replacements = {
        "xl/worksheets/sheet1.xml": [
            (b"<f>SUM(B3:B4)</f><v></v>", b"<f>SUM(B3:B4)</f><v>160</v>"),
            (b"<f>SUM(C3:C4)</f><v></v>", b"<f>SUM(C3:C4)</f><v>190</v>"),
        ],
        "xl/worksheets/sheet2.xml": [
            (b"<f>SUM(B3:B4)</f><v></v>", b"<f>SUM(B3:B4)</f><v>22700</v>"),
            (b"<f>SUM(C3:C4)</f><v></v>", b"<f>SUM(C3:C4)</f><v>27500</v>"),
        ],
    }
    _write_deterministic_zip(buf.getvalue(), path, replacements)


def make_contract_exceptions(path: Path) -> None:
    """Case 4: DOCX agreement with obligations, exceptions, qualifications, and a schedule table."""
    doc = docx.Document()
    doc.core_properties.author = "deepseek-vision"
    doc.core_properties.last_modified_by = "deepseek-vision"
    doc.core_properties.created = FIXED_DT
    doc.core_properties.modified = FIXED_DT

    doc.add_heading("Software Maintenance Agreement", level=1)
    doc.add_paragraph(
        'This Software Maintenance Agreement is made between Cedar Peak Software Ltd. ("Vendor") '
        'and Harborline Freight Corp. ("Customer"), effective March 1, 2026.'
    )

    doc.add_heading("1. Service Availability", level=2)
    doc.add_paragraph(
        "Vendor shall maintain 99.9% monthly uptime for the Production Environment, except during "
        "scheduled maintenance windows announced at least 72 hours in advance and excluding outages "
        "caused by Customer's third-party network providers."
    )

    doc.add_heading("2. Data Retention and Deletion", level=2)
    doc.add_paragraph(
        "Upon termination, Vendor shall delete all Customer Data within 30 days, unless retention "
        "is required by applicable law or necessary to resolve an active billing dispute."
    )

    doc.add_heading("3. Liability Cap", level=2)
    doc.add_paragraph(
        "Neither party's aggregate liability under this Agreement shall exceed the fees paid in "
        "the preceding 12 months, provided that this limitation shall not apply to indemnification "
        "obligations, breaches of confidentiality, or gross negligence."
    )

    doc.add_heading("4. Service Credits Schedule", level=2)
    table = doc.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "Monthly Uptime"
    table.cell(0, 1).text = "Service Credit"
    table.cell(1, 0).text = "99.0% to 99.89%"
    table.cell(1, 1).text = "10% of monthly fee, subject to written claim within 15 days"
    table.cell(2, 0).text = "Below 99.0%"
    table.cell(2, 1).text = "20% of monthly fee, not to exceed 25% of monthly fees in any quarter"

    buf = io.BytesIO()
    doc.save(buf)
    _write_deterministic_zip(buf.getvalue(), path)


def make_contract_conditional_obligations(path: Path) -> None:
    """Case 5: 2-page PDF with conditional payment-shifting clauses and two conflicting payment clauses."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setAuthor("deepseek-vision")
    c.setTitle("Equipment Supply Agreement")

    _draw_lines(
        c,
        [
            ("EQUIPMENT SUPPLY AGREEMENT", 15, True),
            ("Reference: ESA-2026-441", 10, False),
            ('Parties: Kestrel Machinery Co. ("Supplier") and Redstone Mills Inc. ("Buyer")', 10, False),
            ("", 10, False),
            ("1. Freight and Customs Costs", 12, True),
            ("Supplier shall bear all ocean freight and export clearance costs under CIF Rotterdam terms;", 10, False),
            ("however, if Buyer requests air freight or expedited delivery, Buyer shall bear the", 10, False),
            ("incremental transport charges and any resulting import surcharges.", 10, False),
            ("", 10, False),
            ("2. Acceptance Testing", 12, True),
            ("Acceptance testing shall be conducted at Supplier's expense, except that if the Equipment", 10, False),
            ("fails re-inspection due to improper site preparation by Buyer, Buyer shall reimburse", 10, False),
            ("Supplier's travel and testing fees up to $8,500.00.", 10, False),
            ("", 10, False),
            ("3. Payment Terms", 12, True),
            ("Buyer shall pay all undisputed invoices within 30 days of delivery (Net 30).", 10, False),
        ],
    )
    c.showPage()

    _draw_lines(
        c,
        [
            ("EQUIPMENT SUPPLY AGREEMENT (CONTINUED)", 13, True),
            ("Reference: ESA-2026-441", 10, False),
            ("", 10, False),
            ("4. Settlement and Late Payment", 12, True),
            ("All invoices for Equipment deliveries are due within 15 days of shipment date (Net 15),", 10, False),
            ("and overdue balances shall accrue interest at 1.5% per month.", 10, False),
            ("", 10, False),
            ("5. Warranty", 12, True),
            ("Supplier warrants the Equipment against defects for 18 months from commissioning.", 10, False),
        ],
    )
    c.showPage()
    c.save()


def make_contract_negation_near_quote(path: Path) -> None:
    """Case 6: DOCX NDA where a quote drops a 'not' directly before it."""
    doc = docx.Document()
    doc.core_properties.author = "deepseek-vision"
    doc.core_properties.last_modified_by = "deepseek-vision"
    doc.core_properties.created = FIXED_DT
    doc.core_properties.modified = FIXED_DT

    doc.add_paragraph(
        "The Receiving Party shall not disclose Confidential Information to any third party "
        "without the prior written consent of the Disclosing Party."
    )
    doc.add_paragraph(
        "The Receiving Party shall return or destroy all copies of Confidential Information "
        "within 15 business days of written request."
    )

    buf = io.BytesIO()
    doc.save(buf)
    _write_deterministic_zip(buf.getvalue(), path)


def make_trade_missing_unit_price(path: Path) -> None:
    """Case 9: PDF commercial invoice with a missing unit price and an ambiguous dot-thousands quantity."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setAuthor("deepseek-vision")
    c.setTitle("Commercial Invoice CI-2026-708")

    _draw_lines(
        c,
        [
            ("PACIFIC VALVE & FITTING EXPORT CO.", 15, True),
            ("COMMERCIAL INVOICE", 12, True),
            ("Invoice No: CI-2026-708 | Date: 2026-08-14 | Incoterms: FOB Hai Phong", 10, False),
            ("", 10, False),
            ("LINE ITEMS", 11, True),
            ("1. Hydraulic Hose 12mm | Qty: 20 pcs | Unit Price: $18.50 | Amount: $370.00", 10, False),
            ("2. Custom Manifold Assembly | Qty: 5 pcs | Unit Price: TBD | Amount: $950.00", 10, False),
            ("3. Brass Compression Nut | Qty: 1.500 pcs | Unit Price: $0.40 | Amount: $600.00", 10, False),
            ("", 10, False),
            ("Invoice Total: $1,920.00", 12, True),
        ],
    )
    c.showPage()
    c.save()


def make_layout_two_column(path: Path) -> None:
    """Case 10: Two-column PDF whose rows are emitted across columns at shared y-coordinates."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setAuthor("deepseek-vision")
    c.setTitle("Q3 2026 Treasury Briefing")

    c.setFont("Helvetica-Bold", 15)
    c.drawString(54, 745, "QUARTERLY TREASURY BRIEFING - Q3 2026")
    c.setFont("Helvetica", 10)
    c.drawString(54, 726, "Prepared by Northbridge Treasury Group")

    left_x = 54
    right_x = 324
    rows = [
        ("1. Credit Exposure", "2. Liquidity Buffer", True),
        ("Total unsecured counterparty limit", "Cash and overnight treasury bills", False),
        ("remains capped at $18,500,000 across", "totaled $42,300,000 at quarter end,", False),
        ("all regional banking partners.", "exceeding the $30,000,000 floor.", False),
        ("No borrower exceeded 12% of equity.", "Undrawn credit facility: $15,000,000.", False),
    ]
    y = 695
    for left_text, right_text, bold in rows:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 11 if bold else 10)
        c.drawString(left_x, y, left_text)
        c.drawString(right_x, y, right_text)
        y -= 18

    c.showPage()
    c.save()


def make_layout_table_order(path: Path) -> None:
    """Case 11: PDF table with drawn gridlines and empty interior cells to test reading order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setAuthor("deepseek-vision")
    c.setTitle("Project Milestone Schedule")

    c.setFont("Helvetica-Bold", 14)
    c.drawString(54, 745, "PROJECT MILESTONE ALLOCATION SCHEDULE")

    col_xs = [54, 210, 320, 430, 558]
    rows = [
        ["Milestone", "Q1 Allocation", "Q2 Allocation", "Status"],
        ["Design Freeze", "$40,000", "", "Completed"],
        ["Tooling Setup", "", "$65,000", "Pending"],
        ["Pilot Run", "$15,000", "$25,000", ""],
        ["Total", "$55,000", "$90,000", "Approved"],
    ]
    top_y = 710
    row_h = 26

    # Draw grid lines
    c.setLineWidth(0.5)
    for r in range(len(rows) + 1):
        y = top_y - r * row_h
        c.line(col_xs[0], y, col_xs[-1], y)
    for x in col_xs:
        c.line(x, top_y, x, top_y - len(rows) * row_h)

    # Draw cell text row by row, left to right
    for r_idx, row in enumerate(rows):
        is_header_or_total = r_idx in (0, len(rows) - 1)
        c.setFont("Helvetica-Bold" if is_header_or_total else "Helvetica", 10)
        text_y = top_y - r_idx * row_h - 17
        for c_idx, cell_text in enumerate(row):
            if cell_text:
                c.drawString(col_xs[c_idx] + 6, text_y, cell_text)

    c.showPage()
    c.save()


def main() -> None:
    builders = [
        (CASES_DIR / "finance-accounting-negatives" / "statement.pdf", make_finance_accounting_negatives),
        (CASES_DIR / "finance-periods-units" / "financials.xlsx", make_finance_periods_units),
        (CASES_DIR / "contract-exceptions" / "agreement.docx", make_contract_exceptions),
        (CASES_DIR / "contract-conditional-obligations" / "supply_contract.pdf", make_contract_conditional_obligations),
        (CASES_DIR / "contract-negation-near-quote" / "nda.docx", make_contract_negation_near_quote),
        (CASES_DIR / "trade-missing-unit-price" / "commercial_invoice.pdf", make_trade_missing_unit_price),
        (CASES_DIR / "layout-two-column" / "briefing.pdf", make_layout_two_column),
        (CASES_DIR / "layout-table-order" / "schedule.pdf", make_layout_table_order),
    ]
    for path, builder in builders:
        builder(path)


if __name__ == "__main__":
    main()
