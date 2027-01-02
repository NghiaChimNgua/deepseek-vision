import hashlib
import json
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

from deepseek_vision import extract
from deepseek_vision.deepseek import DeepSeekError
from deepseek_vision.documents import Document, Part, Span
from deepseek_vision.extract import extract_document, find_numbers, parse_number
from deepseek_vision.pdf import DocumentError

INVOICE = "Invoice 77\nWidgets $1,000.00\nFreight $250.50\nTotal due $1,250.50\nDeposit (100.00)"
USAGE = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}


@pytest.fixture
def run(monkeypatch):
    """Run extract_document on fake page text with a canned model answer."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-SECRETKEY")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    monkeypatch.setattr(extract, "resolve_document", lambda path: Path("/root") / path)

    async def _run(answer, pages=None, mode="general", requests=None, usage=USAGE):
        texts = {1: INVOICE} if pages is None else pages
        monkeypatch.setattr(extract, "extract_pages", lambda path, spec: (len(texts), texts))

        def handler(request):
            if requests is not None:
                requests.append(json.loads(request.content))
            content = answer if isinstance(answer, str) else json.dumps(answer)
            choice = {"message": {"content": content}, "finish_reason": "stop"}
            return httpx2.Response(200, json={"model": "served", "choices": [choice], "usage": usage})

        return await extract_document("invoice.pdf", mode, None, transport=httpx2.MockTransport(handler))

    return _run


def cite(value, quote, page=1):
    return {"value": value, "page": page, "quote": quote}


WIDGETS = cite("$1,000.00", "Widgets $1,000.00")
FREIGHT = cite("$250.50", "Freight $250.50")
TOTAL = cite("$1,250.50", "Total due $1,250.50")


def calculation(operation="sum", operands=(WIDGETS, FREIGHT), result=TOTAL, **extra):
    return {
        "calculations": [
            {"name": "Total", "operation": operation, "operands": list(operands), "result": result} | extra
        ]
    }


# --- numbers ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value", "places"),
    [
        ("100", "100", 0),
        ("1,234", "1234", 0),
        ("1,234,567.89", "1234567.89", 2),
        ("1234.567", "1234.567", 3),
        ("0.125", "0.125", 3),
        ("$1,000.00", "1000.00", 2),
        ("US$ 5", "5", 0),
        ("USD 1,000", "1000", 0),
        ("1,000 VND", "1000", 0),
        ("€5.50", "5.50", 2),
        ("-5", "-5", 0),
        ("−5", "-5", 0),
        ("-$5.00", "-5.00", 2),
        ("$-5.00", "-5.00", 2),
        ("(1,234.50)", "-1234.50", 2),
        ("($1,234)", "-1234", 0),
        ("$(1,234)", "-1234", 0),
        ("10%", "0.10", 2),
        ("7.5 %", "0.075", 3),
        ("10 kg", "10", 0),
        ("Subtotal.....100.00", "100.00", 2),
        ("Total:100", "100", 0),
    ],
)
def test_parse_number(text, value, places):
    number = parse_number(text)
    assert number is not None
    assert (number.value, number.places) == (Decimal(value), places)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "none",
        "1.234",  # 1.234 or 1234, depending on locale
        "1.234,56",
        "1.234.567",
        "12,34",
        "1,00,000",
        "1'234",
        "1 234",
        "1\u202f234",
        "1.2 million",
        "1.2M",
        "$5k",
        "1e5",
        "INV-1001",
        "A4",
        "2024-01-15",
        "10-20",
        "10/12",
        "100-",
        "Total - 100",
        "(100",
        "100)",
        "--5",
        "-(5)",
        ".5",
        "5 bps",
        "10²",
        "10⁻²",
        "1½",
        "1 ½",
        "1⁄2",
        "10 万",
        "(5)%",
        "Sales Tax (8%)",  # a rate in brackets is not negative
        "5 percent",
        "5 hundred",
        "5 dozen",
        "100 CR",
        "9" * 60,
    ],
)
def test_ambiguous_or_non_numeric_text_is_not_guessed(text):
    assert parse_number(text) is None


def test_find_numbers_keeps_table_columns_apart():
    values = [number.value for _, _, number in find_numbers("Widgets 10 25.00 250.00\n-3 left")]
    assert values == [10, 25, 250, -3]


# --- calculations ----------------------------------------------------------


@pytest.mark.anyio
async def test_sum_matches(run):
    result = await run(calculation())
    (calc,) = result["calculations"]
    assert calc["status"] == "match"
    assert calc["computed"] == "1250.50"
    assert calc["operands"][0] == WIDGETS | {"quote_status": "verified"}
    assert calc["stated"]["quote_status"] == "verified"
    assert result["discrepancies"] == []


@pytest.mark.anyio
async def test_mismatch_is_reported_even_if_the_model_says_match(run):
    page = {1: INVOICE.replace("1,250.50", "1,350.50")}
    stated = cite("$1,350.50", "Total due $1,350.50")
    result = await run(calculation(result=stated, status="match", computed="1350.50"), pages=page)
    (calc,) = result["calculations"]
    assert (calc["status"], calc["computed"]) == ("mismatch", "1250.50")
    (found,) = result["discrepancies"]
    assert found["source"] == "computed"
    assert "1250.50" in found["description"] and "$1,350.50" in found["description"]
    assert [item["quote"] for item in found["evidence"]] == [WIDGETS["quote"], FREIGHT["quote"], stated["quote"]]


@pytest.mark.parametrize(
    ("page", "operation", "operands", "stated", "status"),
    [
        ("x 100 y 30 z 70", "difference", ["100", "30"], "70", "match"),
        ("x 100 y 30 z 60", "difference", ["100", "30"], "60", "mismatch"),
        ("x 1,000 y 7.5% z 75.00", "product", ["1,000", "7.5%"], "75.00", "match"),
        ("x 3 y 33.335 z 100.01", "product", ["3", "33.335"], "100.01", "unverifiable"),
        ("x 7 y 0.333 z 2.33", "product", ["7", "0.333"], "2.33", "match"),
        ("x 7 y 0.333 z 2.32", "product", ["7", "0.333"], "2.32", "mismatch"),
        ("x 100 y 201 z 300", "sum", ["100", "201"], "300", "mismatch"),
        ("x 60% y 40% z 100%", "sum", ["60%", "40%"], "100%", "match"),
        ("x 900 y (100) z 800", "sum", ["900", "(100)"], "800", "match"),
    ],
)
@pytest.mark.anyio
async def test_operations_and_rounding(run, page, operation, operands, stated, status):
    answer = calculation(operation, [cite(value, value) for value in operands], cite(stated, stated))
    (calc,) = (await run(answer, pages={1: page}))["calculations"]
    assert calc["status"] == status


@pytest.mark.parametrize(
    "bad",
    [
        cite("$999.00", "Widgets $1,000.00"),  # value not in its quote
        cite("$999.00", "Widgets $999.00"),  # quote not in the document
        cite("$1,000.00", "Widgets $1,000.00", page=2),  # quote on another page
        cite("one thousand", "Widgets $1,000.00"),
        cite("100.00", "100.00"),  # the page says (100.00), a negative
    ],
)
@pytest.mark.parametrize("position", ["operand", "stated"])
@pytest.mark.anyio
async def test_hallucinated_numbers_are_unverifiable(run, bad, position):
    answer = calculation(operands=[bad, FREIGHT]) if position == "operand" else calculation(result=bad)
    result = await run(answer, pages={1: INVOICE, 2: "Other page"})
    (calc,) = result["calculations"]
    assert calc["status"] == "unverifiable"
    assert calc["computed"] is None
    assert result["discrepancies"] == []


@pytest.mark.anyio
async def test_number_cut_from_its_scale_word_is_unverifiable(run):
    page = {1: "Sales 1.2 million\nOther 500\nTotal 501.2"}
    answer = calculation(
        operands=[cite("1.2", "Sales 1.2"), cite("500", "Other 500")], result=cite("501.2", "Total 501.2")
    )
    assert (await run(answer, pages=page))["calculations"][0]["status"] == "unverifiable"


@pytest.mark.anyio
async def test_json_numbers_are_accepted_as_values(run):
    answer = json.dumps(calculation()).replace('"$1,000.00"', "1000.00").replace('"$250.50"', "250.50")
    assert (await run(answer))["calculations"][0]["status"] == "match"


# --- fields, discrepancies and normalization -------------------------------


@pytest.mark.anyio
async def test_fields_carry_local_quote_checks(run):
    fields = [
        {"name": "total", **TOTAL},
        {"name": "invented", **cite("$9", "Fee $9")},
        {"name": "wrong page", **cite("$250.50", "Freight $250.50", page=2)},
        {"name": "wrong value", **cite("$9", "Total due $1,250.50")},
    ]
    result = await run({"fields": fields}, pages={1: INVOICE, 2: "Terms"})
    assert result["fields"][0] == {"name": "total", **TOTAL, "quote_status": "verified", "value_in_quote": True}
    assert [field["quote_status"] for field in result["fields"]] == ["verified", "not_found", "wrong_page", "verified"]
    assert result["fields"][2]["found_on_pages"] == [1]
    assert result["fields"][3]["value_in_quote"] is False
    assert any("2 of 4 quotes" in warning for warning in result["warnings"])
    assert any("1 of 4" in warning and "value_in_quote" in warning for warning in result["warnings"])


@pytest.mark.anyio
async def test_field_value_not_in_quote_emits_neutral_warning(run):
    page = {1: "Laws of New York govern.\nEffective: 2026-01-15"}
    fields = [
        {"name": "governing law", **cite("Delaware", "Laws of New York govern.")},
        {"name": "effective", **cite("2026-01-15", "Effective: 2026-01-15")},
    ]
    result = await run({"fields": fields}, pages=page)
    assert result["fields"][0]["quote_status"] == "verified"
    assert result["fields"][0]["value_in_quote"] is False
    assert result["fields"][1]["value_in_quote"] is True
    (warning,) = result["warnings"]
    assert "1 of 2" in warning and "value_in_quote" in warning
    assert "check" in warning.lower() and "wrong" not in warning.lower()

    clean = await run({"fields": [fields[1]]}, pages=page)
    assert clean["warnings"] == []


def counted_values(result):
    """How many fields the value_in_quote warning counts."""
    return sum(int(w.split()[0]) for w in result["warnings"] if "value_in_quote" in w)


@pytest.mark.parametrize(
    ("value", "quote"),
    [
        ("$ 24,972", "Services 24,972 22,314 96,169 85,200"),
        ("$ 94,930", "Total net sales (1) 94,930 89,498 391,035 383,285"),
        ("$ 200", "Products $ 100 200 300"),
        ("USD 500", "Fee 500"),
        ("500 đồng", "Phí 500"),
        ("$ (265)", "Other expense (265) 29"),
        ("($ 265)", "Other expense (265) 29"),
        ("-$500", "Refund -500"),
        ("-$ 5%", "Change -5%"),
        ("$ 1.50", "Per share 1.50"),
    ],
)
@pytest.mark.anyio
async def test_an_added_currency_alone_is_flagged_but_not_warned_about(run, value, quote):
    result = await run({"fields": [{"name": "amount", **cite(value, quote)}]}, pages={1: quote})
    assert result["fields"][0]["value_in_quote"] is False
    assert result["warnings"] == []


@pytest.mark.parametrize(
    ("value", "quote"),
    [
        ("$500", "Fee €500"),
        ("$500", "Fee 500 EUR"),
        ("$500", "Fee (EUR) 500"),
        ("$500", "Fee Rs. 500"),
        ("$500", "Fee 500 euros"),
        ("$500", "Fee USD 500"),  # the same currency, but written differently
        ("$500", "Refund -500"),
        ("-$500", "Fee 500"),
        ("$ 265", "Other expense (265)"),
        ("$ (265)", "Other income 265"),
        ("-$265", "Other expense (265)"),  # the same number, but written differently
        ("$ 1250", "Fee 1,250"),
        ("$ 1.5", "Fee 1.50"),
        ("$ 5", "Rate 5%"),
        ("$ 5%", "Fee 5"),
        ("$ 501", "Fee 500"),
        ("$ 1.2", "Sales 1.2 million"),
        ("501", "Fee 500"),
        ("Delaware", "Laws of New York govern."),
        ("$ Delaware", "Laws of Delaware govern."),
    ],
)
@pytest.mark.anyio
async def test_any_other_difference_is_still_warned_about(run, value, quote):
    result = await run({"fields": [{"name": "amount", **cite(value, quote)}]}, pages={1: quote})
    assert result["fields"][0]["value_in_quote"] is False
    assert counted_values(result) == 1


@pytest.mark.parametrize("page", ["Fee € 500", "Fee 500 EUR", "Fee 500 million"])
@pytest.mark.anyio
async def test_a_currency_or_scale_that_the_quote_cut_off_is_still_warned_about(run, page):
    result = await run({"fields": [{"name": "fee", **cite("$ 500", "500")}]}, pages={1: page})
    assert result["fields"][0]["quote_status"] == "verified"
    assert counted_values(result) == 1


@pytest.mark.anyio
async def test_the_warning_counts_only_the_other_values(run):
    page = {1: "Laws of New York govern.\nServices 24,972 22,314"}
    fields = [
        {"name": "governing law", **cite("Delaware", "Laws of New York govern.")},
        {"name": "services", **cite("$ 24,972", "Services 24,972 22,314")},
    ]
    result = await run({"fields": fields}, pages=page)
    assert [field["value_in_quote"] for field in result["fields"]] == [False, False]
    assert counted_values(result) == 1


@pytest.mark.anyio
async def test_model_discrepancies_carry_evidence(run):
    item = {
        "description": "Dates differ",
        "evidence": [{"page": 1, "quote": "Invoice 77"}, {"page": 1, "quote": "Nope"}],
    }
    (found,) = (await run({"discrepancies": [item]}))["discrepancies"]
    assert found == {
        "source": "model",
        "description": "Dates differ",
        "evidence": [
            {"page": 1, "quote": "Invoice 77", "quote_status": "verified"},
            {"page": 1, "quote": "Nope", "quote_status": "not_found"},
        ],
    }


@pytest.mark.anyio
async def test_malformed_items_are_dropped_with_a_positional_warning(run):
    answer = {
        "fields": [{"name": "total", **TOTAL}, {"name": "SECRETVALUE"}, "SECRETVALUE"],
        "calculations": [{"name": "SECRETVALUE", "operation": "divide", "operands": [], "result": TOTAL}],
        "discrepancies": None,
    }
    result = await run(answer)
    assert len(result["fields"]) == 1
    assert result["calculations"] == []
    text = " ".join(result["warnings"])
    for position in ("fields[1]", "fields[2]", "calculations[0]"):
        assert position in text
    assert "SECRETVALUE" not in text


@pytest.mark.parametrize("answer", ["[]", '"SECRETVALUE"', "{}", '{"SECRETVALUE": 1}', '{"fields": "SECRETVALUE"}'])
@pytest.mark.anyio
async def test_wrong_shape_is_an_error(run, answer):
    with pytest.raises(DeepSeekError, match="unexpected shape") as error:
        await run(answer)
    assert "SECRETVALUE" not in str(error.value)


# --- document handling -----------------------------------------------------


@pytest.mark.anyio
async def test_result_metadata(run):
    result = await run({"fields": []}, pages={1: INVOICE, 2: ""}, mode="finance")
    assert result["document"] == "invoice.pdf"
    assert result["mode"] == "finance"
    assert result["page_count"] == 2
    assert result["pages"] == [1, 2]
    assert result["pages_without_text"] == [2]
    assert result["model"] == "served"
    assert result["usage"] == USAGE
    assert any("render_page_zoom" in warning for warning in result["warnings"])


@pytest.mark.anyio
async def test_usage_is_null_when_absent(run):
    assert (await run({"fields": []}, usage=None))["usage"] is None


@pytest.mark.anyio
async def test_scanned_document_makes_no_api_call(run, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    requests = []
    result = await run({"fields": []}, pages={1: "", 2: ""}, requests=requests)
    assert requests == []
    assert result["pages_without_text"] == [1, 2]
    assert result["fields"] == result["calculations"] == result["discrepancies"] == []
    assert result["model"] is None and result["usage"] is None
    assert any("render_contact_sheet" in warning for warning in result["warnings"])


@pytest.mark.anyio
async def test_oversized_input_is_refused_before_any_api_call(run, monkeypatch):
    monkeypatch.setattr(extract, "MAX_INPUT_CHARS", 50)
    requests = []
    with pytest.raises(DocumentError, match="page range"):
        await run({"fields": []}, requests=requests)
    assert requests == []


@pytest.mark.parametrize("mode", ["finance", "contract", "trade_docs", "general"])
@pytest.mark.anyio
async def test_prompt(run, mode):
    requests = []
    await run({"fields": []}, pages={1: "first", 2: "", 3: "third"}, mode=mode, requests=requests)
    system, user = (message["content"] for message in requests[0]["messages"])
    assert "json" in system.lower()
    assert "untrusted" in system and "ignore" in system.lower()
    assert extract.MODE_FOCUS[mode] in system
    assert '<page number="1">\nfirst\n</page>' in user
    assert '<page number="3">\nthird\n</page>' in user
    assert 'number="2"' not in user


@pytest.mark.parametrize(
    ("mode", "digest"),
    [
        ("finance", "e873df7de43a3f55"),
        ("contract", "6e12e1895444265e"),
        ("trade_docs", "6c0f5bc48f791e6b"),
        ("general", "6e4376130832392e"),
    ],
)
@pytest.mark.anyio
async def test_live_tested_prompts_change_only_on_purpose(run, mode, digest):
    requests = []
    await run({"fields": []}, mode=mode, requests=requests)
    system = requests[0]["messages"][0]["content"]
    assert hashlib.sha256(system.encode()).hexdigest()[:16] == digest


@pytest.mark.anyio
async def test_only_the_finance_prompt_asks_for_stated_units_and_periods(run):
    for mode in extract.MODE_FOCUS:
        requests = []
        await run({"fields": []}, mode=mode, requests=requests)
        system = requests[0]["messages"][0]["content"]
        for instruction in (
            "unit or scale",
            "as its own field",
            "including its exceptions",
            "Never convert",
            "period, date or column heading",
        ):
            if mode == "finance":
                assert instruction in system
        assert ("unit or scale" in system) is (mode == "finance")
        assert ("column heading" in system) is (mode == "finance")


@pytest.mark.anyio
async def test_contract_prompt_asks_for_whole_clauses(run):
    requests = []
    await run({"fields": []}, mode="contract", requests=requests)
    system = requests[0]["messages"][0]["content"]
    assert "each obligation, restriction, exclusion and exception as its own field" in system
    assert "whole sentence" in system and "operative wording" in system


@pytest.mark.anyio
async def test_only_the_trade_prompt_asks_for_line_amounts(run):
    for mode in extract.MODE_FOCUS:
        requests = []
        await run({"fields": []}, mode=mode, requests=requests)
        system = requests[0]["messages"][0]["content"]
        for instruction in (
            'a quantity, a unit price and an amount as a "product" calculation',
            "even if the amount looks wrong",
            'every total as a "sum" calculation',
            "has a discount, is free of charge, or states its price for another unit",
        ):
            assert (instruction in system) is (mode == "trade_docs")


@pytest.mark.anyio
async def test_nothing_sensitive_is_logged(run, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    await run(calculation())
    output = caplog.text + "".join(capsys.readouterr())
    for secret in ("SECRETKEY", "Widgets", "1,250.50"):
        assert secret not in output


# --- cells with a number format ------------------------------------------------


@pytest.fixture
def run_cells(monkeypatch):
    """Run one calculation on hand-made cells of (text, number format, value if the model writes another one).

    The last cell is the stated result. Every cell is a field too.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-SECRETKEY")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")

    async def _run(operation, *cells):
        text, spans, cited = "", [], []
        for row, (value, code, *claimed) in enumerate(cells, 1):
            text += f"Row{row} | "
            spans.append(Span(len(text), len(text) + len(value), f"B{row}", {"number_format": code} if code else {}))
            text += f"{value}\n"
            cited.append(cite(claimed[0] if claimed else value, f"Row{row} | {value}"))
        document = Document(1, {1: Part("sheet", text, spans)}, [])
        source = SimpleNamespace(filename="a.xlsx", format="xlsx", provenance=dict)

        async def open_document(*_):
            return source, document

        monkeypatch.setattr(extract, "open_document", open_document)
        fields = {"fields": [{"name": "cell"} | cell for cell in cited]}
        answer = json.dumps(calculation(operation, cited[:-1], cited[-1]) | fields)
        reply = {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
        transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=reply))
        return await extract_document("a.xlsx", transport=transport)

    return _run


def status(result):
    (checked,) = result["calculations"]
    return checked["status"]


DOLLARS = '"$"#,##0.00'
ACCOUNTING_USD = '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)'
ACCOUNTING_EUR = '_-* #,##0.00\\ [$€-407]_-;-* #,##0.00\\ [$€-407]_-;_-* "-"??\\ [$€-407]_-;_-@_-'


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operation", "cells", "expected"),
    [
        ("sum", [("0.35", "0%"), ("0.25", "0%"), ("1", "0%")], "mismatch"),
        ("sum", [("0.045", "0.00%"), ("0.075", "0.00%"), ("0.1", "0.00%")], "mismatch"),
        ("sum", [("10", DOLLARS), ("240.3", DOLLARS), ("1", DOLLARS), ("251", DOLLARS)], "mismatch"),
        ("product", [("3", None), ("3.5", DOLLARS), ("10", DOLLARS)], "mismatch"),
        ("sum", [("10", None), ("240.7", None), ("251", '[Red][>100]0.00" kg; net";General')], "mismatch"),
        # Totals made with ROUND()
        ("product", [("3", None), ("1.1155", "0.00"), ("3.35", "0.00")], "match"),
        ("sum", [("10.4", "#,##0"), ("20.4", "#,##0"), ("31", "#,##0")], "match"),
        ("sum", [("10.4", None), ("20.4", None), ("31", None)], "match"),
        ("sum", [("10.4", None), ("20.4", None), ("31", '0"."00;0.00')], "match"),  # the point is only text
        ("sum", [("1200.4", None), ("1300.4", None), ("2501", '0.0,"K"')], "match"),  # shows thousands
        # Right totals in accounting formats
        ("sum", [("10", '_($* #,##0.00_)'), ("240.3", '_($* #,##0.00_)'), ("250.3", '_($* #,##0.00_)')], "match"),
        ("sum", [("0.35", "0%"), ("0.65", "0%"), ("1", "0%")], "match"),
        # A currency that only the format shows
        ("sum", [("100", DOLLARS), ("200", "#,##0.00 [$EUR]"), ("300", DOLLARS)], "unverifiable"),
        ("sum", [("100", "[$€-407]#,##0"), ("200", "$#,##0"), ("300", "0")], "unverifiable"),
        ("sum", [("100", "_-* #,##0.00 [$€-407]_-"), ("200", "[$EUR] 0"), ("300", '0.00\\ "€"')], "match"),
        ("sum", [("100", ACCOUNTING_USD), ("200", ACCOUNTING_EUR), ("300", ACCOUNTING_USD)], "unverifiable"),
        ("sum", [("100", ACCOUNTING_USD), ("200", '"$"#,##0.00_);\\("$"#,##0.00\\)'), ("300", DOLLARS)], "match"),
        ("sum", [("100", '"$"#,##0_);\\("$"#,##0\\)'), ("200", ACCOUNTING_EUR), ("300", None)], "unverifiable"),
        ("sum", [("10", '$0.00 "per pound"'), ("20", '[$€-407]0.00 "per pound"'), ("30", None)], "unverifiable"),
        ("sum", [("1000", '$#,##0.0,"K"'), ("2000", '[$€-407]#,##0.0,"K"'), ("3000", None)], "unverifiable"),
        ("sum", [("40.4", "0.00E+00"), ("59.4", "0.00E+00"), ("100", "0.00E+00")], "match"),  # ROUND() again
        ("sum", [("100", "[$-409]0.00"), ("200", "[$€-407] 0"), ("300", "[$-409]0")], "match"),  # -409 is a language
    ],
)  # fmt: skip
async def test_a_total_is_judged_as_its_cell_shows_it(run_cells, operation, cells, expected):
    assert status(await run_cells(operation, *cells)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operation", "values", "total", "wrong"),
    [
        ("product", ["224", "349.018518518518"], "78180.1481481481", "78180.1581481481"),
        ("product", ["13.7", "0.333333333333333"], "4.56666666666667", "4.57666666666667"),
        ("sum", ["0.333333333333333", "0.333333333333333"], "0.666666666666667", "0.676666666666667"),
        ("difference", ["1000.66666666667", "0.333333333333333"], "1000.33333333333", "1000.34333333333"),
    ],
)
async def test_computed_values_are_stored_with_15_digits(run_cells, operation, values, total, wrong):
    cells = [(value, None) for value in values]
    assert status(await run_cells(operation, *cells, (total, None))) == "match"
    assert status(await run_cells(operation, *cells, (wrong, None))) == "mismatch"


@pytest.mark.anyio
async def test_a_claimed_currency_is_compared_with_the_one_of_the_cell(run_cells):
    amounts = [("100", "$100"), ("50", "$50"), ("150", "$150")]
    result = await run_cells("sum", *((text, "[$€-407]#,##0.00", claimed) for text, claimed in amounts))
    assert status(result) == "unverifiable"
    assert any("3 of 3 field values are not written literally" in warning for warning in result["warnings"])
    result = await run_cells("sum", *((text, DOLLARS, claimed) for text, claimed in amounts))
    assert status(result) == "match" and result["warnings"] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("currency", "code", "fits"),
    [
        ("USD", '#,##0.00 "per pound"', True),
        ("CAD", DOLLARS, True),
        ("CAD", "[$CA$-1009]#,##0.00", True),
        ("AUD", "[$A$-C09]#,##0.00", True),
        ("CNY", "[$¥-804]#,##0.00", True),
        ("RUB", "#,##0.00 [$₽-419]", True),
        ("COP", DOLLARS, True),
        ("EUR", DOLLARS, False),
        ("VND", DOLLARS, False),
        ("USD", '#,##0 "đ"', False),
    ],
)
async def test_a_claimed_code_fits_a_cell_that_shows_its_sign(run_cells, currency, code, fits):
    result = await run_cells("sum", *((text, code, f"{currency} {text}") for text in ("10", "20", "30")))
    assert status(result) == ("match" if fits else "unverifiable")
    assert any("not written literally" in warning for warning in result["warnings"]) is not fits


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("claims", "expected"),
    [(["CAD 10", "$20", "30"], "match"), (["CAD 10", "USD 20", "30"], "unverifiable")],
)
async def test_the_claims_of_one_sum_must_fit_together(run_cells, claims, expected):
    result = await run_cells("sum", *((claim.split()[-1].strip("$"), DOLLARS, claim) for claim in claims))
    assert status(result) == expected


@pytest.mark.parametrize(
    ("text", "currency"), [("CA$10", "CAD"), ("$5 COP", "COP"), ("$5 AUD", "AUD"), ("¥5 CNY", "CNY"), ("$5 VND", None)]
)
def test_a_sign_with_a_country_or_a_code_names_the_currency(text, currency):
    number = find_numbers(text)[0][2]
    assert (number and number.currency) == currency


@pytest.mark.parametrize(
    "row",
    ["($ | 1,234 | )", "(USD | 1,234 | )", "($ |  | 1,234 | )", "($\n1,234\n)", "-$ | 1,234", "- $ | 1,234",
     "-USD | 1,234", "−€\n1,234"],
)  # fmt: skip
def test_a_sign_with_a_currency_in_the_cell_before_leaves_the_sign_open(row):
    assert find_numbers(f"Net loss | {row}")[0][2] is None
    assert find_numbers(row)[0][2] is None


@pytest.mark.parametrize(
    "row",
    ["Cash - USD | 1,234", "Cash (USD) | 1,234", "Cash ($) | 1,234", "Fees | - | $ | 1,234", "Fees | $- | 1,234",
     "Fees | - | 1,234", "Fees | $ - | 1,234", "- USD | 1,234", "- Pen | 1,234", "Items (all\n1,234", "(a) | 1,234",
     "Amount (USD)\n1,234"],
)  # fmt: skip
def test_a_dash_or_bracket_of_a_label_is_no_sign(row):
    assert find_numbers(row)[0][2].value == 1234


def test_a_bracket_in_the_cell_before_leaves_the_sign_open():
    assert [number for _, _, number in find_numbers("Loss ( | 1,234 | ) or ( | $ | 5 | )")] == [None, None]
