"""Form fields, added text and marks: PDFium keeps them apart from the text of the page."""

import base64
import io

import pypdfium2 as pdfium
import pytest
from fixtures import make_annotated_pdf, make_finance_pdf
from mcp import Client
from PIL import Image

from deepseek_vision import pdf, server
from deepseek_vision.pdf import extract_pages

FIELD = ("/Subtype/Widget/FT/Tx/T(value)/V($48,500.00)", "$48,500.00")
EMPTY_FIELD = ("/Subtype/Widget/FT/Tx/T(empty)", "")
TYPED = ("/Subtype/FreeText/Contents(New price $7,500.00)/DA(/F1 12 Tf 0 g)", "New price $7,500.00")
STRIKE = ("/Subtype/StrikeOut/QuadPoints[72 712 230 712 72 698 230 698]", "")
QUADS = "/QuadPoints[72 712 230 712 72 698 230 698]"

ADDED = (
    "Page(s) {}: filled form fields or text added to the PDF stand at the end of the page's text, away from their "
    "labels. Check them with render_page_zoom."
)
MARKED = (
    "Page(s) {} have marks that the text does not show, such as strike-outs, ticked boxes, notes, stamps or "
    "signatures. Struck-out text is read like any other. Look at these pages with render_page_zoom."
)


def test_added_text_stands_behind_the_text_of_the_page(tmp_path):
    path = make_annotated_pdf(tmp_path / "a.pdf", [FIELD, EMPTY_FIELD], [EMPTY_FIELD], [TYPED], [TYPED, FIELD], [])
    before = path.read_bytes()
    total, texts, warnings = extract_pages(path)
    own = {number: f"Page {number} declared value:" for number in range(1, 6)}
    assert total == 5
    assert all(texts[number].startswith(text) for number, text in own.items())
    added = {number: texts[number].removeprefix(text).strip() for number, text in own.items()}
    assert added == {1: FIELD[1], 2: "", 3: TYPED[1], 4: f"{TYPED[1]} {FIELD[1]}", 5: ""}
    assert warnings == [ADDED.format("1,3-4")]
    assert extract_pages(path, "2,5")[2] == []  # only the selected pages count
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "mark",
    [
        STRIKE,
        ("/Subtype/Text/Contents(Not agreed)", ""),
        ("/Subtype/Line/L[72 700 200 700]", ""),
        ("/Subtype/Square", ""),
        ("/Subtype/Circle", ""),
        ("/Subtype/Polygon/Vertices[72 700 200 700 90 650]", ""),
        ("/Subtype/PolyLine/Vertices[72 700 200 700 90 650]", ""),
        ("/Subtype/Stamp", ""),
        ("/Subtype/Caret", ""),
        ("/Subtype/Ink/InkList[[72 700 200 700]]", ""),
        ("/Subtype/Widget/FT/Btn/T(box)/V/Yes/AS/Yes", ""),
        ("/Subtype/Widget/FT/Btn/Ff 32768/T(radio)/V/Yes/AS/Yes", ""),
        ("/Subtype/Widget/FT/Sig/T(signed)/V<</Type/Sig/Filter/Adobe.PPKLite/Contents<00>>>", ""),
    ],
)
def test_marks_give_a_warning(tmp_path, mark):
    path = make_annotated_pdf(tmp_path / "a.pdf", [mark, mark], [], [mark])
    plain = {number: f"Page {number} declared value:" for number in (1, 2, 3)}
    assert extract_pages(path) == (3, plain, [MARKED.format("1,3")])
    hidden = make_annotated_pdf(tmp_path / "b.pdf", [(mark[0] + "/F 2", "")])
    assert extract_pages(hidden)[2] == []


@pytest.mark.parametrize(
    "annotation",
    [
        ("/Subtype/Link", ""),
        ("/Subtype/Popup", ""),
        ("/Subtype/Highlight" + QUADS, ""),
        ("/Subtype/Underline" + QUADS, ""),
        EMPTY_FIELD,
        ("/Subtype/Widget/FT/Btn/T(box)/V/Off/AS/Off", "4"),
        ("/Subtype/Widget/FT/Sig/T(unsigned)", ""),
        ("/Subtype/Widget/FT/Tx/T(hidden)/V(SECRET)/F 2", "SECRET"),
        ("/Subtype/Widget/FT/Tx/T(print)/V(SECRET)/F 36", "SECRET"),  # only on paper
    ],
)
def test_other_annotations_change_nothing(tmp_path, annotation):
    path = make_annotated_pdf(tmp_path / "a.pdf", [annotation])
    assert extract_pages(path) == (1, {1: "Page 1 declared value:"}, [])


def test_a_field_that_is_not_on_the_screen_stays_out_next_to_others(tmp_path):
    unseen = ("/Subtype/Widget/FT/Tx/T(print)/V(SECRET)/F 36", "SECRET")
    path = make_annotated_pdf(tmp_path / "a.pdf", [unseen, FIELD])
    text = extract_pages(path)[1][1]
    assert FIELD[1] in text and "SECRET" not in text


def test_the_text_stays_if_the_annotations_cannot_be_added(tmp_path, monkeypatch):
    path = make_annotated_pdf(tmp_path / "a.pdf", [FIELD, STRIKE])
    monkeypatch.setattr(pdf.pdfium_c, "FPDFPage_Flatten", lambda page, flag: pdf.pdfium_c.FLATTEN_FAIL)
    (_, texts, warnings), _ = pdf._extract_pages(path, None)
    assert texts == {1: "Page 1 declared value:"} and warnings == [MARKED.format("1")]


@pytest.mark.parametrize(("memory", "times"), [(2**30, 1), (4, 3)])
def test_long_forms_are_reopened_only_to_save_memory(tmp_path, monkeypatch, memory, times):
    # Building the form takes about 0.4 seconds for 10,000 fields, at each opening.
    path = make_annotated_pdf(tmp_path / "long.pdf", *[[FIELD]] * 45)
    opened, original = [], pdf._open_pdf
    monkeypatch.setattr(pdf, "_open_pdf", lambda path: opened.append(1) or original(path))
    monkeypatch.setattr(pdf, "MAX_MEMORY", memory)
    monkeypatch.setattr(pdf, "_peak_memory", lambda: 2**20)
    (_, texts, warnings), _ = pdf._extract_pages(path, None)
    assert all(text.endswith(FIELD[1]) for text in texts.values()) and warnings == [ADDED.format("1-45")]
    assert len(opened) == times


def test_a_value_without_a_stored_appearance_is_read(tmp_path):
    path = make_annotated_pdf(tmp_path / "a.pdf", [("/Subtype/Widget/FT/Tx/T(value)/V(250.00)/DA(/F1 12 Tf 0 g)", "")])
    plain = path.read_bytes()
    path.write_bytes(plain.replace(b"/AP<<", b"/XX<<"))
    assert extract_pages(path)[1][1].endswith("250.00")


@pytest.mark.anyio
async def test_tools_show_form_fields_and_pass_the_warnings_on(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path))
    make_annotated_pdf(tmp_path / "a.pdf", [FIELD, STRIKE])
    warnings = [ADDED.format("1"), MARKED.format("1")]
    async with Client(server.mcp) as client:
        read = (await client.call_tool("read_source", {"path": "a.pdf"})).structured_content
        assert FIELD[1] in read["text"] and read["warnings"] == warnings
        quotes = [{"quote": FIELD[1], "page": 1}]
        checked = (await client.call_tool("verify_quotes", {"path": "a.pdf", "quotes": quotes})).structured_content
        assert checked["results"][0]["status"] == "verified" and checked["warnings"] == warnings
        for tool, arguments in (("render_page_zoom", {"page": 1, "dpi": 72}), ("render_contact_sheet", {})):
            result = await client.call_tool(tool, {"path": "a.pdf"} | arguments)
            (shown,) = [block for block in result.content if block.type == "image"]
            image = Image.open(io.BytesIO(base64.b64decode(shown.data))).convert("L")
            if tool == "render_page_zoom":
                image = image.crop((200, 142, 400, 162))
                assert image.getextrema()[0] < 128  # the value of the field
            else:
                assert image.width > 200


def test_ordinary_pdfs_are_not_flattened(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf.pdfium_c, "FPDFPage_Flatten", lambda *_: pytest.fail("flattened"))
    path = make_finance_pdf(tmp_path / "a.pdf")
    (total, texts, warnings), _ = pdf._extract_pages(path, None)
    document = pdfium.PdfDocument(path)
    assert texts == {number + 1: page.get_textpage().get_text_range() for number, page in enumerate(document)}
    assert (total, warnings) == (2, [])
