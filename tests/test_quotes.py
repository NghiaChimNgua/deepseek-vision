"""Tests for deepseek_vision.quotes."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from deepseek_vision import quotes
from deepseek_vision.pdf import extract_pages
from deepseek_vision.quotes import verify_quote
from fixtures import make_contract_pdf, make_finance_pdf


# ---------------------------------------------------------------------------
# Status tests: verified, wrong_page, not_found, no_text
# ---------------------------------------------------------------------------


def test_verify_quote_all_statuses() -> None:
    pages = {
        1: "Payment is due within 30 days (Net 30).",
        2: "Late interest applies after 45 days.",
        3: "",
    }

    # verified without claimed page
    res = verify_quote("Net 30", pages)
    assert res["quote"] == "Net 30"
    assert res["status"] == "verified"
    assert res["claimed_page"] is None
    assert len(res["matches"]) == 1
    m = res["matches"][0]
    assert m["page"] == 1
    assert pages[1][m["start"] : m["end"]] == "Net 30"

    # verified with matching claimed page
    res_claimed = verify_quote("Net 30", pages, page=1)
    assert res_claimed["status"] == "verified"
    assert res_claimed["claimed_page"] == 1
    assert len(res_claimed["matches"]) == 1
    assert res_claimed["matches"][0]["page"] == 1

    # wrong_page when found on a different page
    res_wrong = verify_quote("45 days", pages, page=1)
    assert res_wrong["status"] == "wrong_page"
    assert res_wrong["claimed_page"] == 1
    assert len(res_wrong["matches"]) == 1
    assert res_wrong["matches"][0]["page"] == 2
    assert pages[2][res_wrong["matches"][0]["start"] : res_wrong["matches"][0]["end"]] == "45 days"

    # wrong_page even when claimed page has empty text, if found elsewhere
    res_wrong_from_empty = verify_quote("45 days", pages, page=3)
    assert res_wrong_from_empty["status"] == "wrong_page"
    assert res_wrong_from_empty["claimed_page"] == 3
    assert res_wrong_from_empty["matches"][0]["page"] == 2

    # no_text when claimed page is empty and not found elsewhere
    res_no_text_claimed = verify_quote("nonexistent phrase", pages, page=3)
    assert res_no_text_claimed == {
        "quote": "nonexistent phrase",
        "status": "no_text",
        "claimed_page": 3,
        "matches": [],
    }

    # not_found, not no_text, when the claimed page is not one of the given pages
    for missing_page in (99, 0, -1):
        res_missing_page = verify_quote("nonexistent phrase", pages, page=missing_page)
        assert res_missing_page["status"] == "not_found"
        assert res_missing_page["matches"] == []

    # no_text when all pages are empty (or pages dict is empty) and no page claimed
    assert verify_quote("anything", {1: "", 2: "   \n\t"})["status"] == "no_text"
    assert verify_quote("anything", {})["status"] == "no_text"

    # not_found when searchable text exists
    res_nf = verify_quote("90 days", pages, page=1)
    assert res_nf == {
        "quote": "90 days",
        "status": "not_found",
        "claimed_page": 1,
        "matches": [],
    }


def test_verify_quote_empty_or_whitespace_quote_is_not_found() -> None:
    pages = {1: "Some text"}
    empty_pages = {1: ""}
    for q in ("", "   ", "\n\t  ", "\u00ad"):
        for pg_map in (pages, empty_pages):
            res = verify_quote(q, pg_map)
            assert res["status"] == "not_found"
            assert res["matches"] == []


# ---------------------------------------------------------------------------
# Normalization & exact offsets into original page text
# ---------------------------------------------------------------------------


def test_offsets_into_original_text_with_normalizations() -> None:
    # Whitespace runs
    p_ws = "Subtotal:\n   $21,000.00  total"
    res = verify_quote("Subtotal: $21,000.00", {1: p_ws}, page=1)
    assert res["status"] == "verified"
    m = res["matches"][0]
    assert p_ws[m["start"] : m["end"]] == "Subtotal:\n   $21,000.00"

    # Unicode compatibility forms: ligatures, fullwidth, decomposed accent
    p_uni = "The \ufb01nal \ufb02ow at caf\u0065\u0301 costs \uff11\uff10\uff10."
    res_uni = verify_quote("final flow at caf\u00e9 costs 100", {1: p_uni}, page=1)
    assert res_uni["status"] == "verified"
    m = res_uni["matches"][0]
    assert p_uni[m["start"] : m["end"]] == "\ufb01nal \ufb02ow at caf\u0065\u0301 costs \uff11\uff10\uff10"

    # Curly single and double quotes
    p_quotes = "Provider\u2019s \u201cNet 30\u201d \u2018standard\u2019 clause"
    res_q = verify_quote("Provider's \"Net 30\" 'standard' clause", {1: p_quotes})
    assert res_q["status"] == "verified"
    m = res_q["matches"][0]
    assert p_quotes[m["start"] : m["end"]] == p_quotes

    # Dash variants (en-dash, em-dash, figure dash, Unicode minus)
    p_dash = "Term 2026\u20132028 \u2014 balance \u2212500.00"
    res_d = verify_quote("Term 2026-2028 - balance -500.00", {1: p_dash})
    assert res_d["status"] == "verified"
    m = res_d["matches"][0]
    assert p_dash[m["start"] : m["end"]] == p_dash

    # Soft hyphens (mid-line and end-of-line)
    p_shy = "Monthly pay\u00adment and ter\u00ad\nmination"
    res_shy = verify_quote("Monthly payment and termination", {1: p_shy})
    assert res_shy["status"] == "verified"
    m = res_shy["matches"][0]
    assert p_shy[m["start"] : m["end"]] == p_shy

    # End-of-line hyphenation (LF and CRLF with indentation)
    p_eol = "The agree-\nment permits early termi-\r\n  nation."
    res_eol = verify_quote("agreement permits early termination", {1: p_eol})
    assert res_eol["status"] == "verified"
    m = res_eol["matches"][0]
    assert p_eol[m["start"] : m["end"]] == "agree-\nment permits early termi-\r\n  nation"


def test_eol_hyphen_between_digits_does_not_merge_numbers() -> None:
    text = "Range is 100-\n200 units."
    assert verify_quote("100200", {1: text})["status"] == "not_found"


def test_multiple_matches_sorted_with_exact_offsets() -> None:
    pages = {
        2: "Net 30 applies here.",
        1: "First Net 30 and second Net 30.",
    }
    res = verify_quote("Net 30", pages)
    assert res["status"] == "verified"
    assert [(m["page"], pages[m["page"]][m["start"] : m["end"]]) for m in res["matches"]] == [
        (1, "Net 30"),
        (1, "Net 30"),
        (2, "Net 30"),
    ]
    assert res["matches"][0]["start"] < res["matches"][1]["start"]

    # Claiming page 2 returns verified with page-2 matches
    res_p2 = verify_quote("Net 30", pages, page=2)
    assert res_p2["status"] == "verified"
    assert res_p2["claimed_page"] == 2
    assert [m["page"] for m in res_p2["matches"]] == [2]


# ---------------------------------------------------------------------------
# Case-sensitivity, non-fuzziness, and word/number boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quote,page_text",
    [
        # Case sensitivity
        ("Net 30", "net 30"),
        ("Net 30", "NET 30"),
        ("Delaware", "delaware"),
        # Changed digit, sign, decimal point, word
        ("$23,480.00", "Total Due: $23,481.00"),
        ("100", "Balance: -100"),
        ("100", "Balance: +100"),
        ("100", "Credit: -$100"),
        ("$100", "Credit: -$100"),
        ("-100", "Balance: +100"),
        ("100.50", "Total: 10050"),
        ("100.50", "Total: 100.55"),
        ("30 days", "45 days"),
        # Middle of a number
        ("100", "Amount: 1,100"),
        ("100", "Amount: 100.50"),
        ("100", "Amount: 1000"),
        ("100", "Amount: 2100"),
        ("100", "Amount: 100,000"),
        ("100", "Factor: 0.100"),
        ("50", "Amount: 100.50"),
        ("50", "Rate: .50"),
        ("100.", "Amount: 100.50"),
        (".50", "Amount: 100.50"),
        ("1", "Amount: 1,100"),
        ("1,000", "Amount: 1,000,000"),
        # Middle of a word / identifier
        ("Net", "Network outage"),
        ("cat", "concatenate"),
        ("cat", "cats"),
        ("cat", "cat_1"),
        ("100", "Model A100"),
        ("100", "100px"),
    ],
)
def test_near_misses_and_mid_token_matches_fail(quote: str, page_text: str) -> None:
    res = verify_quote(quote, {1: page_text}, page=1)
    assert res["status"] == "not_found", f"Expected not_found for {quote!r} in {page_text!r}, got {res}"
    assert res["matches"] == []


@pytest.mark.parametrize(
    "quote,page_text,expected_slice",
    [
        ("100", "Total is 100.", "100"),
        ("100", "Qty: 100, price: 200", "100"),
        ("100", "Items (100) shipped", "100"),
        ("100", "Cost: $100 each", "100"),
        ("100", "First 1,100 then 100 exact", "100"),
        ("$1,250.00", "Unit Price: $1,250.00.", "$1,250.00"),
        ("-100", "Adjustment: -100.", "-100"),
    ],
)
def test_valid_number_boundary_matches(quote: str, page_text: str, expected_slice: str) -> None:
    res = verify_quote(quote, {1: page_text}, page=1)
    assert res["status"] == "verified"
    assert len(res["matches"]) == 1
    m = res["matches"][0]
    assert page_text[m["start"] : m["end"]] == expected_slice
    if "1,100" in page_text:
        assert m["start"] > page_text.index("1,100")


def test_verify_quote_against_extracted_fixture_pdfs(tmp_path: Path) -> None:
    fin = make_finance_pdf(tmp_path / "fin.pdf")
    _, fin_pages, _ = extract_pages(fin)
    res_fin = verify_quote("Total Due: $23,480.00", fin_pages, page=2)
    assert res_fin["status"] == "verified"
    m = res_fin["matches"][0]
    assert fin_pages[2][m["start"] : m["end"]] == "Total Due: $23,480.00"

    # Wrong page check on real extracted PDF
    res_wrong = verify_quote("Total Due: $23,480.00", fin_pages, page=1)
    assert res_wrong["status"] == "wrong_page"
    assert res_wrong["matches"][0]["page"] == 2

    # Contract fixture
    con = make_contract_pdf(tmp_path / "con.pdf")
    _, con_pages, _ = extract_pages(con)
    assert verify_quote("within 30 days of the invoice date (Net 30)", con_pages, page=1)["status"] == "verified"
    assert verify_quote("payable on Net 45 terms", con_pages, page=2)["status"] == "verified"


@pytest.mark.parametrize(
    ("quote", "status"),
    [
        ("a long-term plan", "verified"),
        ("a longterm plan", "verified"),
        ("a well-known, long", "not_found"),
        ("term plan-B", "not_found"),
    ],
)
def test_eol_hyphen_may_belong_to_the_word(quote: str, status: str) -> None:
    page = "a well-known, long-\nterm plan-B, a long-\r\nterm plan"
    result = verify_quote(quote, {1: page}, 1)
    assert result["status"] == status
    for match in result["matches"]:
        assert page[match["start"] : match["end"]] == "a long-\r\nterm plan"


@pytest.mark.parametrize(
    "quote",
    [
        "this agreement on long-term and well-known terms",
        "this agreement on longterm and wellknown terms",
        "this agree-ment on longterm and well-known terms",
        "agree-\nment on long-term",
    ],
)
def test_several_line_end_hyphens_of_mixed_kinds(quote: str) -> None:
    page = "sign this agree-\r\nment on long-\r\nterm and well-\r\nknown terms"
    assert verify_quote(quote, {1: page}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("a well-known term", "a wellknown term"),
        ("a wellknown term", "a well-known term"),
        ("from 10-\n20 people", "1020"),
        ("sign this agree-\nment", "this agree"),
        ("sign this agree-\nment", "ment"),
    ],
)
def test_hyphens_are_exact_except_at_line_ends_between_letters(page: str, quote: str) -> None:
    assert verify_quote(quote, {1: page}, 1)["status"] == "not_found"


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("area 10\u00b2 total", "102"),
        ("area 10\u00b2 total", "10"),
        ("rate 10\u207b\u00b2 total", "10-2"),
        ("rate 10\u207b\u00b2 total", "10"),
        ("water H\u2082O", "H2O"),
        ("item \u2460 here", "item 1 here"),
        ("about 1\u00bd cups", "11/2"),
        ("about 1\u00bd cups", "11\u20442"),
        ("about 1\u00bd cups", "1"),
        ("floor 30 \u33a1 total", "30 m2"),
    ],
)
def test_superscripts_and_fractions_are_not_ordinary_digits(page: str, quote: str) -> None:
    assert verify_quote(quote, {1: page}, 1)["status"] == "not_found"
    assert verify_quote(page, {1: page}, 1)["status"] == "verified"


def test_fullwidth_digits_still_match_ascii() -> None:
    assert verify_quote("Total 1,234", {1: "Total \uff11,\uff12\uff13\uff14"}, 1)["status"] == "verified"


def test_each_page_is_normalized_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    original = quotes._group_and_fold
    monkeypatch.setattr(quotes, "_group_and_fold", lambda text: calls.append(text) or original(text))
    page = "a page that only this caching test uses"
    for number in range(5):
        verify_quote(f"absent {number}", {1: page}, 1)
    assert calls.count(page) == 1


@pytest.mark.parametrize(
    ("quote", "status"),
    [("\ufffe", "not_found"), (" \ufffe\ufffe ", "not_found"), ("this agree\ufffement", "verified")],
)
def test_marker_character_in_a_quote_is_ignored(quote: str, status: str) -> None:
    # Such a quote once matched the empty string and searched forever.
    assert verify_quote(quote, {1: "sign this agreement"}, 1)["status"] == status


def test_ordinary_line_break_is_only_whitespace() -> None:
    page = "any invoice\nremaining unpaid"
    assert verify_quote("any invoice remaining", {1: page}, 1)["status"] == "verified"
    assert verify_quote("any invoice-remaining", {1: page}, 1)["status"] == "not_found"
    assert verify_quote("any invoiceremaining", {1: page}, 1)["status"] == "not_found"


# A sign belongs to its amount: a quote that starts or ends inside a signed amount must not verify.
SIGNED = [
    ("Net Loss: ($500.00)", ["$500.00", "500.00"]),
    ("Net Loss: ( $ 500.00 )", ["$ 500.00", "500.00"]),
    ("Net Loss: (USD 500)", ["USD 500", "500"]),
    ("Net Loss (500 USD)", ["500 USD", "500"]),
    ("Net loss (1,500) (900)", ["1,500", "900"]),
    ("Loss (500)\nof which tax", ["500"]),
    ("Balance: -\u20ab500", ["\u20ab500", "500"]),
    ("Balance: -\u20b9500", ["\u20b9500", "500"]),
    ("Balance: -USD 500", ["USD 500", "500"]),
    ("Balance: -USD 500 net", ["USD 500 net"]),
    ("Balance: USD -500", ["500"]),
    ("Balance: USD-500", ["500"]),
    ("Balance: -US$500", ["$500", "500"]),
    ("Balance: \u2212 $ 500", ["$ 500", "500"]),
    ("Balance: - 500", ["500"]),
    ("Balance - 500", ["500"]),
    ("Balance: - 500 units", ["500", "500 units"]),
    ("- 500", ["500"]),
    ("Balance 100\n- 500\nTotal", ["500"]),
    ("Balance: + 500", ["500"]),
    ("Balance: 500-", ["500", "Balance: 500"]),
    ("Balance: 500- net", ["500"]),
    ("Balance: 500-\nTotal 20", ["500"]),
    ("Balance: 500-\n200-", ["500", "200"]),
    ("Refund -MXN 500.00", ["MXN 500.00", "500.00"]),
    ("Refund -RM 500.00", ["RM 500.00", "500.00"]),
    ("Refund -Rs. 500.00", ["Rs. 500.00", "500.00"]),
    ("Loss (MXN 500.00)", ["MXN 500.00", "500.00"]),
    ("Loss (RM 700.00)", ["RM 700.00", "700.00", "Loss (RM 700.00", "(RM 700.00", "RM 700.00)", "700.00)"]),
    ("Loss (Rs. 500.00)", ["Rs. 500.00", "500.00"]),
    ("Loss (500)", ["500", "Loss (500", "(500", "500)"]),
    ("Net loss (1,500) (900)", ["(1,500) (900", "1,500) (900)"]),
    ("Credit 500 USD-", ["500 USD", "500", "Credit 500 USD"]),
    ("Credit 500\u20ac-", ["500\u20ac", "500", "Credit 500\u20ac"]),
    ("Credit 500$-", ["500$", "500"]),
    ("Credit 500 RM-", ["500 RM", "500"]),
    ("Credit 500 Rs.-", ["500 Rs.", "500"]),
    ("Credit 900.00 USD- net", ["900.00 USD", "900.00"]),
    ("Adjustment 1,000.00 EUR -200.00 EUR", ["200.00 EUR", "200.00"]),
    ("Adjustment 1,000.00 MXN -200.00 MXN", ["200.00 MXN", "200.00"]),
    ("Adjustment 1,000.00\u20ac -200.00\u20ac", ["200.00\u20ac", "200.00"]),
]


@pytest.mark.parametrize(("page", "quote"), [(page, quote) for page, quotes_ in SIGNED for quote in quotes_])
def test_quote_that_drops_a_sign_is_not_found(page: str, quote: str) -> None:
    assert verify_quote(quote, {1: page}, 1)["status"] == "not_found"


@pytest.mark.parametrize("page", [page for page, _ in SIGNED])
def test_quote_that_keeps_the_sign_is_verified(page: str) -> None:
    assert verify_quote(page, {1: page}, 1)["status"] == "verified"


def test_every_shared_currency_code_guards_signs_and_brackets() -> None:
    from deepseek_vision import extract

    assert extract.CURRENCY_CODES is quotes.CURRENCY_CODES
    assert len(quotes.CURRENCY_CODES) > 100
    for code in (*quotes.CURRENCY_CODES, "RM", "Rs."):
        # Leading minus
        lead_page = f"Refund -{code} 500"
        assert verify_quote(f"{code} 500", {1: lead_page}, 1)["status"] == "not_found", code
        assert verify_quote("500", {1: lead_page}, 1)["status"] == "not_found", code
        assert verify_quote(f"-{code} 500", {1: lead_page}, 1)["status"] == "verified", code
        # Accounting brackets (before and after amount)
        br_before = f"Loss ({code} 500)"
        assert verify_quote(f"{code} 500", {1: br_before}, 1)["status"] == "not_found", code
        assert verify_quote("500", {1: br_before}, 1)["status"] == "not_found", code
        assert verify_quote(f"({code} 500)", {1: br_before}, 1)["status"] == "verified", code
        br_after = f"Loss (500 {code})"
        assert verify_quote(f"500 {code}", {1: br_after}, 1)["status"] == "not_found", code
        assert verify_quote("500", {1: br_after}, 1)["status"] == "not_found", code
        assert verify_quote(f"(500 {code})", {1: br_after}, 1)["status"] == "verified", code
        # Trailing minus after currency
        trail_page = f"Credit 500 {code}-"
        assert verify_quote(f"500 {code}", {1: trail_page}, 1)["status"] == "not_found", code
        assert verify_quote("500", {1: trail_page}, 1)["status"] == "not_found", code
        assert verify_quote(f"500 {code}-", {1: trail_page}, 1)["status"] == "verified", code
    for sym in ("$", "US$", "\u20ac", "\u00a3", "\u00a5", "\u0e3f", "\u20ab", "\u20b9", "\u20b1"):
        assert verify_quote(f"{sym}500", {1: f"Refund -{sym}500"}, 1)["status"] == "not_found", sym
        assert verify_quote(f"{sym}500", {1: f"Loss ({sym}500)"}, 1)["status"] == "not_found", sym
        assert verify_quote(f"500{sym}", {1: f"Credit 500{sym}-"}, 1)["status"] == "not_found", sym
        assert verify_quote("500", {1: f"Credit 500{sym}-"}, 1)["status"] == "not_found", sym
        assert verify_quote(f"500{sym}-", {1: f"Credit 500{sym}-"}, 1)["status"] == "verified", sym


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("ALL 500 units shipped", "ALL 500 units"),
        ("ALL 500 units shipped", "500 units"),
        ("the TOP 500 companies", "TOP 500"),
        ("the TOP 500 companies", "500 companies"),
        ("500 ALL-day passes", "500 ALL"),
        ("500 ALL-day passes", "500"),
        ("a TOP-10 list", "TOP-10"),
        ("Items:\n- ALL 500 units", "ALL 500 units"),
        ("Pay in USD. 500 units", "500 units"),
        ("Total (USD) 500", "500"),
        ("500 USD - 600 USD", "500 USD"),
        ("500 USD - 600 USD", "600 USD"),
        ("from 10 USD-20 USD", "10 USD"),
        ("from 10 RM - 20 RM", "20 RM"),
        ("from 10 Rs. - 20 Rs.", "20 Rs."),
        ("RM 500 paid", "RM 500"),
        ("Rs. 500 paid", "Rs. 500"),
        ("500 units (40 cartons)", "(40 cartons"),
        ("500 units (40 cartons)", "40 cartons)"),
        ("terms (Net 30) apply", "(Net 30"),
        ("terms (Net 30) apply", "Net 30)"),
        ("Margin (8.5%)", "8.5%"),
    ],
)
def test_ordinary_quotes_near_currency_words_still_verify(page: str, quote: str) -> None:
    assert verify_quote(quote, {1: page}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("from 10 - 100 units", "100"),
        ("from 10 - 100 units", "10"),
        ("from 10-100 units", "100"),
        ("from 10-100 units", "10"),
        ("from $10 - $100 each", "$100"),
        ("from 10% - 20% off", "20%"),
        ("from 10 USD - 20 USD", "20 USD"),
        ("from 10 USD-20 USD", "20 USD"),
        ("from 10 MXN - 20 MXN", "20 MXN"),
        ("Items:\n- 500 units\n- 20 boxes", "500 units"),
        ("Items:\n- 500 units\n- 20 boxes", "20"),
        ("Fees:\n- $500 per month", "$500"),
        ("terms (Net 30) apply", "Net 30"),
        ("terms (Net 30) apply", "30"),
        ("500 units (40 cartons)", "40 cartons"),
        ("500 units (40 cartons)", "40"),
        ("within thirty (30) days", "30"),
        ("Sales Tax (8%): $1,680.00", "8%"),
        ("invoice CI-2026-4410", "4410"),
        ("a 30-day period", "30"),
        ("Total ($500.00) and $500.00", "$500.00"),
    ],
)
def test_dashes_and_brackets_that_are_not_signs(page: str, quote: str) -> None:
    result = verify_quote(quote, {1: page}, 1)
    assert result["status"] == "verified"
    assert [page[match["start"] : match["end"]] for match in result["matches"]] == [quote]


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("a 30-\nday period", "30-day"),
        ("a 30-\r\n  day period", "a 30-day period"),
        ("a 30-\nday period", "30- day"),
        ("a 30-\nday period", "30-\nday"),
        ("the COVID-\n19 clause", "COVID-19"),
        ("invoice CI-2026-\n4410", "CI-2026-4410"),
        ("invoice CI-\n2026-4410", "CI-2026-4410"),
        ("from 10-\n20 people", "10-20"),
    ],
)
def test_line_end_hyphen_next_to_a_digit_is_kept(page: str, quote: str) -> None:
    (match,) = verify_quote(quote, {1: page}, 1)["matches"]
    assert "".join(page[match["start"] : match["end"]].split()) == "".join(quote.split())


@pytest.mark.parametrize("quote", ["1020", "10 20", "30day", "30 day", "-20"])
def test_line_end_hyphen_next_to_a_digit_is_never_dropped(quote: str) -> None:
    assert verify_quote(quote, {1: "from 10-\n20 people in a 30-\nday period"}, 1)["status"] == "not_found"


@pytest.mark.parametrize("char", ["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"])
def test_zero_width_characters_are_ignored(char: str) -> None:
    page = f"{char}The Sup{char}plier pays{char} within a 30-{char}\nday period"
    (match,) = verify_quote("Supplier pays within a 30-day", {1: page}, 1)["matches"]
    assert page[match["start"] : match["end"]] == page[page.index("Sup") : page.index(" period")]
    assert verify_quote(f"The Supp{char}lier", {1: page}, 1)["status"] == "verified"
    assert verify_quote("Sup", {1: page}, 1)["status"] == "not_found"
    assert verify_quote(char, {1: page}, 1)["status"] == "not_found"


def test_modifier_letter_apostrophe() -> None:
    assert verify_quote("Supplier's fee", {1: "Supplier\u02bcs fee"}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("page", "quote", "status"),
    [
        ("a" * 200_000, "a" * 100_000, "not_found"),
        ("aa " * 60_000, "aa " * 30_000 + "b", "not_found"),
        ("aa " * 60_000, "aa " * 30_000, "verified"),
        ("short page", "lorem ipsum " * 10_000, "not_found"),
    ],
)
def test_long_quotes_are_fast(page: str, quote: str, status: str) -> None:
    started = time.process_time()
    assert verify_quote(quote, {1: page}, 1)["status"] == status
    assert time.process_time() - started < 10  # some of these once took minutes


LOSSES = ["(1,234 | )", "(1,234 |  | )", "( | 1,234 | )", "$( | 1,234 | )", "( | $ | 1,234 | )", "(1,234 | USD | )"]


@pytest.mark.parametrize("loss", LOSSES)
def test_accounting_brackets_may_stand_in_other_cells(loss: str) -> None:
    page = f"Revenue | $ | 5,000\nNet loss | $ | {loss}"
    assert verify_quote("1,234", {1: page}, 1)["status"] == "not_found"
    assert verify_quote("1,234 | )", {1: page}, 1)["status"] == "not_found"
    assert verify_quote(loss, {1: page}, 1)["status"] == "verified"
    assert verify_quote(f"Net loss | $ | {loss}", {1: page}, 1)["status"] == "verified"
    assert verify_quote("5,000", {1: page}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("loss", "quotes"),
    [
        (
            "( | $ | 1,234 | )",
            ["$ | 1,234 | )", "$ | 1,234", "| $ | 1,234 | )", "| 1,234 | )", "| 1,234", "( | $ | 1,234"],
        ),
        ("($ | 1,234 | )", ["($ | 1,234", "$ | 1,234 | )", "$ | 1,234", "| 1,234 | )", "| 1,234"]),
        ("(USD | 1,234 | )", ["USD | 1,234 | )", "USD | 1,234", "(USD | 1,234"]),
        ("( | 1,234 | )", ["| 1,234 | )", "| 1,234"]),
        ("-$ | 1,234", ["$ | 1,234", "| 1,234"]),
        ("-USD | 1,234", ["USD | 1,234", "| 1,234"]),
    ],
)
def test_a_quote_that_cuts_a_sign_or_bracket_off_an_amount_is_not_found(loss: str, quotes: list[str]) -> None:
    page = f"Net loss | {loss}"
    assert [quote for quote in quotes if verify_quote(quote, {1: page}, 1)["status"] != "not_found"] == []
    assert verify_quote(loss, {1: page}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("Cash | - | 1,234", "| 1,234"),
        ("Cash | - | $ | 1,234", "$ | 1,234"),
        ("Cash|-|1,234", "|1,234"),
        ("Cash|-|$|1,234", "|$|1,234"),
        ("Cash ($) | 1,234", "| 1,234"),
        ("Cash - USD | 1,234", "USD | 1,234"),
        ("Cash - $ | 1,234", "$ | 1,234"),
        ("- USD | 1,234", "USD | 1,234"),
        ("Cash | $ | 1,234", "$ | 1,234"),
        ("Cash | - | 1,234", "1,234"),  # a dash for "nothing"
        ("Cash | - | 1,234 | )", "1,234"),
        ("(a) | 1,234 | (b)", "1,234"),
        ("Note (3) | 1,234 | 5,000", "1,234"),
    ],
)
def test_other_cells_do_not_change_an_amount(page: str, quote: str) -> None:
    assert verify_quote(quote, {1: page}, 1)["status"] == "verified"


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("5,," * 66_000, "5"),
        ("5.." * 66_000, "5"),
        ("Total 5\na" + "\u0301\u0316" * 99_500, "Total 5"),
        ("5 " + "| " * 99_000, "|"),
    ],
)
def test_hostile_text_does_not_take_quadratic_time(page: str, quote: str) -> None:
    started = time.process_time()
    verify_quote(quote, {1: page}, 1)
    assert time.process_time() - started < 2  # these took 8 seconds to minutes


def test_accents_are_still_folded() -> None:
    assert (
        verify_quote("H\u1ee3p \u0111\u1ed3ng", {1: "Ho\u031b\u0323p \u0111o\u0302\u0300ng"}, 1)["status"] == "verified"
    )


def test_every_page_stays_known_until_the_end_of_the_call() -> None:
    pages = {number: f"heading {number}" for number in range(1, 3001)}
    quotes._normalize_page.cache_clear()
    with quotes.page_cache():
        for _ in range(2):
            assert verify_quote("absent", pages)["status"] == "not_found"
        assert quotes._normalize_page.cache_info().misses == 3000
    assert quotes._normalize_page.cache_info().currsize == 0


# ---------------------------------------------------------------------------
# match_context: the words around a match
# ---------------------------------------------------------------------------


def context_of(page: str, quote: str, **limits: int) -> dict:
    match = verify_quote(quote, {1: page})["matches"][0]
    return quotes.match_context(page, match["start"], match["end"], **limits)


def hints(page: str, quote: str) -> list[str]:
    """Such as ["not before"], read back from the warning."""
    warning = context_of(page, quote)["condition_warning"]
    return [] if warning is None else [f"{word} {side}" for word, side in re.findall(r'"([^"]+)" \((\w+)\)', warning)]


def test_context_is_cut_at_words_and_matched_text_is_the_original() -> None:
    page = "A" * 30 + " " + "word " * 20 + "the \u201cfee\u201d\r\n  is due " + "later " * 20
    context = context_of(page, 'the "fee" is due')
    assert context == {
        "context_before": ("word " * 12).strip(),
        "matched_text": "the \u201cfee\u201d\r\n  is due",
        "context_after": ("later " * 10).strip(),
        "condition_warning": None,
    }
    assert context_of("fee", "fee")["context_before"] == context_of("fee", "fee")["context_after"] == ""
    assert context_of("x" * 200 + "-fee", "fee")["context_before"] == "x" * 59 + "-"  # no space to cut at


def test_a_wide_gap_does_not_hide_the_words_before_it() -> None:
    page = "The fee is not" + " " * 5000 + "due"
    assert context_of(page, "due")["context_before"] == "The fee is not"
    assert hints(page, "due") == ["not before"]


def test_long_matched_text_is_cut_and_says_so() -> None:
    context = context_of("pay" + " " * 5000 + "now", "pay now")
    assert context["matched_text"] == "pay" + " " * 1997
    assert context["matched_text_truncated"] is True


def test_internal_marks_are_shown_as_hyphens() -> None:
    context = context_of("a re-\nquired 30-\nday term applies for a further 30-\nday re-\nquired time", "term applies")
    assert context["context_before"] == "a re-quired 30-day"
    assert context["context_after"] == "for a further 30-day re-quired time"


@pytest.mark.parametrize(
    ("page", "quote", "expected"),
    [
        ("The Supplier shall not pay the fee.", "pay the fee", ["not before"]),
        ("The Supplier cannot pay the fee.", "pay the fee", ["not before"]),
        ("The Supplier can not pay the fee.", "pay the fee", ["not before"]),
        ("The Supplier doesn\u2019t pay the fee.", "pay the fee", ["not before"]),
        ("The fee is due UNLESS waived.", "The fee is due", ["unless after"]),
        ("All costs, excluding freight, are paid.", "are paid", ["excluding before"]),
        ("The fee is due except in May.", "The fee is due", ["except after"]),
        ("Subject\u00a0to\r\nclause 5, the fee is due.", "the fee is due", ["subject to before"]),
        ("The fee is due, provided  that it is agreed.", "The fee is due", ["provided that after"]),
        ("Unless waived, the fee is not due.", "the fee", ["unless before", "not after"]),
        # cut by a line end, or by the quote itself
        ("The Supplier can-\r\nnot pay the fee.", "pay the fee", ["not before"]),
        ("The fee is due un\u00ad\nless waived.", "The fee is due", ["unless after"]),
        ("The fee is due ex-\ncept in May.", "The fee is due", ["except after"]),
        ("The Supplier shall not\r\npay USD 500.", "pay USD 500", ["not before"]),
        ("Payment is subject to the fee.", "to the fee", ["subject to before"]),
        ("The Supplier does-\nn't pay the fee.", "pay the fee", ["not before"]),
        # "only" and "limited to" in another paragraph
        ("This fee is not\n\nOnly for VIPs.", "This fee", ["not after"]),
        ("This fee is not\n\nLimited to Europe.", "This fee", ["not after"]),
        ("The fee " + "x" * 52 + " is not\n\nOnly for VIPs.", "The fee", ["not after"]),  # at the window's edge
        # these do limit
        ("The Supplier cannot only deliver parts.", "deliver parts", ["not before"]),
        ("These items are not-for-sale in Europe.", "in Europe", ["not before"]),
        ("The Buyer shall not pay more than\n500. Payment is monthly.", "500", ["not before"]),
        ("Delivery is due not later than 5 May.", "later than 5 May", ["not before"]),
        ("It pays not less than 5 and not more than 9.", "9", ["not before"]),
        # a point that ends no sentence
        ("This does not change No. 5 of the list.", "of the list", ["not before"]),
        ("It is not due under Art. 5 or Sec. Seven of the law.", "of the law", ["not before"]),
        ("It does not cover fruit, e.g. Apples or pears.", "pears", ["not before"]),
        ("It is not for U.S. Treasury use.", "use", ["not before"]),
        ("It is not 1.5 percent.", "percent", ["not before"]),
        ("It is not due to Acme Ltd. under the law.", "under the law", ["not before"]),
        ("It is not due before Jan. 5 at noon.", "noon", ["not before"]),
        # a semicolon ends the sentence only for "not"
        ("The fee is due; provided that it is agreed.", "The fee is due", ["provided that after"]),
        ("Freight is not paid; the fee is due; it is not low.", "the fee is due", []),
    ],
)
def test_condition_near_the_quote_gives_a_hint(page: str, quote: str, expected: list[str]) -> None:
    assert hints(page, quote) == expected


@pytest.mark.parametrize(
    ("page", "quote"),
    [
        ("It shall not only pay the fee but also the tax.", "pay the fee"),
        ("Costs, including but not limited to freight, are paid.", "freight"),
        ("A not-for-profit firm pays the fee.", "pays the fee"),
        ("The fee " + "x" * 52 + " is not only low.", "The fee"),  # "only" is outside the window
        ("The Buyer can not pay the fee.", "not pay the fee"),
        ("The knot, notable notice and exceptional note of the fee.", "of the fee"),
        ("The Supplier shall not pay, and does not owe, the fee.", "shall not pay"),
        # another sentence
        ("It is not late. The fee is due. Do not pay twice.", "The fee is due"),
        ("It is not late. The fee is due. Do not pay twice.", "The fee is due."),
        ("Is it not late? The fee is due! Do not pay twice.", "The fee is due"),
        ("It is \u201cnot late.\u201d The fee is due.", "The fee is due"),
        ("It was not paid in 2026. The fee is due.", "The fee is due"),
        ("The answer is not no. The fee is due.", "The fee is due"),
        # another paragraph, list item or cell
        ("Not included\r\n\r\nThe fee", "The fee"),
        ("- not refundable\n- the fee\n- not late", "the fee"),
        ("1. do not wait\n2. pay the fee\n3. do not wait", "pay the fee"),
        ("(a) unless waived; (b) the fee; and (c) except tax", "the fee"),
        ("The fee is due; AND (b) except tax", "The fee is due"),
        ("The fee is due; OR (b) unless waived", "The fee is due"),
        ("\u2022Not refundable\n\u2022The fee\n\u2022Except tax", "The fee"),
        ("\u2022 unless waived\r\n\u2022 the fee\r\n\u2022 except tax", "the fee"),
        ("| Freight | not included | 5 |", "Freight"),
        # outside the window
        ("It is not " + "so " * 30 + "due", "due"),
    ],
)
def test_no_hint(page: str, quote: str) -> None:
    assert hints(page, quote) == []


def test_hint_stays_within_the_given_limits() -> None:
    page = "not included | fee | except tax"
    assert context_of(page, "fee", low=15, high=18)["condition_warning"] is None
    page = "not included\nfee\nexcept tax"
    assert context_of(page, "fee")["condition_warning"]
    context = context_of(page, "fee", low=13, high=16)
    assert context["condition_warning"] is None
    assert (context["context_before"], context["context_after"]) == ("not included", "except tax")


@pytest.mark.parametrize("filler", ["not ", "; (b) ", "\n", "| ", "n-\n", "\u00ad", "a\u0301", "("])
def test_context_of_a_hostile_page_is_fast(filler: str) -> None:
    half = (filler * 100_000)[:99_990]
    page = f"{half}, fee, {half}"
    context_of(page, "fee")  # normalizes the page
    match = verify_quote("fee", {1: page})["matches"][0]
    started = time.perf_counter()
    for _ in range(200):
        quotes.match_context(page, match["start"], match["end"])
    assert time.perf_counter() - started < 2
