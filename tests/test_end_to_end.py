"""Real PDFs through the real MCP server; only DeepSeek's HTTP answer is mocked."""

import json

import fixtures
import httpx2
import pytest
from mcp import Client
from reportlab.pdfgen import canvas

from deepseek_vision import deepseek, server

pytestmark = pytest.mark.anyio


def cite(value, quote, page):
    return {"value": value, "page": page, "quote": quote}


@pytest.fixture
def root(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def extract(monkeypatch, root):
    """Call extract_document through MCP with a canned model answer; returns (result, prompts sent)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    real_client = httpx2.AsyncClient

    async def run(answer, **arguments):
        prompts = []

        def handler(request):
            prompts.append(json.loads(request.content)["messages"][1]["content"])
            choice = {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
            return httpx2.Response(200, json={"model": "served", "choices": [choice], "usage": {"total_tokens": 9}})

        monkeypatch.setattr(
            deepseek.httpx2,
            "AsyncClient",
            lambda **options: real_client(**options | {"transport": httpx2.MockTransport(handler)}),
        )
        result = await call("extract_document", **arguments)
        assert not result.is_error, result.content
        return result.structured_content, prompts

    return run


async def call(name, **arguments):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


async def test_finance_planted_total_is_found_by_local_arithmetic(extract, root):
    fixtures.make_finance_pdf(root / "invoice.pdf")
    total = cite("$23,480.00", "Total Due: $23,480.00", 2)
    subtotal = cite("$21,000.00", "Subtotal: $21,000.00", 1)
    lines = [
        cite("$15,000.00", "Amount: $15,000.00", 1),
        cite("$3,400.00", "Amount: $3,400.00", 1),
        cite("$2,600.00", "Unit Price: $2,600.00 | Amount: $2,600.00", 1),
    ]
    answer = {
        "fields": [{"name": "total due", **total}],
        # The model reports the calculations but does not notice the problem.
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
    result, prompts = await extract(answer, path="invoice.pdf", mode="finance")
    assert "Total Due: $23,480.00" in prompts[0]
    assert result["fields"][0]["quote_status"] == "verified"
    assert [(item["status"], item["computed"]) for item in result["calculations"]] == [
        ("match", "21000.00"),
        ("mismatch", "22680.00"),
    ]
    (found,) = result["discrepancies"]
    assert found["source"] == "computed"
    assert "$23,480.00" in found["description"] and "22680.00" in found["description"]
    assert {item["quote_status"] for item in found["evidence"]} == {"verified"}
    assert result["warnings"] == []


async def test_contract_conflict_keeps_verified_evidence(extract, root):
    fixtures.make_contract_pdf(root / "msa.pdf")
    late = "any invoice remaining unpaid after 45 days"  # crosses a line break
    evidence = [{"page": 1, "quote": "within 30 days of the invoice date (Net 30)"}, {"page": 2, "quote": late}]
    answer = {
        "fields": [{"name": "governing law", **cite("Delaware", "laws of the State of New York", 2)}],
        "discrepancies": [{"description": "Payment terms conflict", "evidence": evidence}],
    }
    result, _ = await extract(answer, path="msa.pdf", mode="contract")
    (found,) = result["discrepancies"]
    assert found["source"] == "model"
    assert [item["quote_status"] for item in found["evidence"]] == ["verified", "verified"]
    assert result["fields"][0]["quote_status"] == "not_found"
    assert any("1 of 3 quotes" in warning for warning in result["warnings"])


async def test_trade_packet(extract, root):
    fixtures.make_trade_pdf(root / "packet.pdf")
    quantity = "Quantity: 500 units (50 cartons)"
    answer = {
        "calculations": [
            {
                "name": "FOB value",
                "operation": "product",
                "operands": [cite("500", quantity, 1), cite("$120.00", "Unit Price: $120.00 USD", 1)],
                "result": cite("$60,000.00", "Total FOB Value: $60,000.00 USD", 1),
            }
        ],
        "discrepancies": [
            {
                "description": "Quantity differs",
                "evidence": [{"page": 1, "quote": quantity}, {"page": 3, "quote": "Quantity: 480 units (48 cartons)"}],
            },
            {"description": "Weight differs", "evidence": [{"page": 1, "quote": "Gross Weight: 4,080 kg"}]},
        ],
    }
    result, _ = await extract(answer, path="packet.pdf", mode="trade_docs")
    assert result["calculations"][0]["status"] == "match"
    quantity_found, weight_found = result["discrepancies"]
    assert [item["quote_status"] for item in quantity_found["evidence"]] == ["verified", "verified"]
    assert weight_found["evidence"][0]["quote_status"] == "wrong_page"
    assert weight_found["evidence"][0]["found_on_pages"] == [3]


@pytest.mark.parametrize("format", ["csv", "pdf"])
async def test_line_amounts_of_an_invoice(extract, root, format):
    lines = [
        ("Bamboo chopsticks", "200", "3.10", "620.00"),
        ("Rattan basket", "40", "12.75", "501.00"),  # wrong: 510.00
        ("Linen by weight", "2.5", "1.25", "3.13"),  # 3.125, rounded to cents
        ("Teak spoon", "3", "33.33", "100.00"),  # the unit price is printed rounded
    ]
    path = root / f"invoice.{format}"
    if format == "csv":
        path.write_text("Goods,Quantity,Unit price,Amount\n" + "".join(",".join(line) + "\n" for line in lines))
    else:
        page = canvas.Canvas(str(path))
        for index, line in enumerate(lines):
            page.drawString(72, 700 - 14 * index, "  ".join(line))
        page.save()
    calculations = []
    for name, quantity, price, amount in lines:
        quote = (" | " if format == "csv" else "  ").join((name, quantity, price, amount))
        operands = [cite(quantity, quote, 1), cite(price, quote, 1)]
        calculations.append(
            {"name": name, "operation": "product", "operands": operands, "result": cite(amount, quote, 1)}
        )
    result, _ = await extract({"calculations": calculations}, path=path.name, mode="trade_docs")
    assert [(item["status"], item["computed"]) for item in result["calculations"]] == [
        ("match", "620.00"), ("mismatch", "510.00"), ("match", "3.125"), ("mismatch", "99.99"),
    ]  # fmt: skip
    wrong, rounded = (item["description"] for item in result["discrepancies"])
    assert "501.00" in wrong and "rounding" not in wrong
    assert rounded.endswith("may be rounding of the printed values")


async def test_page_selection_limits_what_is_sent(extract, root):
    fixtures.make_trade_pdf(root / "packet.pdf")
    result, prompts = await extract({"fields": []}, path="packet.pdf", pages="3")
    assert result["pages"] == [3] and result["page_count"] == 3
    assert "BILL OF LADING" in prompts[0] and "COMMERCIAL INVOICE" not in prompts[0]


async def test_scanned_document(extract, root):
    fixtures.make_scanned_pdf(root / "scan.pdf")
    result, prompts = await extract({"fields": []}, path="scan.pdf")
    assert prompts == []
    assert result["pages_without_text"] == [1, 2]
    assert result["model"] is None

    check = await call("verify_quotes", path="scan.pdf", quotes=[{"quote": "Total Paid: $1,840.00", "page": 1}])
    assert check.structured_content["results"][0]["status"] == "no_text"
    for name, extra in {"render_contact_sheet": {}, "render_page_zoom": {"page": 2}}.items():
        rendered = await call(name, path="scan.pdf", **extra)
        assert [block.mime_type for block in rendered.content if block.type == "image"] == ["image/png"]


async def test_quotes_across_hyphenated_line_ends(extract, root):
    page = canvas.Canvas(str(root / "hyphens.pdf"))
    lines = ["The parties sign this agree-", "ment on long-", "term and well-", "known terms for 10-", "20 people."]
    for index, line in enumerate(lines):
        page.drawString(72, 700 - 14 * index, line)
    page.save()
    expected = {
        "this agreement on": "verified",
        "this agreement on long-term and wellknown terms": "verified",
        "long-term and well-known": "verified",
        "sign this agree": "not_found",
        "1020": "not_found",
    }
    result = await call("verify_quotes", path="hyphens.pdf", quotes=[{"quote": quote} for quote in expected])
    assert {item["quote"]: item["status"] for item in result.structured_content["results"]} == expected

    _, prompts = await extract({"fields": []}, path="hyphens.pdf")
    assert "agree-\r\nment" in prompts[0]
    assert "\ufffe" not in prompts[0] and "\x02" not in prompts[0]


async def test_path_outside_root_is_refused(root):
    result = await call("render_page_zoom", path="../secret.pdf", page=1)
    assert result.is_error
    assert "must resolve inside DEEPSEEK_VISION_ROOT" in result.content[0].text
