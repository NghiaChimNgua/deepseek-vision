"""Independent QA tests for quote context, source locations, and condition warnings (v0.2.0).

Written solely from the approved interface specification (/tmp/v020/quote-interface.md)
before inspecting the implementation. Every test calls the real ``server.verify_quotes``
tool function (or MCP client) on documents built in ``tmp_path``.
"""

from __future__ import annotations

import docx
import openpyxl
import pytest
from mcp import Client
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

import fixtures
import office_fixtures
from deepseek_vision import documents, pdf, server

pytestmark = pytest.mark.anyio

INTERNAL_MARKS = ("\ufffe", "\uffff")
CONTEXT_MATCH_KEYS = frozenset(
    {
        "context_before",
        "matched_text",
        "context_after",
        "source_location",
        "condition_warning",
    }
)
NEGATION_TOKENS = ("not", "n't", "cannot")


# ---------------------------------------------------------------------------
# Helpers & document builders
# ---------------------------------------------------------------------------


@pytest.fixture
def root(monkeypatch, tmp_path):
    """Point DEEPSEEK_VISION_ROOT at tmp_path so relative paths resolve cleanly."""
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    return tmp_path


def make_pdf_pages(path, pages: list[list[str]]):
    """Build a deterministic multi-page PDF where each page contains the given lines."""
    out = path
    out.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out), pagesize=letter, invariant=1)
    for page_lines in pages:
        fixtures._draw_lines(c, [(line, 11, False) for line in page_lines])
        c.showPage()
    c.save()
    return out


def make_docx_simple(
    path,
    paragraphs: list[str] | None = None,
    *,
    table_rows: list[list[str]] | None = None,
    list_items: list[str] | None = None,
):
    """Build a small DOCX with plain paragraphs, an optional table, and optional bulleted list items."""
    doc = docx.Document()
    for text in paragraphs or []:
        doc.add_paragraph(text)
    if table_rows:
        table = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, cell_text in enumerate(row):
                table.cell(r_idx, c_idx).text = cell_text
    for item in list_items or []:
        doc.add_paragraph(item, style="List Bullet")
    doc.save(path)
    return path


def make_xlsx_simple(path, sheets: dict[str, list[list[object]]]):
    """Build a small XLSX workbook with named sheets and row values."""
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        if first:
            ws.title = name
            first = False
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


async def verify(path: str, quotes: list[dict | str], *, include_context: bool | None = None) -> dict:
    """Call the real server.verify_quotes tool function."""
    items = [server.Quote(quote=q) if isinstance(q, str) else server.Quote(**q) for q in quotes]
    if include_context is None:
        return await server.verify_quotes(path, items)
    return await server.verify_quotes(path, items, include_context=include_context)


def assert_no_internal_marks(match: dict) -> None:
    """Internal hyphenation marks must never leave quotes.py."""
    for key in ("context_before", "matched_text", "context_after", "source_location", "condition_warning"):
        value = match.get(key)
        if isinstance(value, str):
            for mark in INTERNAL_MARKS:
                assert mark not in value, f"Internal mark {mark!r} leaked into {key!r}: {value!r}"


def assert_context_shape(match: dict) -> None:
    """Verify required context keys, 60-char window cap, trimmed edges, and no internal marks."""
    for key in CONTEXT_MATCH_KEYS:
        assert key in match, f"Missing expected key {key!r} in match: {match!r}"
    for side in ("context_before", "context_after"):
        text = match[side]
        assert isinstance(text, str)
        assert len(text) <= 60, f"{side} exceeded 60 chars ({len(text)}): {text!r}"
        assert text == text.strip(), f"{side} has leading/trailing whitespace: {text!r}"
    assert isinstance(match["matched_text"], str)
    assert isinstance(match["source_location"], str) and match["source_location"]
    assert match["condition_warning"] is None or isinstance(match["condition_warning"], str)
    assert_no_internal_marks(match)


def assert_warns(match: dict, *, tokens: tuple[str, ...], position: str | None = None) -> None:
    """Assert condition_warning is present and mentions one of the expected tokens (and position)."""
    warning = match["condition_warning"]
    assert isinstance(warning, str) and warning.strip(), f"Expected condition_warning for match: {match!r}"
    lower = warning.lower()
    assert any(tok in lower for tok in tokens), f"Expected one of {tokens} in warning {warning!r}"
    if position is not None:
        assert position in lower, f"Expected position {position!r} in warning {warning!r}"


def strip_volatile_source(result: dict) -> dict:
    """Remove only per-run source.id and zip-timestamp-sensitive source.sha256 for snapshot checks."""
    out = dict(result)
    source = dict(out["source"])
    source.pop("id", None)
    source.pop("sha256", None)
    out["source"] = source
    return out


# ---------------------------------------------------------------------------
# 1. MCP schema & basic statuses (verified, wrong_page, not_found, no_text)
# ---------------------------------------------------------------------------


async def test_mcp_schema_and_call_accept_include_context(root):
    """MCP verify_quotes exposes include_context (bool, default False) and accepts it through _StrictServer."""
    office_fixtures.make_txt(root / "sample.txt", "The Supplier shall not pay the fee.\n")
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        props = tools["verify_quotes"].input_schema["properties"]
        assert "include_context" in props
        assert props["include_context"].get("type") == "boolean"
        assert props["include_context"].get("default") is False

        res = await client.call_tool(
            "verify_quotes",
            {"path": "sample.txt", "quotes": [{"quote": "pay the fee"}], "include_context": True},
        )
        assert not res.is_error, res.content
        data = res.structured_content
        assert data["results"][0]["context_count"] == 1
        match = data["results"][0]["matches"][0]
        assert_context_shape(match)
        assert_warns(match, tokens=NEGATION_TOKENS, position="before")


async def test_statuses_wrong_page_not_found_and_no_text_with_context(root):
    """wrong_page matches receive context/location/warning; not_found and no_text get context_count == 0."""
    make_pdf_pages(
        root / "two_pages.pdf",
        [
            ["Page one introductory text."],
            ["The Buyer shall not delay delivery."],
        ],
    )
    fixtures.make_scanned_pdf(root / "scanned.pdf")

    res = await verify(
        "two_pages.pdf",
        [
            {"quote": "introductory text", "page": 1},
            {"quote": "delay delivery", "page": 1},  # wrong_page -> found on page 2
            {"quote": "missing phrase", "page": 1},  # not_found
        ],
        include_context=True,
    )
    r_verified, r_wrong, r_missing = res["results"]

    assert r_verified["status"] == "verified"
    assert r_verified["context_count"] == 1
    assert_context_shape(r_verified["matches"][0])
    assert r_verified["matches"][0]["source_location"] == "page 1"
    assert r_verified["matches"][0]["condition_warning"] is None

    assert r_wrong["status"] == "wrong_page"
    assert r_wrong["context_count"] == 1
    assert_context_shape(r_wrong["matches"][0])
    assert r_wrong["matches"][0]["page"] == 2
    assert r_wrong["matches"][0]["source_location"] == "page 2"
    assert_warns(r_wrong["matches"][0], tokens=NEGATION_TOKENS, position="before")

    assert r_missing["status"] == "not_found"
    assert r_missing["context_count"] == 0
    assert r_missing["matches"] == []

    scanned = await verify("scanned.pdf", [{"quote": "SCANNED RECEIPT", "page": 1}], include_context=True)
    assert scanned["results"][0]["status"] == "no_text"
    assert scanned["results"][0]["context_count"] == 0
    assert scanned["results"][0]["matches"] == []


# ---------------------------------------------------------------------------
# 2. Negations directly before and directly after the quote
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("The deposit is not refundable upon cancellation.", "refundable upon cancellation"),
        ("The Supplier shall not pay the fee.", "pay the fee"),
        ("The Buyer cannot terminate early.", "terminate early"),
        ("The Supplier won't deliver on holidays.", "deliver on holidays"),
        ("The Supplier won\u2019t deliver on holidays.", "deliver on holidays"),
        ("THE SUPPLIER SHALL NOT PAY THE FEE.", "PAY THE FEE"),
        ("THE BUYER CANNOT TERMINATE EARLY.", "TERMINATE EARLY"),
        ("THE SUPPLIER WON\u2019T DELIVER ON HOLIDAYS.", "DELIVER ON HOLIDAYS"),
    ],
)
async def test_negation_directly_before_quote(root, text, quote):
    """Negation immediately before a quote triggers condition_warning (before)."""
    office_fixtures.make_txt(root / "neg_before.txt", text)
    res = await verify("neg_before.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert_warns(match, tokens=NEGATION_TOKENS, position="before")


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("The deposit is not refundable.", "The deposit"),
        ("The Supplier shall not charge overtime.", "The Supplier"),
        ("The Buyer cannot assign this agreement.", "The Buyer"),
        ("The Supplier won't waive late fees.", "The Supplier"),
        ("The Supplier won\u2019t waive late fees.", "The Supplier"),
    ],
)
async def test_negation_directly_after_quote(root, text, quote):
    """Negation immediately after a quote triggers condition_warning (after)."""
    office_fixtures.make_txt(root / "neg_after.txt", text)
    res = await verify("neg_after.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert_warns(match, tokens=NEGATION_TOKENS, position="after")


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("Please note the invoice total is $500.", "the invoice total is $500"),
        ("Notice of renewal is due in 30 days.", "renewal is due in 30 days"),
        ("Nothing prevents early payment of $500.", "early payment of $500"),
        ("An exceptional discount of 5% applies.", "discount of 5% applies"),
    ],
)
async def test_negation_and_exception_match_whole_words_only(root, text, quote):
    """Substrings like 'note', 'notice', 'nothing', 'exceptional' must not trigger warnings."""
    office_fixtures.make_txt(root / "whole_word.txt", text)
    res = await verify("whole_word.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert match["condition_warning"] is None


# ---------------------------------------------------------------------------
# 3. Exceptions in same sentence vs unrelated sentence, paragraph, cell, list item
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote", "expected_tokens", "position"),
    [
        ("Except for force majeure, delivery is guaranteed.", "delivery is guaranteed", ("except",), "before"),
        ("Delivery is guaranteed, except for force majeure.", "Delivery is guaranteed", ("except",), "after"),
        ("Unless agreed in writing, fees are fixed.", "fees are fixed", ("unless",), "before"),
        ("Fees are fixed unless agreed in writing.", "Fees are fixed", ("unless",), "after"),
        ("Excluding taxes, the price is $500.", "the price is $500", ("excluding",), "before"),
        ("The price is $500, excluding taxes.", "The price is $500", ("excluding",), "after"),
        ("Subject to board approval, the bonus is $10,000.", "the bonus is $10,000", ("subject to",), "before"),
        ("The bonus is $10,000, subject to board approval.", "The bonus is $10,000", ("subject to",), "after"),
        ("Provided that notice is given, renewal is automatic.", "renewal is automatic", ("provided that",), "before"),
        ("Renewal is automatic, provided that notice is given.", "Renewal is automatic", ("provided that",), "after"),
        # Half inside the quote ("subject | to the fee" and "provided | that notice is given")
        ("Payment is subject to the fee schedule.", "to the fee schedule", ("subject to",), "before"),
        ("Renewal applies provided that notice is given.", "that notice is given", ("provided that",), "before"),
        # Semicolon does NOT end sentence for except / unless / provided that (rule c)
        ("The fee is $500; provided that payment clears.", "The fee is $500", ("provided that",), "after"),
        ("The fee is $500; except for rush orders.", "The fee is $500", ("except",), "after"),
        ("The fee is $500; unless waived in writing.", "The fee is $500", ("unless",), "after"),
    ],
)
async def test_exceptions_in_same_sentence(root, text, quote, expected_tokens, position):
    """Qualifying exceptions in the same sentence (before, after, half-inside, or after ';') warn."""
    office_fixtures.make_txt(root / "exc_same.txt", text)
    res = await verify("exc_same.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert_warns(match, tokens=expected_tokens, position=position)


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        # Semicolon ends sentence for "not" (rule c)
        ("The fee is $500; it is not refundable.", "The fee is $500"),
        ("It is not refundable; the fee is $500.", "the fee is $500"),
        # "; (b)" ends sentence even for exceptions (rule b)
        ("The fee is $500; (b) except for rush orders.", "The fee is $500"),
        # Standard sentence terminators: '.', '!', '?', '." ', '.) '
        ("This clause does not apply. Payment is due in 30 days.", "Payment is due in 30 days"),
        ("Payment is due in 30 days. Unless waived, late fees apply.", "Payment is due in 30 days"),
        ("Do not delay! Payment is due in 30 days.", "Payment is due in 30 days"),
        ("Is payment not due? Payment is due in 30 days.", "Payment is due in 30 days"),
        ('"Payment is not waived." Payment is due in 30 days.', "Payment is due in 30 days"),
        ("(Payment is not waived.) Payment is due in 30 days.", "Payment is due in 30 days"),
    ],
)
async def test_exceptions_and_negations_in_unrelated_sentence(root, text, quote):
    """Qualifiers across sentence boundaries ('.', '!', '?', '; (b)', or ';' for 'not') do not warn."""
    office_fixtures.make_txt(root / "exc_other_sent.txt", text)
    res = await verify("exc_other_sent.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert match["condition_warning"] is None


async def test_exceptions_in_unrelated_paragraph(root):
    """Qualifiers in another paragraph (TXT blank line, DOCX paragraph, HTML <p>) do not warn, even without '.'."""
    # TXT blank line (rule b)
    office_fixtures.make_txt(
        root / "para.txt",
        "Unless waived in writing\n\nPayment is due in 30 days\n\nExcept for taxes\n",
    )
    res_txt = await verify("para.txt", ["Payment is due in 30 days"], include_context=True)
    m_txt = res_txt["results"][0]["matches"][0]
    assert_context_shape(m_txt)
    assert m_txt["condition_warning"] is None

    # DOCX separate paragraphs (no punctuation at end of paragraph 1)
    make_docx_simple(
        root / "para.docx",
        paragraphs=["Unless waived in writing", "Payment is due in 30 days", "Except for taxes"],
    )
    res_docx = await verify("para.docx", ["Payment is due in 30 days"], include_context=True)
    m_docx = res_docx["results"][0]["matches"][0]
    assert_context_shape(m_docx)
    assert m_docx["source_location"] == "paragraph 2"
    assert m_docx["condition_warning"] is None

    # HTML separate <p> elements (no punctuation at end of <p> 1)
    office_fixtures.make_html(
        root / "para.html",
        "<html><body><p>Unless waived in writing</p><p>Payment is due in 30 days</p><p>Except for taxes</p></body></html>",
    )
    res_html = await verify("para.html", ["Payment is due in 30 days"], include_context=True)
    m_html = res_html["results"][0]["matches"][0]
    assert_context_shape(m_html)
    assert m_html["condition_warning"] is None


async def test_exceptions_in_unrelated_cell(root):
    """Neighbouring cells may appear in context, but qualifiers in neighbouring cells must never trigger warnings."""
    # XLSX
    make_xlsx_simple(
        root / "cells.xlsx",
        {"Terms": [["ColA", "ColB", "ColC"], ["Not included", "Standard freight", "Unless expedited"]]},
    )
    res_xlsx = await verify("cells.xlsx", ["Standard freight"], include_context=True)
    m_xlsx = res_xlsx["results"][0]["matches"][0]
    assert_context_shape(m_xlsx)
    assert m_xlsx["source_location"] == "B2"
    assert m_xlsx["condition_warning"] is None

    # CSV
    office_fixtures.make_csv(
        root / "cells.csv",
        "Item,Note,Exception\nStandard freight,Not included,Unless expedited\n",
    )
    res_csv = await verify("cells.csv", ["Standard freight"], include_context=True)
    m_csv = res_csv["results"][0]["matches"][0]
    assert_context_shape(m_csv)
    assert m_csv["condition_warning"] is None

    # DOCX table
    make_docx_simple(
        root / "cells.docx",
        table_rows=[["Not included", "Standard freight", "Except air cargo"]],
    )
    res_docx = await verify("cells.docx", ["Standard freight"], include_context=True)
    m_docx = res_docx["results"][0]["matches"][0]
    assert_context_shape(m_docx)
    assert m_docx["source_location"] == "table 1, row 1, cell 2"
    assert m_docx["condition_warning"] is None

    # HTML table
    office_fixtures.make_html(
        root / "cells.html",
        "<html><body><table><tr><td>Not included</td><td>Standard freight</td><td>Excluding customs</td></tr></table></body></html>",
    )
    res_html = await verify("cells.html", ["Standard freight"], include_context=True)
    m_html = res_html["results"][0]["matches"][0]
    assert_context_shape(m_html)
    assert m_html["condition_warning"] is None


async def test_exceptions_in_unrelated_list_item(root):
    """Qualifiers in neighbouring list items (HTML <li>, DOCX bullets, TXT markers) do not warn."""
    # HTML <ul><li>
    office_fixtures.make_html(
        root / "list.html",
        "<html><body><ul><li>Not refundable</li><li>Standard freight included</li><li>Except international</li></ul></body></html>",
    )
    res_html = await verify("list.html", ["Standard freight included"], include_context=True)
    m_html = res_html["results"][0]["matches"][0]
    assert_context_shape(m_html)
    assert m_html["condition_warning"] is None

    # DOCX bulleted list
    make_docx_simple(
        root / "list.docx",
        list_items=["Not refundable", "Standard freight included", "Unless prepaid"],
    )
    res_docx = await verify("list.docx", ["Standard freight included"], include_context=True)
    m_docx = res_docx["results"][0]["matches"][0]
    assert_context_shape(m_docx)
    assert m_docx["condition_warning"] is None

    # TXT list markers (rule b): "- ", "•", "(a)", "1."
    for idx, content in enumerate(
        [
            "- Not refundable\n- Standard freight included\n- Except rush\n",
            "\u2022 Not refundable\n\u2022 Standard freight included\n\u2022 Unless prepaid\n",
            "(a) Not refundable\n(b) Standard freight included\n(c) Excluding tax\n",
            "1. Not refundable\n2. Standard freight included\n3. Subject to audit\n",
        ]
    ):
        name = f"list_{idx}.txt"
        office_fixtures.make_txt(root / name, content)
        res_txt = await verify(name, ["Standard freight included"], include_context=True)
        m_txt = res_txt["results"][0]["matches"][0]
        assert_context_shape(m_txt)
        assert m_txt["condition_warning"] is None, f"Unexpected warning for list style {idx}: {m_txt!r}"


async def test_single_line_break_does_not_end_sentence_in_txt_md_pdf(root):
    """Decision 1: a single line break does NOT end a sentence in PDF, MD, and TXT (even before a capital letter)."""
    office_fixtures.make_txt(root / "wrap.txt", "The Supplier shall not\npay USD 500.\n")
    office_fixtures.make_md(root / "wrap.md", "The Supplier shall not\nPay USD 500.\n")
    make_pdf_pages(root / "wrap.pdf", [["The Supplier shall not", "Pay USD 500."]])

    for name, quote in [("wrap.txt", "pay USD 500"), ("wrap.md", "Pay USD 500"), ("wrap.pdf", "Pay USD 500")]:
        res = await verify(name, [quote], include_context=True)
        match = res["results"][0]["matches"][0]
        assert_context_shape(match)
        assert_warns(match, tokens=NEGATION_TOKENS, position="before")


# ---------------------------------------------------------------------------
# 4. Skipped idioms, qualifying "not ..." comparatives, and self-contained words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("The fee covers not only hosting but also support.", "hosting"),
        ("The fee covers not only hosting but also support.", "support"),
        ("Services, including but not limited to cloud hosting, are billed monthly.", "cloud hosting"),
        ("Coverage is global, not limited to Europe.", "Europe"),
        ("A not-for-profit organization receives the grant.", "receives the grant"),
        ("Unless agreed otherwise.\n\nThe Buyer pays $500 monthly.", "The Buyer pays $500 monthly"),
    ],
)
async def test_skipped_phrases_and_unrelated_unless_do_not_warn(root, text, quote):
    """'not only ... but also', 'including but not limited to', 'not-for-profit', and 'unless' in another paragraph."""
    office_fixtures.make_txt(root / "skipped.txt", text)
    res = await verify("skipped.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert match["condition_warning"] is None


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("Payment is due not later than 30 days.", "30 days"),
        ("Notice must be not less than 15 days.", "15 days"),
        ("Fees are not more than $5,000.", "$5,000"),
        ("Expenses not exceeding $1,200 are reimbursed.", "$1,200"),
    ],
)
async def test_qualifying_not_comparatives_do_warn(root, text, quote):
    """Decision 2: 'not later than', 'not less than', 'not more than', 'not exceeding' DO qualify and must warn."""
    office_fixtures.make_txt(root / "not_comp.txt", text)
    res = await verify("not_comp.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert_warns(match, tokens=NEGATION_TOKENS, position="before")


async def test_word_already_contained_in_quote_is_skipped(root):
    """A qualifying word already inside the quote is skipped; not/n't/cannot count as one word."""
    office_fixtures.make_txt(
        root / "self_contained.txt",
        (
            "The Buyer shall not pay and cannot claim a refund.\n\n"
            "The Buyer won't pay and shall not delay.\n\n"
            "The Buyer shall not pay unless approved.\n\n"
            "Unless waived, fees apply unless approved.\n"
        ),
    )
    res = await verify(
        "self_contained.txt",
        [
            "shall not pay and",  # "cannot" outside, "not" inside -> skipped
            "won't pay",  # "not" outside, "n't" inside -> skipped
            "shall not pay",  # in paragraph 3, "unless" outside -> MUST warn for "unless"!
            "unless approved",  # in paragraph 4, "Unless" outside -> skipped
        ],
        include_context=True,
    )
    # Quote 1: "not" inside, "cannot" outside -> no warning
    assert res["results"][0]["matches"][0]["condition_warning"] is None
    # Quote 2: "n't" inside, "not" outside -> no warning
    assert res["results"][1]["matches"][0]["condition_warning"] is None
    # Quote 3: matches paragraph 1 (no warning) and paragraph 3 (warns on "unless" after!)
    m_p1, m_p3 = res["results"][2]["matches"]
    assert m_p1["condition_warning"] is None
    assert_warns(m_p3, tokens=("unless",), position="after")
    # Quote 4: paragraph 3 has "shall not" before "unless approved" (warns on "not"),
    # paragraph 4 has "Unless" before "unless approved" (same word -> no warning).
    m_u3, m_u4 = res["results"][3]["matches"]
    assert_warns(m_u3, tokens=NEGATION_TOKENS, position="before")
    assert m_u4["condition_warning"] is None


# ---------------------------------------------------------------------------
# 5. Unicode punctuation, non-breaking spaces, decomposed accents, Vietnamese
# ---------------------------------------------------------------------------


async def test_unicode_punctuation_straightened_in_context_verbatim_in_matched_text(root):
    """Curly quotes and Unicode dashes are straightened in context, but preserved verbatim in matched_text."""
    text = "Provider\u2019s \u201cNet 30\u201d \u2014 term 2026\u20132028 \u2018standard\u2019 clause."
    office_fixtures.make_txt(root / "unicode_punct.txt", text)
    res = await verify("unicode_punct.txt", ["term 2026-2028"], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert match["matched_text"] == "term 2026\u20132028"
    assert text[match["start"] : match["end"]] == match["matched_text"]
    assert match["context_before"] == 'Provider\'s "Net 30" -'
    assert match["context_after"] == "'standard' clause."
    assert match["condition_warning"] is None


async def test_non_breaking_space_around_and_inside_quote(root):
    """Non-breaking spaces collapse in context, keep exact matched_text, and preserve qualifier detection."""
    text = "The Buyer shall\u00a0not\u00a0pay\u00a0the\u00a0fee, subject\u00a0to\u00a0audit."
    office_fixtures.make_txt(root / "nbsp.txt", text)
    res = await verify("nbsp.txt", ["pay the fee"], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert match["matched_text"] == "pay\u00a0the\u00a0fee"
    assert text[match["start"] : match["end"]] == match["matched_text"]
    assert "\u00a0" not in match["context_before"]
    assert "\u00a0" not in match["context_after"]
    assert_warns(match, tokens=NEGATION_TOKENS, position="before")
    assert_warns(match, tokens=("subject to",), position="after")


async def test_decomposed_accents_and_vietnamese_text_around_quote(root):
    """Decomposed accents and Vietnamese text keep exact offsets and clean context in TXT and DOCX."""
    line1 = f"{office_fixtures.UNICODE_VIETNAMESE}. {office_fixtures.UNICODE_COMBINING}."
    line2 = f"Công ty shall not charge {office_fixtures.UNICODE_COMBINING} fee."
    full_txt = f"{line1}\n\n{line2}\n"
    office_fixtures.make_txt(root / "vn.txt", full_txt)
    make_docx_simple(root / "vn.docx", paragraphs=[line1, line2])

    for filename, fmt in [("vn.txt", "txt"), ("vn.docx", "docx")]:
        doc = documents.read_document(root / filename, fmt)
        page_text = doc.parts[1].text
        res = await verify(
            filename,
            [
                "1.250.000 VNĐ",
                "Café & phở",
            ],
            include_context=True,
        )
        m_vnd = res["results"][0]["matches"][0]
        assert_context_shape(m_vnd)
        assert page_text[m_vnd["start"] : m_vnd["end"]] == m_vnd["matched_text"] == "1.250.000 VNĐ"
        assert "Tổng doanh thu" in m_vnd["context_before"]
        assert "Công ty" in m_vnd["context_after"]
        assert m_vnd["condition_warning"] is None

        # "Café & phở" matches NFD "Cafe\u0301 & pho\u031b\u0309" in both paragraphs; only paragraph 2 is negated.
        m_nfd_1, m_nfd_2 = res["results"][1]["matches"]
        for m in (m_nfd_1, m_nfd_2):
            assert_context_shape(m)
            assert page_text[m["start"] : m["end"]] == m["matched_text"]
            assert m["matched_text"] == "Cafe\u0301 & pho\u031b\u0309"
        assert m_nfd_1["condition_warning"] is None
        assert_warns(m_nfd_2, tokens=NEGATION_TOKENS, position="before")


# ---------------------------------------------------------------------------
# 6. Line-end hyphens: split qualifying word and quote starting/ending at one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote", "expected_tokens", "position", "expected_hyphen_side", "expected_fragment"),
    [
        ("The Supplier can-\nnot pay the fee.", "pay the fee", NEGATION_TOKENS, "before", "context_before", "can-not"),
        (
            "Payment is due in 30 days, un-\nless waived.",
            "Payment is due in 30 days",
            ("unless",),
            "after",
            "context_after",
            "un-less",
        ),
        (
            "All costs are covered, ex-\ncept shipping.",
            "All costs are covered",
            ("except",),
            "after",
            "context_after",
            "ex-cept",
        ),
        (
            "All costs are covered, exclud-\ning tax.",
            "All costs are covered",
            ("excluding",),
            "after",
            "context_after",
            "exclud-ing",
        ),
        ("Bonus applies sub-\nject to review.", "Bonus applies", ("subject to",), "after", "context_after", "sub-ject"),
        (
            "Discount applies pro-\nvided that paid early.",
            "Discount applies",
            ("provided that",),
            "after",
            "context_after",
            "pro-vided",
        ),
    ],
)
async def test_qualifying_word_split_by_line_end_hyphen(
    root, text, quote, expected_tokens, position, expected_hyphen_side, expected_fragment
):
    """A qualifying word split across a line-end hyphen still warns, and context shows '-' (never internal marks)."""
    office_fixtures.make_txt(root / "split_qual.txt", text)
    res = await verify("split_qual.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert expected_fragment in match[expected_hyphen_side]
    assert_warns(match, tokens=expected_tokens, position=position)


async def test_qualifying_word_split_by_line_end_hyphen_in_pdf(root):
    """Line-end hyphenated qualifier in a real PDF warns cleanly without leaking internal marks."""
    make_pdf_pages(root / "split_qual.pdf", [["The Supplier can-", "not pay the fee."]])
    _, pdf_texts, _ = pdf.extract_pages(root / "split_qual.pdf")
    res = await verify("split_qual.pdf", ["pay the fee"], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert pdf_texts[1][match["start"] : match["end"]] == match["matched_text"]
    assert "can-not" in match["context_before"]
    assert_warns(match, tokens=NEGATION_TOKENS, position="before")


async def test_quote_starting_or_ending_at_line_end_hyphen(root):
    """Quotes starting/ending with or directly adjacent to a line-end hyphen keep exact matched_text and '-' in context."""
    text = (
        "The Buyer shall not pre-\npay the deposit.\n\n"
        "The deposit is non-\nrefundable unless waived.\n\n"
        "A 30-\nday notice applies.\n\n"
        "Clause A-\n100 applies.\n"
    )
    office_fixtures.make_txt(root / "quote_hyphen.txt", text)
    res = await verify(
        "quote_hyphen.txt",
        [
            "prepay the deposit",
            "The deposit is nonrefundable",
            "day notice",
            "Clause A",
        ],
        include_context=True,
    )
    m_start_word, m_end_word, m_after_digit_eol, m_before_digit_eol = [r["matches"][0] for r in res["results"]]

    for m in (m_start_word, m_end_word, m_after_digit_eol, m_before_digit_eol):
        assert_context_shape(m)
        assert text[m["start"] : m["end"]] == m["matched_text"]

    assert m_start_word["matched_text"] == "pre-\npay the deposit"
    assert_warns(m_start_word, tokens=NEGATION_TOKENS, position="before")

    assert m_end_word["matched_text"] == "The deposit is non-\nrefundable"
    assert_warns(m_end_word, tokens=("unless",), position="after")

    assert m_after_digit_eol["matched_text"] == "day notice"
    assert m_after_digit_eol["context_before"].endswith("30-")
    assert m_after_digit_eol["condition_warning"] is None

    assert m_before_digit_eol["matched_text"] == "Clause A"
    assert m_before_digit_eol["context_after"].startswith("-100")
    assert m_before_digit_eol["condition_warning"] is None


# ---------------------------------------------------------------------------
# 7. Page boundaries: start and end of page; context never crosses pages
# ---------------------------------------------------------------------------


async def test_page_start_and_end_context_never_crosses_pages(root):
    """Quotes at the start or end of a page have empty context on that side and never pull from adjacent pages."""
    make_pdf_pages(
        root / "pages.pdf",
        [
            ["Start of page one. Middle text here. The Supplier shall not"],
            ["pay the fee. Middle of page two. End of page two"],
        ],
    )
    res = await verify(
        "pages.pdf",
        [
            {"quote": "Start of page one", "page": 1},
            {"quote": "The Supplier shall not", "page": 1},
            {"quote": "pay the fee", "page": 2},
            {"quote": "End of page two", "page": 2},
        ],
        include_context=True,
    )
    m_p1_start, m_p1_end, m_p2_start, m_p2_end = [r["matches"][0] for r in res["results"]]
    for m in (m_p1_start, m_p1_end, m_p2_start, m_p2_end):
        assert_context_shape(m)

    assert m_p1_start["context_before"] == ""
    assert m_p1_end["context_after"] == ""
    assert m_p2_start["context_before"] == ""
    assert m_p2_start["condition_warning"] is None  # "shall not" on page 1 must NOT bleed onto page 2
    assert m_p2_end["context_after"] == ""

    # Reverse boundary: page 1 ends with quote, page 2 begins with "unless waived"
    make_pdf_pages(
        root / "pages_after.pdf",
        [
            ["Client will pay the fee"],
            ["unless waived in writing."],
        ],
    )
    res2 = await verify("pages_after.pdf", [{"quote": "pay the fee", "page": 1}], include_context=True)
    m_end = res2["results"][0]["matches"][0]
    assert_context_shape(m_end)
    assert m_end["context_after"] == ""
    assert m_end["condition_warning"] is None

    # Multi-sheet XLSX: sheet 1 end must not pull qualifier from sheet 2 start
    make_xlsx_simple(
        root / "two_sheets.xlsx",
        {
            "Sheet1": [["Standard rate"]],
            "Sheet2": [["Not applicable"]],
        },
    )
    res_xlsx = await verify("two_sheets.xlsx", [{"quote": "Standard rate", "page": 1}], include_context=True)
    m_s1 = res_xlsx["results"][0]["matches"][0]
    assert_context_shape(m_s1)
    assert m_s1["context_after"] == ""
    assert m_s1["condition_warning"] is None


# ---------------------------------------------------------------------------
# 8. Several identical matches where only one is qualified
# ---------------------------------------------------------------------------


async def test_several_identical_matches_only_one_qualified(root):
    """Each identical match gets its own context, location, and condition_warning."""
    office_fixtures.make_txt(
        root / "identical.txt",
        (
            "Clause 1. Client will pay the fee monthly.\n"
            "Clause 2. Client shall not pay the fee twice.\n"
            "Clause 3. Agent will pay the fee promptly.\n"
        ),
    )
    res = await verify("identical.txt", ["pay the fee"], include_context=True)
    item = res["results"][0]
    assert item["status"] == "verified"
    assert item["match_count"] == 3
    assert item["context_count"] == 3
    m1, m2, m3 = item["matches"]

    for m in (m1, m2, m3):
        assert_context_shape(m)
        assert m["matched_text"] == "pay the fee"

    assert [m["source_location"] for m in (m1, m2, m3)] == ["line 1", "line 2", "line 3"]
    assert len({(m["start"], m["end"]) for m in (m1, m2, m3)}) == 3
    assert "Client will" in m1["context_before"] and "monthly." in m1["context_after"]
    assert "Client shall not" in m2["context_before"] and "twice." in m2["context_after"]
    assert "Agent will" in m3["context_before"] and "promptly." in m3["context_after"]

    assert m1["condition_warning"] is None
    assert_warns(m2, tokens=NEGATION_TOKENS, position="before")
    assert m3["condition_warning"] is None

    # Same check across XLSX cells: 3 cells contain "included", only B3 is negated inside its own cell.
    make_xlsx_simple(
        root / "identical.xlsx",
        {
            "Pricing": [
                ["Item", "Status"],
                ["Packaging", "included"],
                ["Freight", "not included"],
                ["Handling", "included"],
            ]
        },
    )
    res_xlsx = await verify("identical.xlsx", ["included"], include_context=True)
    x1, x2, x3 = res_xlsx["results"][0]["matches"]
    assert [m["source_location"] for m in (x1, x2, x3)] == ["B2", "B3", "B4"]
    assert x1["condition_warning"] is None
    assert_warns(x2, tokens=NEGATION_TOKENS, position="before")
    assert x3["condition_warning"] is None


# ---------------------------------------------------------------------------
# 9. Exact source_location and exact matched_text across all 6 formats + truncation
# ---------------------------------------------------------------------------


async def test_exact_source_location_and_matched_text_all_six_formats(root):
    """text[start:end] == matched_text and exact source_location in PDF, DOCX, XLSX, HTML, CSV, and TXT."""
    # PDF (2 pages, including multiline quote)
    make_pdf_pages(
        root / "loc.pdf",
        [
            ["The Supplier shall pay the fee", "within 30 days of invoice."],
            ["Governing law is Delaware."],
        ],
    )
    _, pdf_texts, _ = pdf.extract_pages(root / "loc.pdf")
    res_pdf = await verify(
        "loc.pdf",
        ["pay the fee within 30 days", "Governing law is Delaware"],
        include_context=True,
    )
    m_pdf1 = res_pdf["results"][0]["matches"][0]
    m_pdf2 = res_pdf["results"][1]["matches"][0]
    assert_context_shape(m_pdf1)
    assert_context_shape(m_pdf2)
    assert m_pdf1["source_location"] == "page 1"
    assert m_pdf2["source_location"] == "page 2"
    assert pdf_texts[1][m_pdf1["start"] : m_pdf1["end"]] == m_pdf1["matched_text"]
    assert "\n" in m_pdf1["matched_text"]  # original line break preserved verbatim
    assert pdf_texts[2][m_pdf2["start"] : m_pdf2["end"]] == m_pdf2["matched_text"]
    assert "matched_text_truncated" not in m_pdf1

    # DOCX (single paragraph, spanning two paragraphs, table cell)
    make_docx_simple(
        root / "loc.docx",
        paragraphs=["First paragraph clause.", "Second paragraph clause."],
        table_rows=[["Item", "Status"], ["Freight", "Included"]],
    )
    docx_text = documents.read_document(root / "loc.docx", "docx").parts[1].text
    res_docx = await verify(
        "loc.docx",
        ["First paragraph clause.", "First paragraph clause. Second paragraph clause.", "Included"],
        include_context=True,
    )
    for result, expected_loc in zip(
        res_docx["results"],
        ["paragraph 1", "paragraph 1 to paragraph 2", "table 1, row 2, cell 2"],
    ):
        m = result["matches"][0]
        assert_context_shape(m)
        assert m["source_location"] == expected_loc
        assert docx_text[m["start"] : m["end"]] == m["matched_text"]
        assert "matched_text_truncated" not in m

    # XLSX (single cell and spanning cells)
    make_xlsx_simple(
        root / "loc.xlsx",
        {"Q1": [["Item", "Note", "Extra"], ["Freight", "included", "standard"]]},
    )
    xlsx_text = documents.read_document(root / "loc.xlsx", "xlsx").parts[1].text
    res_xlsx = await verify("loc.xlsx", ["included", "Freight | included | standard"], include_context=True)
    for result, expected_loc in zip(res_xlsx["results"], ["B2", "A2 to C2"]):
        m = result["matches"][0]
        assert_context_shape(m)
        assert m["source_location"] == expected_loc
        assert xlsx_text[m["start"] : m["end"]] == m["matched_text"]

    # HTML (paragraph, list item, table cell)
    office_fixtures.make_html(
        root / "loc.html",
        (
            "<html><body><h1>Terms</h1><p>Standard shipping applies.</p>"
            "<ul><li>Item one</li><li>Item two</li></ul>"
            "<table><tr><td>Fee</td><td>$50</td></tr></table></body></html>"
        ),
    )
    html_text = documents.read_document(root / "loc.html", "html").parts[1].text
    res_html = await verify("loc.html", ["Standard shipping applies.", "Item two", "$50"], include_context=True)
    for result, expected_loc in zip(
        res_html["results"],
        [
            'under "Terms", paragraph 1',
            'under "Terms", list item 2',
            'under "Terms", table 1, row 1, cell 2',
        ],
    ):
        m = result["matches"][0]
        assert_context_shape(m)
        assert m["source_location"] == expected_loc
        assert html_text[m["start"] : m["end"]] == m["matched_text"]

    # CSV (single cell and spanning cells)
    office_fixtures.make_csv(root / "loc.csv", "Item,Price,Note\nWidget,$100,Standard\n")
    csv_text = documents.read_document(root / "loc.csv", "csv").parts[1].text
    res_csv = await verify("loc.csv", ["$100", "Widget | $100 | Standard"], include_context=True)
    for result, expected_loc in zip(
        res_csv["results"],
        ["row 2, column 2 (Price)", "row 2, column 1 (Item) to row 2, column 3 (Note)"],
    ):
        m = result["matches"][0]
        assert_context_shape(m)
        assert m["source_location"] == expected_loc
        assert csv_text[m["start"] : m["end"]] == m["matched_text"]

    # TXT (single line and spanning lines)
    office_fixtures.make_txt(root / "loc.txt", "First line of text.\nSecond line of text.\nThird line.\n")
    txt_text = documents.read_document(root / "loc.txt", "txt").parts[1].text
    res_txt = await verify("loc.txt", ["First line", "First line of text. Second line of text."], include_context=True)
    for result, expected_loc in zip(res_txt["results"], ["line 1", "line 1 to line 2"]):
        m = result["matches"][0]
        assert_context_shape(m)
        assert m["source_location"] == expected_loc
        assert txt_text[m["start"] : m["end"]] == m["matched_text"]


async def test_matched_text_truncated_over_2000_chars(root):
    """When original text[start:end] > 2,000 chars, matched_text is cut to 2,000 with matched_text_truncated=True."""
    raw_match = "alpha" + (" " * 2500) + "omega"
    content = f"Prefix {raw_match} suffix.\n"
    office_fixtures.make_txt(root / "long_match.txt", content)

    res = await verify("long_match.txt", ["alpha omega"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    assert content[m["start"] : m["end"]] == raw_match
    assert len(m["matched_text"]) == 2000
    assert m["matched_text"] == raw_match[:2000]
    assert m["matched_text_truncated"] is True


# ---------------------------------------------------------------------------
# 10. Abbreviations and numbers near the sentence end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote", "position"),
    [
        # Abbreviations / numbers BETWEEN the qualifier and the quote must NOT end the sentence.
        ("It shall not apply under No. 5 to the fee.", "the fee", "before"),
        ("The fee under No. 5 is not refundable.", "The fee", "after"),
        ("Fees do not cover extras, e.g. storage costs.", "storage costs", "before"),
        ("Fees do not cover extras, e.g. Storage Costs.", "Storage Costs", "before"),
        ("It is not due, i.e. Final Balance.", "Final Balance", "before"),
        ("Interest shall not exceed 1.5% per month.", "per month", "before"),
        ("Rate is not 1.5 Monthly.", "Monthly", "before"),
        ("Rate of 1.5% is not fixed.", "Rate of", "after"),
        ("Fees shall not apply to U.S. Customers.", "Customers", "before"),
        ("All U.S. Customers shall not pay extra.", "All", "after"),
        ("It shall not apply under Art. 4 to the fee.", "the fee", "before"),
        ("It is not exempt under Sec. 9 of the Act.", "the Act", "before"),
        ("It shall not apply under Cl. 3 to delivery.", "delivery", "before"),
        ("It is not waived under Para. 2 for buyers.", "buyers", "before"),
        ("Output does not match Fig. 1 values.", "values", "before"),
        ("Payment is not owed to Mr. Lee.", "Lee", "before"),
        ("Payment is not owed to Dr. Smith.", "Smith", "before"),
        ("Rule does not hold in Alpha vs. Beta.", "Beta", "before"),
        ("Cost is not approx. Ten Dollars.", "Ten Dollars", "before"),
    ],
)
async def test_abbreviations_and_numbers_do_not_split_sentence(root, text, quote, position):
    """Abbreviations ('No. 5', 'e.g.', 'U.S.', etc.) and decimals ('1.5') must not falsely end a sentence."""
    office_fixtures.make_txt(root / "abbrev.txt", text)
    res = await verify("abbrev.txt", [quote], include_context=True)
    match = res["results"][0]["matches"][0]
    assert_context_shape(match)
    assert_warns(match, tokens=NEGATION_TOKENS, position=position)


# ---------------------------------------------------------------------------
# 11. Context window cutting and limits (many matches, 200 quotes, spaces, empty)
# ---------------------------------------------------------------------------


async def test_context_window_60_chars_word_boundary_and_scope_limit(root):
    """Context is at most 60 chars per side cut at a word; qualifiers beyond 60 chars are out of warning scope."""
    before_words = " ".join(f"word{i:02d}" for i in range(1, 20))
    after_words = " ".join(f"tail{i:02d}" for i in range(1, 20))
    text = f"The Supplier shall not {before_words} TARGET_QUOTE {after_words} unless waived.\n"
    office_fixtures.make_txt(root / "window.txt", text)

    res = await verify("window.txt", ["TARGET_QUOTE"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    # Cut cleanly at whole words (no truncated "ord12" or "tai")
    assert m["context_before"].split()[0].startswith("word")
    assert m["context_after"].split()[-1].startswith("tail")
    assert len(m["context_after"].split()[-1]) == 6  # "tailXX" intact
    # Both qualifiers are > 60 characters away, so out of window -> None
    assert m["condition_warning"] is None


async def test_limit_many_matches_single_quote(root):
    """A single quote with 25 matches returns 20 matches (MAX_MATCHES_PER_QUOTE), all 20 with context."""
    office_fixtures.make_txt(root / "many.txt", "\n".join(f"Row {i}: token_alpha" for i in range(25)))
    res = await verify("many.txt", ["token_alpha"], include_context=True)
    item = res["results"][0]
    assert item["match_count"] == 25
    assert len(item["matches"]) == 20
    assert item["context_count"] == 20
    for m in item["matches"]:
        assert_context_shape(m)


async def test_limit_40_quotes_shared_200_context_budget(root):
    """40 quotes with 8 matches each share 200 contexts evenly (200 // 40 == 5 each) and emit one cap warning."""
    lines = [f"q{q:03d}_marker" for q in range(40) for _ in range(8)]
    office_fixtures.make_txt(root / "forty.txt", "\n".join(lines))

    quotes = [f"q{q:03d}_marker" for q in range(40)]
    res = await verify("forty.txt", quotes, include_context=True)
    assert len(res["results"]) == 40
    total_contexts = 0
    for item in res["results"]:
        assert item["match_count"] == 8
        assert len(item["matches"]) == 8
        assert item["context_count"] == 5
        total_contexts += item["context_count"]
        for m in item["matches"][:5]:
            assert_context_shape(m)
        for m in item["matches"][5:]:
            assert set(m.keys()) == {"page", "start", "end"}
    assert total_contexts == 200
    assert len(res["warnings"]) == 1
    assert "fewer quotes" in res["warnings"][0].lower()


async def test_limit_200_quotes_with_and_without_cap_warning(root):
    """200 quotes get 200 // 200 == 1 context each; cap warning appears only when matches miss context."""
    # 200 quotes, 2 matches each -> 1 context each + 1 warning
    lines_two = [f"item{q:03d}_val" for q in range(200) for _ in range(2)]
    office_fixtures.make_txt(root / "two_hundred_x2.txt", "\n".join(lines_two))
    quotes = [f"item{q:03d}_val" for q in range(200)]

    res_two = await verify("two_hundred_x2.txt", quotes, include_context=True)
    assert len(res_two["results"]) == 200
    for item in res_two["results"]:
        assert item["match_count"] == 2
        assert item["context_count"] == 1
        assert_context_shape(item["matches"][0])
        assert set(item["matches"][1].keys()) == {"page", "start", "end"}
    assert len(res_two["warnings"]) == 1
    assert "fewer quotes" in res_two["warnings"][0].lower()

    # 200 quotes, 1 match each -> all 200 get context, NO cap warning
    lines_one = [f"item{q:03d}_val" for q in range(200)]
    office_fixtures.make_txt(root / "two_hundred_x1.txt", "\n".join(lines_one))
    res_one = await verify("two_hundred_x1.txt", quotes, include_context=True)
    assert len(res_one["results"]) == 200
    for item in res_one["results"]:
        assert item["match_count"] == 1
        assert item["context_count"] == 1
        assert_context_shape(item["matches"][0])
    assert res_one["warnings"] == []


async def test_limit_very_long_run_of_spaces(root):
    """A very long run of spaces collapses in context so nearby qualifiers stay inside the 60-char window."""
    text = f"The Buyer shall not{' ' * 500}pay the fee{' ' * 500}unless waived.\n"
    office_fixtures.make_txt(root / "spaces.txt", text)

    res = await verify("spaces.txt", ["pay the fee"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    assert m["context_before"] == "The Buyer shall not"
    assert m["context_after"] == "unless waived."
    assert_warns(m, tokens=NEGATION_TOKENS, position="before")
    assert_warns(m, tokens=("unless",), position="after")


async def test_limit_no_quotes_at_all(root):
    """An empty quote list works without ZeroDivisionError both with and without include_context."""
    office_fixtures.make_txt(root / "empty_quotes.txt", "Some text here.\n")
    res_true = await verify("empty_quotes.txt", [], include_context=True)
    res_false = await verify("empty_quotes.txt", [], include_context=False)
    assert res_true["results"] == []
    assert res_true["warnings"] == []
    assert strip_volatile_source(res_true) == strip_volatile_source(res_false)


# ---------------------------------------------------------------------------
# 12. Backward compatibility without include_context (vs base commit 8e42611)
# ---------------------------------------------------------------------------

# Recorded directly from base commit 8e4261182a7c79dbd3dd7494fa1b4724b757367c.
BASE_COMMIT_SNAPSHOTS: list[tuple[str, list[dict], dict]] = [
    (
        "finance.pdf",
        [
            {"quote": "Subtotal: $21,000.00", "page": 1},
            {"quote": "Total Due: $23,480.00", "page": 1},
            {"quote": "Nonexistent phrase", "page": 2},
        ],
        {
            "document": "finance.pdf",
            "source": {"type": "local_file", "format": "pdf", "origin": "finance.pdf"},
            "page_count": 2,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "Subtotal: $21,000.00",
                    "status": "verified",
                    "claimed_page": 1,
                    "matches": [{"page": 1, "start": 386, "end": 406}],
                    "match_count": 1,
                },
                {
                    "quote": "Total Due: $23,480.00",
                    "status": "wrong_page",
                    "claimed_page": 1,
                    "matches": [{"page": 2, "start": 142, "end": 163}],
                    "match_count": 1,
                },
                {
                    "quote": "Nonexistent phrase",
                    "status": "not_found",
                    "claimed_page": 2,
                    "matches": [],
                    "match_count": 0,
                },
            ],
            "warnings": [],
        },
    ),
    (
        "contract.pdf",
        [
            {"quote": "any invoice remaining unpaid after 45 days", "page": 2},
            {"quote": "laws of the State of Delaware"},
        ],
        {
            "document": "contract.pdf",
            "source": {"type": "local_file", "format": "pdf", "origin": "contract.pdf"},
            "page_count": 2,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "any invoice remaining unpaid after 45 days",
                    "status": "verified",
                    "claimed_page": 2,
                    "matches": [{"page": 2, "start": 170, "end": 213}],
                    "match_count": 1,
                },
                {
                    "quote": "laws of the State of Delaware",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 2, "start": 570, "end": 599}],
                    "match_count": 1,
                },
            ],
            "warnings": [],
        },
    ),
    (
        "scanned.pdf",
        [
            {"quote": "SCANNED RECEIPT", "page": 1},
            {"quote": "SCANNED RECEIPT"},
        ],
        {
            "document": "scanned.pdf",
            "source": {"type": "local_file", "format": "pdf", "origin": "scanned.pdf"},
            "page_count": 2,
            "pages_without_text": [1, 2],
            "results": [
                {
                    "quote": "SCANNED RECEIPT",
                    "status": "no_text",
                    "claimed_page": 1,
                    "matches": [],
                    "match_count": 0,
                },
                {
                    "quote": "SCANNED RECEIPT",
                    "status": "no_text",
                    "claimed_page": None,
                    "matches": [],
                    "match_count": 0,
                },
            ],
            "warnings": [],
        },
    ),
    (
        "rich.docx",
        [
            {"quote": "Tổng doanh thu quý 1: 1.250.000 VNĐ"},
            {"quote": "DELETED_CLAUSE"},
        ],
        {
            "document": "rich.docx",
            "source": {"type": "local_file", "format": "docx", "origin": "rich.docx"},
            "page_count": 1,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "Tổng doanh thu quý 1: 1.250.000 VNĐ",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": 38, "end": 73}],
                    "match_count": 1,
                    "locations": [{"page": 1, "location": "paragraph 2"}],
                },
                {
                    "quote": "DELETED_CLAUSE",
                    "status": "not_found",
                    "claimed_page": None,
                    "matches": [],
                    "match_count": 0,
                },
            ],
            "warnings": [
                "Skipped 1 image(s); images are not read (no OCR).",
                "Skipped 1 text box(es) in DOCX.",
                "Skipped 1 comment(s) in DOCX.",
            ],
            "parts": {"1": "blocks 1-11"},
        },
    ),
    (
        "rich.xlsx",
        [
            {"quote": "1250.8"},
            {"quote": "Secret Adjustment", "page": 2},
        ],
        {
            "document": "rich.xlsx",
            "source": {"type": "local_file", "format": "xlsx", "origin": "rich.xlsx"},
            "page_count": 3,
            "pages_without_text": [3],
            "results": [
                {
                    "quote": "1250.8",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": 229, "end": 235}],
                    "match_count": 1,
                    "locations": [
                        {
                            "page": 1,
                            "location": "B4",
                            "formula": "=SUM(B2:B3)",
                            "number_format": "$#,##0.00",
                        }
                    ],
                },
                {
                    "quote": "Secret Adjustment",
                    "status": "verified",
                    "claimed_page": 2,
                    "matches": [{"page": 2, "start": 0, "end": 17}],
                    "match_count": 1,
                    "locations": [{"page": 2, "location": "A1"}],
                },
            ],
            "warnings": [
                'Sheet "Q1" has 1 formula cell(s) without cached values; formula text shown instead.',
                'Sheet "Q1" has hidden row(s): 3; their contents were included.',
                'Sheet "Q1" has hidden column(s): D; their contents were included.',
                'Sheet "HiddenSheet" is hidden (hidden); its contents were included.',
                "Skipped 1 image(s); images are not read (no OCR).",
            ],
            "parts": {"1": 'sheet "Q1"', "2": 'sheet "HiddenSheet"', "3": 'sheet "EmptySheet"'},
        },
    ),
    (
        "doc.html",
        [{"quote": "Net 30 days."}],
        {
            "document": "doc.html",
            "source": {"type": "local_file", "format": "html", "origin": "doc.html"},
            "page_count": 1,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "Net 30 days.",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": 6, "end": 18}],
                    "match_count": 1,
                    "locations": [{"page": 1, "location": 'under "Terms", paragraph 1'}],
                }
            ],
            "warnings": [],
            "parts": {"1": "blocks 1-2"},
        },
    ),
    (
        "doc.csv",
        [{"quote": "$100"}],
        {
            "document": "doc.csv",
            "source": {"type": "local_file", "format": "csv", "origin": "doc.csv"},
            "page_count": 1,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "$100",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": 22, "end": 26}],
                    "match_count": 1,
                    "locations": [{"page": 1, "location": "row 2, column 2 (Price)"}],
                }
            ],
            "warnings": [],
            "parts": {"1": "rows 1-2"},
        },
    ),
    (
        "doc.txt",
        [{"quote": "repeat"}, {"quote": "500"}, {"quote": "-500"}],
        {
            "document": "doc.txt",
            "source": {"type": "local_file", "format": "txt", "origin": "doc.txt"},
            "page_count": 1,
            "pages_without_text": [],
            "results": [
                {
                    "quote": "repeat",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": i * 7, "end": i * 7 + 6} for i in range(20)],
                    "match_count": 25,
                    "locations": [{"page": 1, "location": "line 1"} for _ in range(10)],
                },
                {
                    "quote": "500",
                    "status": "not_found",
                    "claimed_page": None,
                    "matches": [],
                    "match_count": 0,
                },
                {
                    "quote": "-500",
                    "status": "verified",
                    "claimed_page": None,
                    "matches": [{"page": 1, "start": 190, "end": 194}],
                    "match_count": 1,
                    "locations": [{"page": 1, "location": "line 2"}],
                },
            ],
            "warnings": [],
            "parts": {"1": "lines 1-2"},
        },
    ),
    (
        "doc.txt",
        [],
        {
            "document": "doc.txt",
            "source": {"type": "local_file", "format": "txt", "origin": "doc.txt"},
            "page_count": 1,
            "pages_without_text": [],
            "results": [],
            "warnings": [],
            "parts": {"1": "lines 1-2"},
        },
    ),
]


async def test_without_include_context_matches_base_commit(root):
    """Without include_context (and with include_context=False), outputs match base commit 8e42611 exactly."""
    fixtures.make_finance_pdf(root / "finance.pdf")
    fixtures.make_contract_pdf(root / "contract.pdf")
    fixtures.make_scanned_pdf(root / "scanned.pdf")
    office_fixtures.make_docx_rich(root / "rich.docx")
    office_fixtures.make_xlsx_rich(root / "rich.xlsx")
    office_fixtures.make_html(root / "doc.html", "<html><body><h1>Terms</h1><p>Net 30 days.</p></body></html>")
    office_fixtures.make_csv(root / "doc.csv", "Item,Price\nWidget,$100\n")
    office_fixtures.make_txt(root / "doc.txt", ("repeat " * 25) + "\nSigned amount -500.\n")

    forbidden_result_keys = {"context_count"}
    forbidden_match_keys = CONTEXT_MATCH_KEYS | {"matched_text_truncated"}

    for path, quote_dicts, expected in BASE_COMMIT_SNAPSHOTS:
        res_default = await verify(path, quote_dicts)
        assert strip_volatile_source(res_default) == expected

        res_false = await verify(path, quote_dicts, include_context=False)
        assert strip_volatile_source(res_false) == expected

        for res in (res_default, res_false):
            for item in res["results"]:
                assert not (forbidden_result_keys & item.keys())
                for m in item["matches"]:
                    assert not (forbidden_match_keys & m.keys())


# ---------------------------------------------------------------------------
# 13. Regression tests for QA findings selected for fixing (F1–F8)
# ---------------------------------------------------------------------------


async def test_regression_f1_contraction_split_by_line_end_hyphen(root):
    """F1: contractions split across a line-end hyphen ('does-\\nn't', 'would-\\nn't') must warn."""
    office_fixtures.make_txt(
        root / "reg_f1.txt",
        "The Supplier does-\nn't pay the fee.\n\nThe Buyer would-\nn't waive damages.\n",
    )
    res = await verify("reg_f1.txt", ["pay the fee", "waive damages"], include_context=True)
    m1, m2 = res["results"][0]["matches"][0], res["results"][1]["matches"][0]
    assert_context_shape(m1)
    assert_context_shape(m2)
    assert "does-n't" in m1["context_before"]
    assert "would-n't" in m2["context_before"]
    assert_warns(m1, tokens=NEGATION_TOKENS, position="before")
    assert_warns(m2, tokens=NEGATION_TOKENS, position="before")


async def test_regression_f2_lookahead_does_not_cross_paragraph_boundary(root):
    """F2: 'Only' or 'Limited to' starting the next paragraph must not suppress 'not' in the current paragraph."""
    office_fixtures.make_txt(
        root / "reg_f2.txt",
        "This fee is not\n\nOnly for VIPs.\n\nThis charge is not\n\nLimited to Europe.\n",
    )
    res_txt = await verify("reg_f2.txt", ["This fee", "This charge"], include_context=True)
    for item in res_txt["results"]:
        m = item["matches"][0]
        assert_context_shape(m)
        assert_warns(m, tokens=NEGATION_TOKENS, position="after")

    make_docx_simple(root / "reg_f2.docx", paragraphs=["This fee is not", "Only certified vendors apply."])
    res_docx = await verify("reg_f2.docx", ["This fee"], include_context=True)
    m_docx = res_docx["results"][0]["matches"][0]
    assert_context_shape(m_docx)
    assert_warns(m_docx, tokens=NEGATION_TOKENS, position="after")

    office_fixtures.make_html(
        root / "reg_f2.html",
        "<html><body><p>This fee is not</p><p>Only for VIPs</p></body></html>",
    )
    res_html = await verify("reg_f2.html", ["This fee"], include_context=True)
    m_html = res_html["results"][0]["matches"][0]
    assert_context_shape(m_html)
    assert_warns(m_html, tokens=NEGATION_TOKENS, position="after")


async def test_regression_f3_wrapped_three_digit_number_not_list_marker(root):
    """F3: a wrapped sentence ending in a 3-digit number + period ('\\n500. ') is not a list marker."""
    office_fixtures.make_txt(root / "reg_f3.txt", "The Buyer shall not pay more than\n500. Payment is monthly.\n")
    res = await verify("reg_f3.txt", ["500"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    assert_warns(m, tokens=NEGATION_TOKENS, position="before")


async def test_regression_f4_cannot_only_warns(root):
    """F4: 'cannot' always warns, even before 'only' (unlike 'not only ... but also')."""
    office_fixtures.make_txt(root / "reg_f4.txt", "The Supplier cannot only deliver partial orders.\n")
    res = await verify("reg_f4.txt", ["deliver partial orders"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    assert_warns(m, tokens=NEGATION_TOKENS, position="before")


async def test_regression_f5_not_for_sale_and_not_for_resale_warn(root):
    """F5: only 'not-for-profit' is skipped; 'not-for-sale' and 'not-for-resale' still warn."""
    office_fixtures.make_txt(
        root / "reg_f5.txt",
        "These items are not-for-sale in Europe.\n\nThese items are not-for-resale in Europe.\n",
    )
    res = await verify("reg_f5.txt", ["in Europe"], include_context=True)
    m_sale, m_resale = res["results"][0]["matches"]
    assert_context_shape(m_sale)
    assert_context_shape(m_resale)
    assert_warns(m_sale, tokens=NEGATION_TOKENS, position="before")
    assert_warns(m_resale, tokens=NEGATION_TOKENS, position="before")


async def test_regression_f6_can_not_counts_as_not(root):
    """F6: 'can not' counts as 'not', so quoting 'not pay the fee' does not falsely warn 'not (before)'."""
    office_fixtures.make_txt(root / "reg_f6.txt", "The Buyer can not pay the fee.\n")
    res = await verify("reg_f6.txt", ["not pay the fee", "pay the fee"], include_context=True)
    m_with_not = res["results"][0]["matches"][0]
    m_without_not = res["results"][1]["matches"][0]
    assert_context_shape(m_with_not)
    assert_context_shape(m_without_not)
    assert m_with_not["condition_warning"] is None
    assert_warns(m_without_not, tokens=NEGATION_TOKENS, position="before")


async def test_regression_f7_uppercase_semicolon_and_or_inline_marker(root):
    """F7: uppercase '; AND (b)' and '; OR (b)' end the sentence just like lowercase '; and (b)'."""
    office_fixtures.make_txt(
        root / "reg_f7.txt",
        "The fee is $500; AND (b) except for rush orders.\n\nThe fee is $500; OR (b) unless waived.\n",
    )
    res = await verify("reg_f7.txt", ["The fee is $500"], include_context=True)
    m_and, m_or = res["results"][0]["matches"]
    assert_context_shape(m_and)
    assert_context_shape(m_or)
    assert m_and["condition_warning"] is None
    assert m_or["condition_warning"] is None


async def test_regression_f8_bullet_without_space_breaks_list_item(root):
    """F8: bullet '•' without a trailing space still separates list items."""
    office_fixtures.make_txt(
        root / "reg_f8.txt",
        "\u2022Not refundable\n\u2022Standard freight included\n\u2022Except rush\n",
    )
    res = await verify("reg_f8.txt", ["Standard freight included"], include_context=True)
    m = res["results"][0]["matches"][0]
    assert_context_shape(m)
    assert m["condition_warning"] is None
