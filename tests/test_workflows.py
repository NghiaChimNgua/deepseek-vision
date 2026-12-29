"""End-to-end MCP workflow tests across local files, websites, and all eight supported formats.

Drives the real MCP server through ``mcp.Client``; only DeepSeek's HTTP answer is mocked.
Web fixtures run exclusively on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import docx
import fixtures
import httpx2
import office_fixtures
import openpyxl
import pytest
import site_fixture
from mcp import Client
from pptx import Presentation

from deepseek_vision import deepseek, extract, server

pytestmark = pytest.mark.anyio

SOURCE_ID_RE = re.compile(r"^src_[0-9a-f]{12}$")
ALL_FORMATS = ("pdf", "docx", "xlsx", "pptx", "html", "csv", "md", "txt")


# --- Helpers -----------------------------------------------------------------


def text_of(result: Any) -> str:
    return "\n".join(block.text for block in result.content if block.type == "text")


def structured_of(result: Any) -> dict[str, Any]:
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(text_of(result))


def cite(value: str, quote: str, page: int) -> dict[str, Any]:
    return {"value": value, "page": page, "quote": quote}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalized_parts(data: dict[str, Any]) -> dict[int, str]:
    raw = data.get("parts") or {}
    return {int(k): str(v) for k, v in raw.items()}


def collect_locations(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Return location entries from a verified field/evidence item or verify_quotes result."""
    raw = item.get("locations")
    if raw is None and "matches" in item:
        collected: list[Any] = []
        for match in item["matches"]:
            collected.extend(match.get("locations") or [])
        raw = collected
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            out.append({"location": entry})
        elif isinstance(entry, dict):
            detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else {}
            merged = dict(detail) | dict(entry)
            out.append(merged)
    return out


def has_untrusted_boundary(text: str) -> bool:
    """True when read_source output clearly demarcates document text as untrusted data."""
    lower = text.lower()
    return any(
        marker in lower
        for marker in (
            "untrusted",
            "treat as data",
            "data, not instructions",
            "not instructions",
        )
    )


async def call(name: str, **arguments: Any) -> Any:
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


def make_site(pages: dict[str, Any]) -> site_fixture.Site:
    """Create a ``site_fixture.Site`` with custom ``pages`` and permissive robots.txt."""
    site = site_fixture.Site()
    site.robots = b"User-agent: *\nAllow: /\n"
    site.pages = dict(pages)
    return site


# --- Synthetic document builders ---------------------------------------------


def _inject_xlsx_cached_values(path: Path, cached: dict[tuple[str, str], str]) -> None:
    """Write Excel-style cached <v> values into formula cells so data_only reads match real Excel."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ET.register_namespace("", ns)
    with zipfile.ZipFile(path, "r") as zin:
        entries = {name: zin.read(name) for name in zin.namelist()}

    wb_xml = ET.fromstring(entries["xl/workbook.xml"])
    rels_xml = ET.fromstring(entries["xl/_rels/workbook.xml.rels"])
    rid_to_target = {
        rel.attrib["Id"]: rel.attrib["Target"].lstrip("/")
        for rel in rels_xml
        if "Id" in rel.attrib and "Target" in rel.attrib
    }
    sheet_paths: dict[str, str] = {}
    for sheet in wb_xml.findall(f".//{{{ns}}}sheet"):
        rid = sheet.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        if rid and rid in rid_to_target:
            target = rid_to_target[rid]
            sheet_paths[sheet.attrib["name"]] = target if target.startswith("xl/") else f"xl/{target}"

    by_sheet: dict[str, dict[str, str]] = {}
    for (sheet_name, cell_ref), val in cached.items():
        by_sheet.setdefault(sheet_name, {})[cell_ref] = val

    for sheet_name, cell_map in by_sheet.items():
        xml_path = sheet_paths[sheet_name]
        root = ET.fromstring(entries[xml_path])
        for cell in root.findall(f".//{{{ns}}}c"):
            ref = cell.attrib.get("r")
            if ref in cell_map:
                v_elem = cell.find(f"{{{ns}}}v")
                if v_elem is None:
                    v_elem = ET.SubElement(cell, f"{{{ns}}}v")
                v_elem.text = cell_map[ref]
        entries[xml_path] = ET.tostring(root, encoding="utf-8", xml_declaration=True)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in entries.items():
            zout.writestr(name, data)


def make_financial_xlsx(path: Path) -> Path:
    """Create a 2-sheet financial workbook with formulas, currency formats, and a planted total error.

    Sheet 1 ("Q1 Revenue"):
        B2=15000, B3=3400, B4=2600, B5=SUM(B2:B4) cached 21000 ($#,##0.00).
    Sheet 2 ("Summary"):
        B2=21000 (Subtotal), B3=1680 (Sales Tax 8%), B4=SUM(B2:B3) with planted wrong cached 23480
        (true sum is 22680; overstated by 800).
    Sheet 3 ("Notes"): hidden sheet with an audit note.
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()

    ws1 = wb.active
    ws1.title = "Q1 Revenue"
    ws1.append(["Line Item", "Amount"])
    ws1.append(["Compute Cluster Nodes", 15000])
    ws1.append(["Managed PostgreSQL Storage", 3400])
    ws1.append(["Enterprise Support Retainer", 2600])
    ws1.append(["Subtotal", "=SUM(B2:B4)"])
    for row in range(2, 6):
        ws1[f"B{row}"].number_format = "$#,##0.00"

    ws2 = wb.create_sheet("Summary")
    ws2.append(["Metric", "USD"])
    ws2.append(["Subtotal Carried Forward", 21000])
    ws2.append(["Sales Tax (8%)", 1680])
    ws2.append(["Total Due", "=SUM(B2:B3)"])
    for row in range(2, 5):
        ws2[f"B{row}"].number_format = "$#,##0.00"

    ws3 = wb.create_sheet("Hidden Audit")
    ws3.sheet_state = "hidden"
    ws3.append(["Audit Note", "Q1 figures pending final sign-off"])

    wb.save(out)
    _inject_xlsx_cached_values(
        out,
        {
            ("Q1 Revenue", "B5"): "21000",
            ("Summary", "B4"): "23480",  # planted wrong cached total
        },
    )
    return out


def make_sample_docx(path: Path) -> Path:
    """Create a DOCX with headings, paragraphs, and a table."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = docx.Document()
    doc.add_heading("Meridian Quarterly Memo", level=1)
    doc.add_paragraph("Contract Reference: MEMO-2026-Q1. Governing law is the State of Delaware.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Service Tier"
    table.cell(0, 1).text = "Monthly Fee"
    table.cell(1, 0).text = "Enterprise Plan"
    table.cell(1, 1).text = "$4,800.00"
    doc.save(out)
    return out


def make_sample_pptx(path: Path) -> Path:
    """Create a 2-slide PPTX with titles, body text, table, and speaker notes."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    slide1 = prs.slides.add_slide(prs.slide_layouts[1])
    slide1.shapes.title.text = "Q1 Board Overview"
    slide1.placeholders[1].text = "Annual Recurring Revenue reached $1,250,000 in Q1 2026."
    slide1.notes_slide.notes_text_frame.text = "Speaker note: exclude pilot discounts from ARR."

    slide2 = prs.slides.add_slide(prs.slide_layouts[5])
    slide2.shapes.title.text = "Regional Breakdown"
    table_shape = slide2.shapes.add_table(2, 2, 1000000, 1800000, 5000000, 1500000)
    tbl = table_shape.table
    tbl.cell(0, 0).text = "Region"
    tbl.cell(0, 1).text = "Bookings"
    tbl.cell(1, 0).text = "North America"
    tbl.cell(1, 1).text = "$820,000"
    prs.save(out)
    return out


def make_sample_html(path: Path) -> Path:
    """Create a local HTML file with heading hierarchy, paragraphs, and a table."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "<!doctype html><html><head><title>Pricing Guide</title></head><body>"
        "<h1>Cloud Pricing</h1>"
        "<p>Standard SLA uptime guarantee is 99.95% per calendar month.</p>"
        "<h2>Enterprise Tier</h2>"
        "<table><tr><th>Plan</th><th>Annual Cost</th></tr>"
        "<tr><td>Dedicated Cluster</td><td>$36,000.00</td></tr></table>"
        "</body></html>",
        encoding="utf-8",
    )
    return out


def make_sample_csv(path: Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "sku,description,amount_usd\n"
        "SRV-01,Primary Compute Node,15000.00\n"
        "DB-02,Managed Storage,3400.00\n",
        encoding="utf-8",
    )
    return out


def make_sample_md(path: Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "# Release Notes v2.4\n\n"
        "Effective Date: 2026-04-15\n\n"
        "- Maximum batch size increased to 500 records.\n"
        "- Support SLA response time is 4 hours.\n",
        encoding="utf-8",
    )
    return out


def make_sample_txt(path: Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "WAREHOUSE RECEIPT WR-7720\n"
        "Carrier: Pacific Freight Lines\n"
        "Declared Cargo Weight: 2,450 kg\n",
        encoding="utf-8",
    )
    return out


# --- Pytest fixtures ---------------------------------------------------------


@pytest.fixture
def root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    if Path("/tmp/dvbrowsers").is_dir() and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/tmp/dvbrowsers")
    return tmp_path


@pytest.fixture
def mock_extract(monkeypatch: pytest.MonkeyPatch, root: Path):
    """Run extract_document via MCP with a mocked DeepSeek JSON answer."""
    real_client = httpx2.AsyncClient

    async def run(answer: dict[str, Any], **arguments: Any) -> tuple[dict[str, Any], list[str]]:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
        monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
        prompts: list[str] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            prompts.append(json.loads(request.content)["messages"][1]["content"])
            choice = {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
            return httpx2.Response(
                200, json={"model": "served", "choices": [choice], "usage": {"total_tokens": 12}}
            )

        monkeypatch.setattr(
            deepseek.httpx2,
            "AsyncClient",
            lambda **options: real_client(**options | {"transport": httpx2.MockTransport(handler)}),
        )
        try:
            result = await call("extract_document", **arguments)
        finally:
            monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
            monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
        assert not result.is_error, text_of(result)
        return structured_of(result), prompts

    return run


# --- Section 13C Workflow 1 --------------------------------------------------


async def test_workflow_crawl_site_retrieve_pdf_extract_and_verify(
    root: Path, monkeypatch: pytest.MonkeyPatch, mock_extract
):
    """Section 13C workflow 1: crawl local site -> find linked PDF -> retrieve -> extract -> verify."""
    pdf_path = fixtures.make_finance_pdf(root / "_build" / "invoice.pdf")
    pdf_bytes = pdf_path.read_bytes()
    pdf_hash = sha256_bytes(pdf_bytes)
    index_html = site_fixture.html(
        "<h1>Quarterly Filings</h1>"
        "<p>Download the Q1 2026 invoice packet below.</p>"
        '<a href="/docs/invoice.pdf">Q1 2026 Invoice (PDF)</a>'
    )

    with make_site(
        {
            "/": index_html,
            "/docs/invoice.pdf": (200, {"Content-Type": "application/pdf"}, pdf_bytes),
        }
    ) as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)

        disc = await call("discover_sources", source=f"{site.url}/", max_depth=1, download_documents=True)
        assert not disc.is_error, text_of(disc)
        inventory = structured_of(disc)
        assert inventory["schema_version"] == 1
        assert isinstance(inventory["summary"], dict)
        assert isinstance(inventory["warnings"], list)

        sources = inventory["sources"]
        pages = [s for s in sources if s["type"] == "web_page" and s["status"] == "ready"]
        pdfs = [s for s in sources if s["type"] == "web_document" and s["format"] == "pdf"]
        assert len(pages) == 1, sources
        assert len(pdfs) == 1, sources

        page_src, pdf_src = pages[0], pdfs[0]
        assert SOURCE_ID_RE.match(page_src["id"])
        assert SOURCE_ID_RE.match(pdf_src["id"])
        assert pdf_src["status"] == "ready"
        assert pdf_src["parent_id"] == page_src["id"]
        assert pdf_src["sha256"] == pdf_hash
        assert pdf_src["origin"].endswith("/docs/invoice.pdf")
        assert pdf_src.get("retrieved_at")
        assert all(v is not None for v in pdf_src.values())

        # Read the retrieved remote PDF without DeepSeek.
        read_res = await call("read_source", path=pdf_src["id"])
        assert not read_res.is_error, text_of(read_res)
        read_txt = text_of(read_res)
        assert "ACME CLOUD SERVICES INC." in read_txt
        assert "Total Due: $23,480.00" in read_txt
        assert has_untrusted_boundary(read_txt)

        # Render works on remote PDF by source ID, and fails cleanly on HTML source ID.
        zoom_pdf = await call("render_page_zoom", path=pdf_src["id"], page=1)
        assert not zoom_pdf.is_error, text_of(zoom_pdf)
        assert [b.mime_type for b in zoom_pdf.content if b.type == "image"] == ["image/png"]

        zoom_html = await call("render_page_zoom", path=page_src["id"], page=1)
        assert zoom_html.is_error

        # Extract claims from the retrieved PDF with mocked DeepSeek; verify Python recalculation.
        total = cite("$23,480.00", "Total Due: $23,480.00", 2)
        subtotal = cite("$21,000.00", "Subtotal: $21,000.00", 1)
        lines = [
            cite("$15,000.00", "Amount: $15,000.00", 1),
            cite("$3,400.00", "Amount: $3,400.00", 1),
            cite("$2,600.00", "Unit Price: $2,600.00 | Amount: $2,600.00", 1),
        ]
        answer = {
            "fields": [{"name": "invoice total due", **total}],
            "calculations": [
                {"name": "subtotal", "operation": "sum", "operands": lines, "result": subtotal},
                {
                    "name": "total due",
                    "operation": "sum",
                    "operands": [subtotal, cite("$1,680.00", "Sales Tax (8%): $1,680.00", 2)],
                    "result": total,
                },
            ],
            "discrepancies": [],
        }
        extracted, prompts = await mock_extract(answer, path=pdf_src["id"], mode="finance")
        assert "Total Due: $23,480.00" in prompts[0]
        assert extracted["source"]["id"] == pdf_src["id"]
        assert extracted["source"]["type"] == "web_document"
        assert extracted["source"]["format"] == "pdf"
        assert extracted["source"]["sha256"] == pdf_hash
        assert extracted["source"]["origin"] == pdf_src["origin"]
        assert extracted["fields"][0]["quote_status"] == "verified"
        assert [(c["status"], c["computed"]) for c in extracted["calculations"]] == [
            ("match", "21000.00"),
            ("mismatch", "22680.00"),
        ]
        (computed_disc,) = extracted["discrepancies"]
        assert computed_disc["source"] == "computed"

        # Verify quotes on the retrieved PDF by source ID.
        verify_res = await call(
            "verify_quotes",
            path=pdf_src["id"],
            quotes=[
                {"quote": "Invoice Number: INV-2026-0418", "page": 1},
                {"quote": "Total Due: $23,480.00", "page": 2},
                {"quote": "Nonexistent clause", "page": 1},
            ],
        )
        assert not verify_res.is_error, text_of(verify_res)
        verified = structured_of(verify_res)
        assert verified["source"]["id"] == pdf_src["id"]
        assert verified["source"]["format"] == "pdf"
        assert [r["status"] for r in verified["results"]] == ["verified", "verified", "not_found"]


# --- Section 13C Workflow 2 --------------------------------------------------


async def test_workflow_xlsx_financial_extraction_provenance_and_recalculation(root: Path, mock_extract):
    """Section 13C workflow 2: XLSX -> financial values + cell locations + Python recalculation."""
    xlsx_path = make_financial_xlsx(root / "q1_financials.xlsx")
    expected_hash = sha256_bytes(xlsx_path.read_bytes())

    disc = await call("discover_sources", source="q1_financials.xlsx")
    assert not disc.is_error, text_of(disc)
    inv = structured_of(disc)
    assert inv["schema_version"] == 1
    (xlsx_src,) = inv["sources"]
    assert SOURCE_ID_RE.match(xlsx_src["id"])
    assert xlsx_src["type"] == "local_file"
    assert xlsx_src["format"] == "xlsx"
    assert xlsx_src["sha256"] == expected_hash

    # Read locally without DeepSeek.
    read_res = await call("read_source", path=xlsx_src["id"])
    assert not read_res.is_error, text_of(read_res)
    read_txt = text_of(read_res)
    assert "Q1 Revenue" in read_txt and "Summary" in read_txt
    assert "Compute Cluster Nodes" in read_txt and "15000" in read_txt
    assert "Hidden Audit" in read_txt  # hidden sheets must be included and warned
    assert has_untrusted_boundary(read_txt)

    # Extract financial values and recalculate totals via Python.
    answer = {
        "fields": [
            {"name": "Q1 subtotal", **cite("21000", "Subtotal | 21000", 1)},
            {"name": "total due", **cite("23480", "Total Due | 23480", 2)},
        ],
        "calculations": [
            {
                "name": "Q1 subtotal",
                "operation": "sum",
                "operands": [
                    cite("15000", "Compute Cluster Nodes | 15000", 1),
                    cite("3400", "Managed PostgreSQL Storage | 3400", 1),
                    cite("2600", "Enterprise Support Retainer | 2600", 1),
                ],
                "result": cite("21000", "Subtotal | 21000", 1),
            },
            {
                "name": "total due",
                "operation": "sum",
                "operands": [
                    cite("21000", "Subtotal Carried Forward | 21000", 2),
                    cite("1680", "Sales Tax (8%) | 1680", 2),
                ],
                "result": cite("23480", "Total Due | 23480", 2),
            },
        ],
        "discrepancies": [],
    }
    extracted, _ = await mock_extract(answer, path=xlsx_src["id"], mode="finance")
    assert extracted["source"]["id"] == xlsx_src["id"]
    assert extracted["source"]["format"] == "xlsx"
    assert extracted["source"]["type"] == "local_file"
    assert extracted["source"]["sha256"] == expected_hash

    parts = normalized_parts(extracted)
    assert "Q1 Revenue" in parts[1]
    assert "Summary" in parts[2]
    assert any("hidden" in w.lower() for w in extracted["warnings"]), extracted["warnings"]

    # Cell-level provenance with formula and number_format preserved on verified fields.
    subtotal_field, total_field = extracted["fields"]
    assert subtotal_field["quote_status"] == "verified"
    assert total_field["quote_status"] == "verified"

    sub_locs = collect_locations(subtotal_field)
    assert any(loc.get("location") == "B5" for loc in sub_locs), sub_locs
    b5 = next(loc for loc in sub_locs if loc.get("location") == "B5")
    assert b5.get("formula") == "=SUM(B2:B4)"
    assert b5.get("number_format") == "$#,##0.00"

    tot_locs = collect_locations(total_field)
    assert any(loc.get("location") == "B4" for loc in tot_locs), tot_locs
    b4 = next(loc for loc in tot_locs if loc.get("location") == "B4")
    assert b4.get("formula") == "=SUM(B2:B3)"

    # Python arithmetic verification detects the planted mismatch in Summary!B4.
    assert [c["status"] for c in extracted["calculations"]] == ["match", "mismatch"]
    assert extracted["calculations"][1]["computed"] == "22680"
    (computed_disc,) = extracted["discrepancies"]
    assert computed_disc["source"] == "computed"
    assert "23480" in computed_disc["description"] and "22680" in computed_disc["description"]

    # verify_quotes preserves cell locations as well.
    vq = await call(
        "verify_quotes",
        path=xlsx_src["id"],
        quotes=[{"quote": "Subtotal | 21000", "page": 1}, {"quote": "Total Due | 23480", "page": 2}],
    )
    assert not vq.is_error, text_of(vq)
    vq_data = structured_of(vq)
    assert vq_data["source"]["format"] == "xlsx"
    assert [r["status"] for r in vq_data["results"]] == ["verified", "verified"]
    assert any(loc.get("location") == "B5" for loc in collect_locations(vq_data["results"][0]))
    assert any(loc.get("location") == "B4" for loc in collect_locations(vq_data["results"][1]))

    # Render tools must refuse non-PDF formats cleanly.
    render_err = await call("render_contact_sheet", path=xlsx_src["id"])
    assert render_err.is_error


# --- Section 13C Workflow 3 --------------------------------------------------


async def test_workflow_multi_page_crawl_and_documents_combined_inventory(
    root: Path, monkeypatch: pytest.MonkeyPatch, mock_extract
):
    """Section 13C workflow 3: multi-page site + linked PDF/DOCX/XLSX into one inventory; provenance preserved."""
    pdf_bytes = fixtures.make_finance_pdf(root / "_build" / "annual.pdf").read_bytes()
    docx_bytes = make_sample_docx(root / "_build" / "memo.docx").read_bytes()
    xlsx_bytes = make_financial_xlsx(root / "_build" / "sheet.xlsx").read_bytes()

    routes = {
        "/": site_fixture.html(
            "<h1>Northwind Financial Portal</h1>"
            "<p>Public investor disclosures for fiscal year 2026.</p>"
            '<nav><a href="/about">About Us</a> <a href="/reports">Reports</a></nav>'
        ),
        "/about": site_fixture.html(
            "<h1>Corporate Overview</h1>"
            "<p>Headquarters: Portland, Oregon. Founded in 2018.</p>"
            "<h2>Leadership</h2>"
            "<p>Chief Financial Officer: Elena Vance.</p>"
        ),
        "/reports": site_fixture.html(
            "<h1>2026 Filings</h1>"
            "<ul>"
            '<li><a href="/files/annual.pdf">Annual Invoice PDF</a></li>'
            '<li><a href="/files/memo.docx">Quarterly Memo DOCX</a></li>'
            '<li><a href="/files/sheet.xlsx">Q1 Financials XLSX</a></li>'
            '<li><a href="https://external-partner.invalid/filings/partner.pdf">External Partner PDF</a></li>'
            "</ul>"
        ),
        "/files/annual.pdf": (200, {"Content-Type": "application/pdf"}, pdf_bytes),
        "/files/memo.docx": (
            200,
            {"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            docx_bytes,
        ),
        "/files/sheet.xlsx": (
            200,
            {"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
            xlsx_bytes,
        ),
    }

    with make_site(routes) as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)
        disc = await call(
            "discover_sources",
            source=f"{site.url}/",
            max_depth=2,
            max_pages=10,
            download_documents=True,
        )
        assert not disc.is_error, text_of(disc)
        inventory = structured_of(disc)
        assert inventory["schema_version"] == 1

        sources = inventory["sources"]
        by_path = {s["origin"].replace(site.url, ""): s for s in sources}

        # Three crawled HTML pages + three downloaded documents + one out-of-scope discovered document.
        for page_path in ("/", "/about", "/reports"):
            assert page_path in by_path, by_path.keys()
            assert by_path[page_path]["type"] == "web_page"
            assert by_path[page_path]["format"] == "html"
            assert by_path[page_path]["status"] == "ready"

        assert by_path["/about"]["parent_id"] == by_path["/"]["id"]
        assert by_path["/reports"]["parent_id"] == by_path["/"]["id"]

        for doc_path, fmt, raw in (
            ("/files/annual.pdf", "pdf", pdf_bytes),
            ("/files/memo.docx", "docx", docx_bytes),
            ("/files/sheet.xlsx", "xlsx", xlsx_bytes),
        ):
            assert doc_path in by_path, by_path.keys()
            entry = by_path[doc_path]
            assert entry["type"] == "web_document"
            assert entry["format"] == fmt
            assert entry["status"] == "ready"
            assert entry["parent_id"] == by_path["/reports"]["id"]
            assert entry["sha256"] == sha256_bytes(raw)

        # Out-of-scope document must be listed as "discovered", never downloaded.
        external = [s for s in sources if "external-partner.invalid" in s["origin"]]
        assert len(external) == 1, sources
        assert external[0]["status"] == "discovered"

        # Every source ID in the ready set must be distinct.
        ready_ids = [s["id"] for s in sources if s["status"] == "ready"]
        assert len(ready_ids) == len(set(ready_ids))

        # Extract one fact from each distinct source type (HTML, PDF, DOCX) and verify provenance stays intact.
        about_src = by_path["/about"]
        pdf_src = by_path["/files/annual.pdf"]
        docx_src = by_path["/files/memo.docx"]

        html_ext, _ = await mock_extract(
            {"fields": [{"name": "CFO", **cite("Elena Vance", "Chief Financial Officer: Elena Vance.", 1)}]},
            path=about_src["id"],
            mode="general",
        )
        pdf_ext, _ = await mock_extract(
            {"fields": [{"name": "gross revenue", **cite("$148,500.00", "Gross Revenue: $148,500.00", 2)}]},
            path=pdf_src["id"],
            mode="finance",
        )
        docx_ext, _ = await mock_extract(
            {"fields": [{"name": "monthly fee", **cite("$4,800.00", "Enterprise Plan | $4,800.00", 1)}]},
            path=docx_src["id"],
            mode="contract",
        )

        # Verify each extracted fact keeps its exact source identity and format-specific provenance.
        assert html_ext["source"]["id"] == about_src["id"]
        assert html_ext["source"]["type"] == "web_page"
        assert html_ext["source"]["format"] == "html"
        assert html_ext["source"]["origin"] == f"{site.url}/about"
        assert html_ext["fields"][0]["quote_status"] == "verified"
        html_locs = collect_locations(html_ext["fields"][0])
        assert html_locs and any("leadership" in loc["location"].lower() for loc in html_locs), html_locs

        assert pdf_ext["source"]["id"] == pdf_src["id"]
        assert pdf_ext["source"]["type"] == "web_document"
        assert pdf_ext["source"]["format"] == "pdf"
        assert pdf_ext["source"]["origin"] == f"{site.url}/files/annual.pdf"
        assert pdf_ext["source"]["sha256"] == sha256_bytes(pdf_bytes)
        assert pdf_ext["fields"][0]["quote_status"] == "verified"
        assert pdf_ext["fields"][0]["page"] == 2

        assert docx_ext["source"]["id"] == docx_src["id"]
        assert docx_ext["source"]["type"] == "web_document"
        assert docx_ext["source"]["format"] == "docx"
        assert docx_ext["source"]["sha256"] == sha256_bytes(docx_bytes)
        assert docx_ext["fields"][0]["quote_status"] == "verified"
        docx_locs = collect_locations(docx_ext["fields"][0])
        assert docx_locs and any("table" in loc["location"].lower() for loc in docx_locs), docx_locs


# --- Additional workflows: local folder discovery, JS rendering, direct URL --


async def test_workflow_local_folder_discovery_preserves_provenance(root: Path):
    """Folder discovery finds all 8 supported formats, skips hidden/lock files, and reports unsupported files."""
    folder = root / "corpus"
    fixtures.make_finance_pdf(folder / "invoice.pdf")
    make_sample_docx(folder / "memo.docx")
    make_financial_xlsx(folder / "model.xlsx")
    make_sample_pptx(folder / "deck.pptx")
    make_sample_html(folder / "pricing.html")
    make_sample_csv(folder / "items.csv")
    make_sample_md(folder / "notes.md")
    make_sample_txt(folder / "receipt.txt")
    # Files that must be skipped.
    (folder / ".secret.txt").write_text("hidden file content", encoding="utf-8")
    (folder / "~$memo.docx").write_bytes(b"lockfile")
    (folder / "unsupported.xyz").write_bytes(b"binary-ish")

    res = await call("discover_sources", source="corpus", max_depth=2, max_pages=20)
    assert not res.is_error, text_of(res)
    inv = structured_of(res)
    assert inv["schema_version"] == 1

    ready = [s for s in inv["sources"] if s["status"] == "ready"]
    found_formats = {s["format"] for s in ready}
    assert found_formats == set(ALL_FORMATS)
    origins = {s["origin"] for s in inv["sources"]}
    assert not any(".secret.txt" in o or "~$memo.docx" in o for o in origins)
    # Unsupported file should be accounted for as skipped in summary or warnings, not ready.
    assert not any("unsupported.xyz" in s["origin"] and s["status"] == "ready" for s in inv["sources"])
    summary_text = json.dumps({"summary": inv["summary"], "warnings": inv["warnings"]}).lower()
    assert "skip" in summary_text or "unsupported" in summary_text


async def test_workflow_js_rendered_page_discovery_and_verification(root: Path, monkeypatch: pytest.MonkeyPatch):
    """JavaScript-rendered page text (via site_fixture.Site /js) is captured when render_js=True and verified."""
    with site_fixture.Site() as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)
        disc = await call("discover_sources", source=f"{site.url}/js", render_js=True, timeout=60)
        assert not disc.is_error, text_of(disc)
        inv = structured_of(disc)
        (page_src,) = [s for s in inv["sources"] if s["type"] == "web_page" and s["status"] == "ready"]

        read_res = await call("read_source", path=page_src["id"])
        assert not read_res.is_error, text_of(read_res)
        assert "Total 120" in text_of(read_res)

        vq = await call(
            "verify_quotes",
            path=page_src["id"],
            quotes=[{"quote": "Total 120", "page": 1}],
        )
        assert not vq.is_error, text_of(vq)
        assert structured_of(vq)["results"][0]["status"] == "verified"


async def test_direct_url_through_read_extract_and_verify(
    root: Path, monkeypatch: pytest.MonkeyPatch, mock_extract
):
    """A URL passed directly to read_source, extract_document, and verify_quotes works as a depth-0 fetch."""
    notice = site_fixture.html(
        "<h1>Tariff Notice</h1>"
        "<p>Port handling fee is $315.00 per container effective 2026-05-01.</p>"
    )

    with make_site({"/notice": notice}) as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)
        url = f"{site.url}/notice"

        read_res = await call("read_source", path=url)
        assert not read_res.is_error, text_of(read_res)
        assert "$315.00" in text_of(read_res)

        ext, _ = await mock_extract(
            {"fields": [{"name": "handling fee", **cite("$315.00", "Port handling fee is $315.00 per container", 1)}]},
            path=url,
            mode="general",
        )
        assert ext["source"]["type"] == "web_page"
        assert ext["source"]["format"] == "html"
        assert ext["source"]["origin"] == url
        assert ext["fields"][0]["quote_status"] == "verified"

        vq = await call("verify_quotes", path=url, quotes=[{"quote": "Port handling fee is $315.00", "page": 1}])
        assert not vq.is_error, text_of(vq)
        assert structured_of(vq)["results"][0]["status"] == "verified"


# --- One test per format through read_source, extract_document, verify_quotes


def _build_format_case(fmt: str, root: Path) -> dict[str, Any]:
    """Build a deterministic fixture for ``fmt`` plus expected quote, value, and location token."""
    if fmt == "pdf":
        path = fixtures.make_finance_pdf(root / "sample.pdf")
        return {
            "path": path,
            "filename": "sample.pdf",
            "page": 1,
            "value": "$21,000.00",
            "quote": "Subtotal: $21,000.00",
            "expected_in_read": "ACME CLOUD SERVICES INC.",
            "location_hint": None,
        }
    if fmt == "docx":
        path = office_fixtures.make_docx_rich(root / "sample.docx")
        return {
            "path": path,
            "filename": "sample.docx",
            "page": 1,
            "value": "$1,250.00",
            "quote": f"{office_fixtures.UNICODE_COMBINING} | $1,250.00",
            "expected_in_read": "INSERTED_CLAUSE",
            "unexpected_in_read": "DELETED_CLAUSE",
            "location_hint": "table",
        }
    if fmt == "xlsx":
        path = make_financial_xlsx(root / "sample.xlsx")
        return {
            "path": path,
            "filename": "sample.xlsx",
            "page": 1,
            "value": "21000",
            "quote": "Subtotal | 21000",
            "expected_in_read": "Compute Cluster Nodes",
            "location_hint": "b5",
        }
    if fmt == "pptx":
        path = office_fixtures.make_pptx_rich(root / "sample.pptx")
        return {
            "path": path,
            "filename": "sample.pptx",
            "page": 1,
            "value": "$9,900.00",
            "quote": f"{office_fixtures.UNICODE_EMOJI} | $9,900.00",
            "expected_in_read": "Presenter note: verify Q1 numbers",
            "location_hint": "slide",
        }
    if fmt == "html":
        path = make_sample_html(root / "sample.html")
        return {
            "path": path,
            "filename": "sample.html",
            "page": 1,
            "value": "$36,000.00",
            "quote": "Dedicated Cluster | $36,000.00",
            "expected_in_read": "99.95%",
            "location_hint": "enterprise tier",
        }
    if fmt == "csv":
        path = make_sample_csv(root / "sample.csv")
        return {
            "path": path,
            "filename": "sample.csv",
            "page": 1,
            "value": "15000.00",
            "quote": "SRV-01 | Primary Compute Node | 15000.00",
            "expected_in_read": "Managed Storage",
            "location_hint": "row",
        }
    if fmt == "md":
        path = make_sample_md(root / "sample.md")
        return {
            "path": path,
            "filename": "sample.md",
            "page": 1,
            "value": "4 hours",
            "quote": "Support SLA response time is 4 hours.",
            "expected_in_read": "Release Notes v2.4",
            "location_hint": "line",
        }
    if fmt == "txt":
        path = make_sample_txt(root / "sample.txt")
        return {
            "path": path,
            "filename": "sample.txt",
            "page": 1,
            "value": "2,450 kg",
            "quote": "Declared Cargo Weight: 2,450 kg",
            "expected_in_read": "WAREHOUSE RECEIPT WR-7720",
            "location_hint": "line",
        }
    raise AssertionError(f"Unexpected format: {fmt}")


@pytest.mark.parametrize("fmt", ALL_FORMATS)
async def test_format_through_read_extract_and_verify(fmt: str, root: Path, mock_extract):
    """Every supported format works cleanly through read_source, extract_document, and verify_quotes."""
    case = _build_format_case(fmt, root)
    expected_hash = sha256_bytes(case["path"].read_bytes())

    # 1. read_source (local, no DeepSeek key)
    read_res = await call("read_source", path=case["filename"])
    assert not read_res.is_error, f"{fmt} read_source failed: {text_of(read_res)}"
    read_txt = text_of(read_res)
    assert case["expected_in_read"] in read_txt
    if case.get("unexpected_in_read"):
        assert case["unexpected_in_read"] not in read_txt
    assert case["value"] in read_txt
    assert has_untrusted_boundary(read_txt)

    # 2. extract_document (mocked DeepSeek)
    answer = {"fields": [{"name": "key fact", **cite(case["value"], case["quote"], case["page"])}]}
    extracted, prompts = await mock_extract(answer, path=case["filename"], mode="general")
    assert case["value"] in prompts[0]
    assert extracted["source"]["format"] == fmt
    assert extracted["source"]["type"] == "local_file"
    assert extracted["source"]["sha256"] == expected_hash
    assert SOURCE_ID_RE.match(extracted["source"]["id"])
    assert extracted["fields"][0]["quote_status"] == "verified"

    if fmt != "pdf":
        parts = normalized_parts(extracted)
        assert case["page"] in parts and parts[case["page"]].strip()
        locs = collect_locations(extracted["fields"][0])
        assert locs, f"{fmt}: expected non-empty locations on verified field"
        if case["location_hint"]:
            joined = " ".join(str(loc.get("location", "")) for loc in locs).lower()
            # PPTX may put slide number in part label and shape/text in span location.
            if fmt == "pptx":
                assert joined.strip() and "slide" in parts[case["page"]].lower()
            else:
                assert case["location_hint"] in joined, f"{fmt}: expected {case['location_hint']!r} in {locs!r}"

    # 3. verify_quotes
    vq = await call(
        "verify_quotes",
        path=case["filename"],
        quotes=[
            {"quote": case["quote"], "page": case["page"]},
            {"quote": "definitely not present anywhere in fixture 99182", "page": case["page"]},
        ],
    )
    assert not vq.is_error, f"{fmt} verify_quotes failed: {text_of(vq)}"
    vq_data = structured_of(vq)
    assert vq_data["source"]["format"] == fmt
    assert vq_data["source"]["sha256"] == expected_hash
    assert [r["status"] for r in vq_data["results"]] == ["verified", "not_found"]
    if fmt != "pdf":
        vq_locs = collect_locations(vq_data["results"][0])
        assert vq_locs, f"{fmt}: expected non-empty locations on verified quote"


async def test_new_tools_refuse_unknown_arguments(root: Path):
    """_StrictServer must refuse unknown arguments on discover_sources and read_source."""
    make_sample_txt(root / "a.txt")
    bad_discover = await call("discover_sources", source="a.txt", max_dept=1)
    assert bad_discover.is_error
    assert "Unknown argument" in text_of(bad_discover)

    bad_read = await call("read_source", path="a.txt", page="1")
    assert bad_read.is_error
    assert "Unknown argument" in text_of(bad_read)


async def test_unicode_multicell_repeated_locations_and_concurrent_tools(
    root: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify location mapping under Unicode normalization, multi-cell spans, >20 repeats, and concurrent MCP calls."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Matrix"
    ws["A1"] = "Cafe\u0301"
    ws["B1"] = "\ufb01nance"
    ws["C1"] = "\u200bTotal"
    ws["D1"] = "pay\u00adment"
    for r in range(2, 27):
        ws[f"A{r}"] = "Row"
        ws[f"B{r}"] = 100
    wb.save(root / "matrix.xlsx")

    vq = await call(
        "verify_quotes",
        path="matrix.xlsx",
        quotes=[
            {"quote": "Café | finance", "page": 1},
            {"quote": "Total", "page": 1},
            {"quote": "payment", "page": 1},
            {"quote": "100", "page": 1},
        ],
    )
    assert not vq.is_error, text_of(vq)
    results = structured_of(vq)["results"]
    assert [r["status"] for r in results] == ["verified", "verified", "verified", "verified"]
    assert [loc["location"] for loc in collect_locations(results[0])] == ["A1", "B1"]
    assert [loc["location"] for loc in collect_locations(results[1])] == ["C1"]
    assert [loc["location"] for loc in collect_locations(results[2])] == ["D1"]
    assert results[3]["match_count"] == 25
    assert len(results[3]["matches"]) == 20
    assert len(collect_locations(results[3])) == extract.MAX_LOCATIONS

    # Concurrent MCP calls across local files and web discovery succeed without corrupting state.
    fixtures.make_finance_pdf(root / "fin.pdf")
    with site_fixture.Site() as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)
        async with Client(server.mcp) as c1, Client(server.mcp) as c2:
            r1, r2, r3, r4 = await asyncio.gather(
                c1.call_tool(
                    "discover_sources",
                    {"source": f"{site.url}/", "max_depth": 0, "download_documents": True},
                ),
                c2.call_tool("read_source", {"path": "matrix.xlsx"}),
                c1.call_tool(
                    "verify_quotes",
                    {"path": "fin.pdf", "quotes": [{"quote": "Subtotal: $21,000.00", "page": 1}]},
                ),
                c2.call_tool("render_page_zoom", {"path": "fin.pdf", "page": 1}),
            )
        assert not any(r.is_error for r in (r1, r2, r3, r4))


_REMOTE_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "html": "text/html; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
}


def _assert_location_hint(fmt: str, locs: list[dict[str, Any]], parts: dict[int, str], case: dict[str, Any]) -> None:
    if fmt == "pdf":
        return
    assert locs, f"{fmt}: expected non-empty locations"
    hint = case["location_hint"]
    if not hint:
        return
    joined = " ".join(str(loc.get("location", "")) for loc in locs).lower()
    if fmt == "pptx":
        assert joined.strip() and "slide" in parts[case["page"]].lower()
    else:
        assert hint in joined, f"{fmt}: expected {hint!r} in {locs!r}"


@pytest.mark.parametrize("fmt", ALL_FORMATS)
async def test_remote_format_by_source_id_and_direct_url(
    fmt: str, root: Path, monkeypatch: pytest.MonkeyPatch, mock_extract
):
    """Every format downloaded from a local site works via read_source, verify_quotes, and extract_document
    both by discovered source ID and with the URL given directly as path.
    """
    build_dir = root / "_remote_build"
    build_dir.mkdir(parents=True, exist_ok=True)
    case = _build_format_case(fmt, build_dir)
    raw = case["path"].read_bytes()
    expected_hash = sha256_bytes(raw)
    mime = _REMOTE_MIME[fmt]

    if fmt == "html":
        target_path = "/page"
        pages = {"/page": (200, {"Content-Type": mime}, raw)}
        start_path = "/page"
    else:
        target_path = f"/files/{case['filename']}"
        pages = {
            "/": site_fixture.html(f'<h1>Downloads</h1><a href="{target_path}">{case["filename"]}</a>'),
            target_path: (200, {"Content-Type": mime}, raw),
        }
        start_path = "/"

    with make_site(pages) as site:
        monkeypatch.setenv("DEEPSEEK_VISION_PRIVATE_HOSTS", site.host)
        target_url = f"{site.url}{target_path}"

        # 1. Discover and download from the local site, then exercise by source ID.
        disc = await call(
            "discover_sources",
            source=f"{site.url}{start_path}",
            max_depth=0,
            download_documents=True,
        )
        assert not disc.is_error, f"{fmt} discover_sources failed: {text_of(disc)}"
        inv = structured_of(disc)
        expected_type = "web_page" if fmt == "html" else "web_document"
        matches = [s for s in inv["sources"] if s["type"] == expected_type and s["origin"] == target_url]
        assert len(matches) == 1, inv
        src = matches[0]
        assert src["status"] == "ready", src
        assert src["format"] == fmt
        if fmt != "html":
            assert src["sha256"] == expected_hash

        # Exercise both the discovered source ID and the direct URL as path.
        for label, target in (("source_id", src["id"]), ("direct_url", target_url)):
            read_res = await call("read_source", path=target)
            assert not read_res.is_error, f"{fmt} ({label}) read_source failed: {text_of(read_res)}"
            read_txt = text_of(read_res)
            assert case["expected_in_read"] in read_txt
            if case.get("unexpected_in_read"):
                assert case["unexpected_in_read"] not in read_txt
            assert case["value"] in read_txt
            assert has_untrusted_boundary(read_txt)

            vq = await call(
                "verify_quotes",
                path=target,
                quotes=[
                    {"quote": case["quote"], "page": case["page"]},
                    {"quote": "definitely not present anywhere 99182", "page": case["page"]},
                ],
            )
            assert not vq.is_error, f"{fmt} ({label}) verify_quotes failed: {text_of(vq)}"
            vq_data = structured_of(vq)
            assert vq_data["source"]["format"] == fmt
            assert vq_data["source"]["type"] == expected_type
            assert vq_data["source"]["origin"] == target_url
            assert [r["status"] for r in vq_data["results"]] == ["verified", "not_found"]
            _assert_location_hint(fmt, collect_locations(vq_data["results"][0]), normalized_parts(vq_data), case)

            answer = {"fields": [{"name": "key fact", **cite(case["value"], case["quote"], case["page"])}]}
            extracted, prompts = await mock_extract(answer, path=target, mode="general")
            assert case["value"] in prompts[0]
            assert extracted["source"]["format"] == fmt
            assert extracted["source"]["type"] == expected_type
            assert extracted["source"]["origin"] == target_url
            assert extracted["fields"][0]["quote_status"] == "verified"
            _assert_location_hint(fmt, collect_locations(extracted["fields"][0]), normalized_parts(extracted), case)
