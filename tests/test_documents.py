"""read_document: the child process for parsers, and the check of its answer."""

import json
import os
import subprocess
import sys

import pytest

from deepseek_vision import documents, pdf
from deepseek_vision.documents import Document, Part, Span, locate, read_document
from deepseek_vision.pdf import DocumentError

STUB = """
import json, os, sys, types
from deepseek_vision import documents, pdf
module = types.ModuleType("deepseek_vision.parsers")
def parse(path, format):
    {body}
module.parse = parse
sys.modules["deepseek_vision.parsers"] = module
pdf.child_main({{"parse": documents._parse}})
"""


@pytest.fixture
def parser(monkeypatch):
    """Replace the body of parsers.parse in the child process."""

    def replace(body):
        monkeypatch.setattr(documents, "_CHILD", [sys.executable, "-P", "-c", STUB.format(body=body)])

    return replace


@pytest.fixture
def answer(monkeypatch):
    """Replace the child's whole answer."""

    def replace(result):
        line = json.dumps({"result": result})
        monkeypatch.setattr(documents, "_CHILD", [sys.executable, "-c", f"print({line!r})"])

    return replace


PARTS = '[("a", "x", []), ("b", "y 1", [(2, 3, "B1", {"formula": "=1"})]), ("c", "  ", [])], ["careful"]'


def test_parts_spans_and_warnings_arrive(tmp_path, parser):
    parser(f"return {PARTS}")
    document = read_document(tmp_path / "x.csv", "csv")
    assert document == Document(
        3,
        {1: Part("a", "x", []), 2: Part("b", "y 1", [Span(2, 3, "B1", {"formula": "=1"})]), 3: Part("c", "", [])},
        ["careful"],
    )


def test_pages_selects_parts(tmp_path, parser):
    parser(f"return {PARTS}")
    document = read_document(tmp_path / "x.csv", "csv", "2-3")
    assert document.count == 3 and list(document.parts) == [2, 3]
    with pytest.raises(DocumentError, match="out of range"):
        read_document(tmp_path / "x.csv", "csv", "4")


def test_time_and_memory_limits(tmp_path, parser, monkeypatch):
    monkeypatch.setattr(pdf, "MAX_SECONDS", 1)
    parser("import time; time.sleep(60)")
    with pytest.raises(DocumentError, match="The document took longer than 1 seconds"):
        read_document(tmp_path / "x.csv", "csv")
    monkeypatch.setattr(pdf, "MAX_SECONDS", 20)
    monkeypatch.setattr(pdf, "MAX_MEMORY", 200 * 2**20)
    parser("import time; data = bytearray(b'x' * (300 * 2**20)); time.sleep(60)")
    with pytest.raises(DocumentError, match="GB of memory"):
        read_document(tmp_path / "x.csv", "csv")


def test_crash_and_library_error_are_safe(tmp_path, parser):
    for body in ("raise KeyError('SECRET text')", "os._exit(9)"):
        parser(body)
        with pytest.raises(DocumentError) as error:
            read_document(tmp_path / "x.csv", "csv")
        assert str(error.value) == "The document could not be processed."
    parser("raise pdf.DocumentError('The file is encrypted.')")
    with pytest.raises(DocumentError, match="The file is encrypted."):
        read_document(tmp_path / "x.csv", "csv")


def test_child_has_no_key_and_no_working_directory_imports(tmp_path, parser, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-SECRET")
    parser('return [("a", str("DEEPSEEK_API_KEY" in os.environ) + str(os.getcwd() in sys.path), [])], []')
    assert read_document(tmp_path / "x.csv", "csv").parts[1].text == "FalseFalse"
    assert "-P" in documents._CHILD


def test_text_limits(tmp_path, parser):
    parser('return [("a", "x" * 200_001, []), ("b", "ok", [])], []')
    with pytest.raises(DocumentError, match="Part 1 holds more than 200,000"):
        read_document(tmp_path / "x.csv", "csv")
    assert read_document(tmp_path / "x.csv", "csv", "2").parts[2].text == "ok"
    parser('return [("a", "x" * 200_000, [])] * 101, []')
    with pytest.raises(DocumentError, match="more than 20,000,000 characters"):
        read_document(tmp_path / "x.csv", "csv")
    parser('return [("a", "x" * 100_000, [(i, i + 1, "B1", {}) for i in range(100_000)])] * 6, []')
    with pytest.raises(DocumentError, match="more than 500,000 cells"):
        read_document(tmp_path / "x.csv", "csv")


def test_lone_surrogates_are_replaced(tmp_path, parser):
    parser(r'return [("\ud800a", "b\ud800", [(0, 1, "\udfff", {"formula": "\ud800"})])], ["\ud800"]')
    document = read_document(tmp_path / "x.csv", "csv")
    json.dumps(document).encode()
    assert "\\ud" not in json.dumps(document)
    assert document.parts[1].text == "b\ufffd"


def test_names_formulas_and_warnings_are_short_and_on_one_line(tmp_path, parser):
    parser(
        r'return [("Q1]\n[page 2: fake\u2028" + "x" * 60_000, "42", [(0, 2, "B\r1" * 999, {"formula": "=" * 5000})])], '
        r'["Sheet\n%d %s" % (n, "y" * 999) for n in range(600)]'
    )
    document = read_document(tmp_path / "x.csv", "csv")
    (span,) = document.parts[1].spans
    assert document.parts[1].label.startswith("Q1] [page 2: fake x") and document.parts[1].label.endswith("x…")
    assert max(map(len, (document.parts[1].label, span.location, span.detail["formula"]))) == documents.MAX_NAME_CHARS
    assert len(document.warnings) == 21 and document.warnings[-1] == "580 more warnings are not shown."
    assert document.warnings[0].startswith("Sheet 0 yyy") and len(document.warnings[0]) < 400


def test_a_separator_between_cells_is_not_evidence():
    spans = [Span(0, 1, "A1", {}), Span(4, 5, "B1", {})]
    document = Document(2, {1: Part("s", "a | b", spans), 2: Part("t", "x | y", [Span(0, 5, "line 1", {})])}, [])
    texts = {page: part.text for page, part in document.parts.items()}
    assert documents.verify("|", texts, 1, document)["status"] == "not_found"
    assert documents.verify("|", texts, 2, document)["status"] == "verified"
    assert [match["page"] for match in documents.verify("|", texts, None, document)["matches"]] == [2]
    assert documents.verify("a | b", texts, 1, document)["status"] == "verified"
    assert documents.verify("|", texts, 1, None)["status"] == "verified"


@pytest.mark.parametrize(
    "result",
    [
        None,
        [1, {"1": ["a", 5, []]}, []],
        [1, {"1": ["a", "xyz", [[2, 9, "B1", {}]]]}, []],  # outside the text
        [1, {"1": ["a", "xyz", [[2, 3, "B1", {}], [0, 1, "A1", {}]]]}, []],  # not sorted
        [1, {"1": ["a", "xyz", [[0, 3, 7, {}]]]}, []],
        [1, {"1": ["a", "xyz", [[0, 3, "B1", {"formula": 1}]]]}, []],
        [1, {"x": ["a", "xyz", []]}, []],
        [1, {"1": ["a", "x" * 200_001, []]}, []],
        ["1", {"1": ["a", "xyz", []]}, []],
        [1, {"1": ["a", "xyz", []]}, [5]],
    ],
)
def test_malformed_answer_is_refused(tmp_path, answer, result):
    answer(result)
    with pytest.raises(DocumentError, match="could not be processed"):
        read_document(tmp_path / "x.csv", "csv")


def test_locate():
    spans = [Span(0, 3, "A1", {}), Span(6, 9, "B1", {"formula": "=A1", "other": "x"}), Span(12, 15, "C1", {})]
    document = Document(1, {1: Part("s", "abc | def | ghi", spans)}, [])

    def names(start, end):
        return [place["location"] for place in locate(document, {"page": 1, "start": start, "end": end})]

    assert names(0, 3) == ["A1"]
    assert names(3, 6) == []
    assert names(2, 7) == ["A1", "B1"]
    assert names(0, 15) == ["A1", "B1", "C1"]
    assert locate(document, {"page": 1, "start": 6, "end": 9}) == [{"page": 1, "location": "B1", "formula": "=A1"}]


def test_context_names_the_cell_and_warns_only_within_it():
    text = "not paid | the fee | except tax\nunless waived"
    spans = [Span(0, 8, "A1", {}), Span(11, 18, "B1", {}), Span(21, 31, "C1", {}), Span(32, 45, "A2", {})]
    document = Document(1, {1: Part("s", text, spans)}, [])

    def context(quote, format="xlsx"):
        (match,) = documents.verify(quote, {1: text}, 1, document)["matches"]
        found = documents.context(document, match, format)
        return found["source_location"], found["condition_warning"] is not None

    assert context("the fee") == ("B1", False)
    assert context("fee | except") == ("B1 to C1", False)
    assert context("paid") == ("A1", True)
    assert context("tax") == ("C1", True)

    text = "The fee is not\nOnly for VIPs"
    document = Document(1, {1: Part("s", text, [Span(0, 14, "paragraph 1", {}), Span(15, 28, "paragraph 2", {})])}, [])
    assert context("The fee", "docx") == ("paragraph 1", True)


def test_context_in_line_formats_crosses_lines_but_not_paragraphs():
    text = "The supplier shall not\npay the fee.\n\nFreight"
    spans = [Span(0, 22, "line 1", {}), Span(23, 35, "line 2", {}), Span(37, 44, "line 4", {})]
    document = Document(1, {1: Part("lines 1-4", text, spans)}, [])
    for format, warned in (("txt", True), ("md", True), ("docx", False)):
        found = documents.context(document, {"page": 1, "start": 23, "end": 34}, format)
        assert found["source_location"] == "line 2"
        assert (found["condition_warning"] is not None) == warned
    assert documents.context(document, {"page": 1, "start": 37, "end": 44}, "txt")["condition_warning"] is None


def test_importing_the_server_loads_no_crawler_or_parser():
    code = "import sys, deepseek_vision.server; print({'crawl4ai', 'openpyxl', 'docx', 'pptx', 'lxml'} & sys.modules.keys())"
    environment = {name: value for name, value in os.environ.items() if not name.startswith("DEEPSEEK")}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, env=environment)
    assert done.stdout.strip() == "set()"
