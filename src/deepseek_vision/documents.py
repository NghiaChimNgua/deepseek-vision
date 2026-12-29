"""Read any supported document as numbered parts of text: PDF pages, slides, worksheets or runs of paragraphs.

Other formats than PDF are parsed only in a child process, which is this module started as a program.
"""

import re
import sys
from bisect import bisect_right
from pathlib import Path
from typing import Any, NamedTuple

from .pdf import MAX_PAGE_CHARS, MAX_TEXT_CHARS, DocumentError, child_main, extract_pages, parse_pages, run_child

# Every span becomes objects in the server, outside the limits of the child process.
MAX_SPANS = 500_000
_KIND = "document"
_ADVICE = "Try a smaller document."
_FAILED = f"The {_KIND} could not be processed."
_CHILD = [sys.executable, "-P", "-m", "deepseek_vision.documents"]
_SURROGATE = re.compile("[\ud800-\udfff]")


class Span(NamedTuple):
    """Where a piece of a part's text comes from; start and end are offsets into Part.text."""

    start: int
    end: int
    location: str  # "B7", "paragraph 12", "table 2, row 3, cell 1", "row 5, column 2", "line 10"
    detail: dict[str, str]  # {}, or for XLSX "formula" and "number_format"


class Part(NamedTuple):
    label: str  # "page 3", 'sheet "Q1", rows 1-400', "slide 2", "paragraphs 1-80"
    text: str  # "" if there is nothing to read
    spans: list[Span]  # sorted, not overlapping; [] for PDF


class Document(NamedTuple):
    count: int  # number of parts in the whole document
    parts: dict[int, Part]  # the selected parts, numbered from 1
    warnings: list[str]


def read_document(path: Path, format: str, pages: str | None = None) -> Document:
    """Read the selected parts of a resolved file. ``pages`` selects parts by number, such as "1-3,7"."""
    if format == "pdf":
        return pdf_document(*extract_pages(path, pages))
    result, _ = run_child(_CHILD, _KIND, _ADVICE, "parse", path, format, pages)
    try:
        return _checked(*result)
    except (ValueError, TypeError, AttributeError):
        raise DocumentError(_FAILED) from None


def pdf_document(count: int, texts: dict[int, str]) -> Document:
    return Document(count, {page: Part(f"page {page}", text, []) for page, text in texts.items()}, [])


def locate(document: Document, match: dict[str, int]) -> list[dict[str, Any]]:
    """Where a match of ``verify_quote`` is, as precisely as the format allows; [] for PDF."""
    spans = document.parts[match["page"]].spans
    first = bisect_right(spans, match["start"], key=lambda span: span.end)
    places = []
    for span in spans[first:]:
        if span.start >= match["end"]:
            break
        detail = {name: span.detail[name] for name in ("formula", "number_format") if name in span.detail}
        places.append({"page": match["page"], "location": span.location} | detail)
    return places


def _checked(count: Any, raw_parts: Any, warnings: Any) -> Document:
    """The child's answer, if it has the promised shape; the child read an untrusted file."""
    parts = {}
    for number, (label, text, raw_spans) in raw_parts.items():
        spans = [Span(*span) for span in raw_spans]
        end = 0
        for span in spans:
            if not end <= span.start <= span.end <= len(text) or not _all_text(span.location, *span.detail.values()):
                raise ValueError("invalid span")
            end = span.end
        parts[int(number)] = Part(label, text, spans)
        if not _all_text(label, text) or len(text) > MAX_PAGE_CHARS:
            raise ValueError("invalid part")
    if type(count) is not int or not _all_text(*warnings):
        raise ValueError("invalid document")
    return Document(count, parts, warnings)


def _all_text(*values: Any) -> bool:
    return all(isinstance(value, str) for value in values)


def _parse(path: Path, format: str, pages: str | None) -> tuple[tuple[int, dict[int, tuple], list[str]], bytes]:
    from .parsers import parse  # only here, so that the server never loads the parser libraries

    parts, warnings = parse(path, format)
    selected = {}
    for number in parse_pages(pages, len(parts)):
        label, text, spans = parts[number - 1]
        if len(text) > MAX_PAGE_CHARS:
            raise DocumentError(
                f"Part {number} holds more than {MAX_PAGE_CHARS:,} characters of text, which is the limit for one part."
            )
        # Half an emoji is a valid str, but it cannot be sent to the host.
        spans = [
            (start, end, _clean(location), {name: _clean(value) for name, value in detail.items()})
            for start, end, location, detail in spans
        ]
        selected[number] = (_clean(label), _clean(text), spans) if text.strip() else (_clean(label), "", [])
    if sum(len(text) for _, text, _ in selected.values()) > MAX_TEXT_CHARS:
        raise DocumentError(f"The document holds more than {MAX_TEXT_CHARS:,} characters of text, which is the limit.")
    if sum(len(spans) for _, _, spans in selected.values()) > MAX_SPANS:
        raise DocumentError(
            f"The document has more than {MAX_SPANS:,} cells or paragraphs, which is the limit. "
            "Select fewer parts with the pages argument if the tool has one, or split the document."
        )
    return (len(parts), selected, [_clean(warning) for warning in warnings]), b""


def _clean(text: str) -> str:
    return _SURROGATE.sub("\ufffd", text)


if __name__ == "__main__":
    child_main({"parse": _parse})
