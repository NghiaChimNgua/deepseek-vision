"""Read any supported document as numbered parts of text: PDF pages, slides, worksheets or runs of paragraphs."""

from pathlib import Path
from typing import NamedTuple

from .pdf import DocumentError, extract_pages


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
        count, texts = extract_pages(path, pages)
        return Document(count, {page: Part(f"page {page}", text, []) for page, text in texts.items()}, [])
    raise DocumentError(f"The format {format!r} is not supported yet.")
