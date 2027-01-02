"""Read-only, offline document parsers producing numbered text parts with exact location spans."""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
import os
import re
import stat
import zipfile
from collections.abc import Callable, Iterable
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from lxml import etree, html as lxml_html

from .pdf import DocumentError

FORMATS: tuple[str, ...] = ("docx", "xlsx", "pptx", "html", "csv", "md", "txt")

# Hard resource limits checked before or during parsing.
MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_ZIP_MEMBERS = 5_000
MAX_ZIP_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # 300 MB
MAX_ZIP_RATIO = 100
_MIN_ZIP_RATIO_CHECK_BYTES = 1 * 1024 * 1024  # avoid false positives on tiny repetitive XML members
MAX_TEXT_CHARS = 20_000_000
MAX_PART_TARGET_CHARS = 20_000
MAX_PART_TARGET_BLOCKS = 150  # keeps long tables within a single 32k-token extraction answer
MAX_BLOCK_CHARS = 200_000
MAX_PART_CHARS = 200_000
MAX_SHEET_CELLS = 200_000
MAX_SLIDES = 500
MAX_TABLE_COLSPAN = 1_000
_MAX_COLSPAN_PAD = 100
_MAX_XLSX_COL_GAP = 100
_MAX_XLSX_PAD = 3_000_000  # empty cells for wide gaps in the whole workbook: 9 of its 20 million characters
_MAX_CHART_POINTS = 100_000

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"
_BINARY_MAGICS: tuple[bytes, ...] = (
    b"%PDF-",
    _ZIP_MAGIC,
    b"PK\x05\x06",
    _OLE2_MAGIC,
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
)
_ENCRYPTED_MARKERS = (
    "EncryptedPackage".encode("utf-16-le"),
    "EncryptionInfo".encode("utf-16-le"),
)
_MACRO_SUFFIXES = frozenset({".docm", ".xlsm", ".pptm"})
_OOXML_REQUIRED: dict[str, tuple[str, ...]] = {
    "docx": ("word/document.xml", "wordprocessingml.document.main"),
    "xlsx": ("xl/workbook.xml", "spreadsheetml.sheet.main"),
    "pptx": ("ppt/presentation.xml", "presentationml.presentation.main"),
}
_MACRO_CONTENT_TYPE_RE = re.compile(rb"macroenabled|vbaproject", re.IGNORECASE)
_XML_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_DTD_UTF16LE_RE = re.compile(
    b"<\\x00!\\x00(?:[Dd]\\x00[Oo]\\x00[Cc]\\x00[Tt]\\x00[Yy]\\x00[Pp]\\x00[Ee]\\x00"
    b"|[Ee]\\x00[Nn]\\x00[Tt]\\x00[Ii]\\x00[Tt]\\x00[Yy]\\x00)"
)
_XML_DTD_UTF16BE_RE = re.compile(
    b"\\x00<\\x00!(?:\\x00[Dd]\\x00[Oo]\\x00[Cc]\\x00[Tt]\\x00[Yy]\\x00[Pp]\\x00[Ee]"
    b"|\\x00[Ee]\\x00[Nn]\\x00[Tt]\\x00[Ii]\\x00[Tt]\\x00[Yy])"
)


class Block(NamedTuple):
    """One paragraph, table row, sheet row, or line without a trailing line break."""

    text: str
    cells: list[tuple[int, int, str, dict[str, str]]]
    starts_part: str | None


class SpanTuple(NamedTuple):
    """Character range inside PartTuple.text mapped to a structural location."""

    start: int
    end: int
    location: str
    detail: dict[str, str]


class PartTuple(NamedTuple):
    """One numbered part returned by parse(): (label, text, spans)."""

    label: str
    text: str
    spans: list[SpanTuple]


def _validate_file(path: Path) -> int:
    """Ensure path is an accessible regular file within MAX_FILE_BYTES; return its byte size."""
    try:
        st = os.stat(path)
    except OSError:
        raise DocumentError("Document file does not exist or is not accessible.") from None
    if not stat.S_ISREG(st.st_mode):
        raise DocumentError("Document path must be a regular file.")
    if st.st_size > MAX_FILE_BYTES:
        limit_mb = MAX_FILE_BYTES // (1024 * 1024)
        raise DocumentError(f"The file exceeds the {limit_mb} MB size limit.")
    return st.st_size


def _read_bytes(path: Path) -> bytes:
    """Read file bytes after size validation, raising a safe DocumentError on I/O failure."""
    _validate_file(path)
    try:
        data = path.read_bytes()
    except OSError:
        raise DocumentError("Document file could not be read.") from None
    if len(data) > MAX_FILE_BYTES:
        limit_mb = MAX_FILE_BYTES // (1024 * 1024)
        raise DocumentError(f"The file exceeds the {limit_mb} MB size limit.")
    return data


def _reject_binary_bytes(raw: bytes, fmt: str) -> None:
    """Reject obvious binary payloads passed to text-based parsers."""
    for magic in _BINARY_MAGICS:
        if raw.startswith(magic):
            raise DocumentError(f"File content does not match the expected {fmt} format.")
    if raw[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        return
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return
    if b"\x00" in raw:
        raise DocumentError(f"File content does not match the expected {fmt} format.")


def _decode_text(raw: bytes, fmt: str, warnings: list[str]) -> str:
    """Decode text bytes: UTF-16 with BOM, UTF-8(-sig), else cp1252 with a warning."""
    _reject_binary_bytes(raw, fmt)
    if not raw:
        return ""
    if raw[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        try:
            return raw.decode("utf-32")
        except UnicodeDecodeError:
            raise DocumentError(f"The {fmt} file has invalid UTF-32 text.") from None
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            raise DocumentError(f"The {fmt} file has invalid UTF-16 text.") from None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        warnings.append("File is not valid UTF-8; decoded as cp1252.")
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("cp1252", errors="replace")


def _check_xml_dtd_bytes(chunk: bytes, tail: bytes) -> bytes:
    """Reject XML DTD/ENTITY declarations in a streaming byte window; return overlap tail."""
    window = tail + chunk
    if _XML_DTD_RE.search(window) or _XML_DTD_UTF16LE_RE.search(window) or _XML_DTD_UTF16BE_RE.search(window):
        raise DocumentError("XML DTD and entity declarations are not permitted in Office documents.")
    return window[-32:]


def _validate_ooxml_zip(path: Path, fmt: str) -> None:
    """Validate an OOXML archive for encryption, legacy format, macros, zip bombs, and XML DTDs."""
    _validate_file(path)
    if path.suffix.lower() in _MACRO_SUFFIXES:
        raise DocumentError(
            "Macro-enabled Office files (.docm, .xlsm, .pptm) are not supported because macros are never executed."
        )
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
            if head == _OLE2_MAGIC:
                probe = head + fh.read(2 * 1024 * 1024)
                if any(marker in probe for marker in _ENCRYPTED_MARKERS):
                    raise DocumentError("The file is encrypted or password-protected and cannot be opened.")
                raise DocumentError(
                    "Legacy binary Office files (.doc, .xls, .ppt) are not supported; "
                    "convert to .docx, .xlsx, or .pptx."
                )
    except DocumentError:
        raise
    except OSError:
        raise DocumentError("Document file could not be read.") from None

    if not head.startswith(_ZIP_MAGIC):
        if any(head.startswith(m) for m in _BINARY_MAGICS) or not head:
            raise DocumentError(f"File content does not match the expected {fmt} format.")
        raise DocumentError(f"File content does not match the expected {fmt} format.")

    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                raise DocumentError(f"The archive has more than {MAX_ZIP_MEMBERS:,} members, which is the limit.")

            declared_uncompressed = 0
            declared_compressed = 0
            member_names: set[str] = set()
            for info in infos:
                if info.flag_bits & 0x1:
                    raise DocumentError("The file is encrypted or password-protected and cannot be opened.")
                if info.file_size < 0 or info.compress_size < 0:
                    raise DocumentError(f"The {fmt} file is corrupt or truncated.")
                declared_uncompressed += info.file_size
                declared_compressed += info.compress_size
                if declared_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    limit_mb = MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)
                    raise DocumentError(f"The uncompressed archive exceeds the {limit_mb} MB limit.")
                if (
                    info.file_size > _MIN_ZIP_RATIO_CHECK_BYTES
                    and info.file_size > max(info.compress_size, 1) * MAX_ZIP_RATIO
                ):
                    raise DocumentError("The archive compression ratio exceeds the safety limit.")
                lower_name = info.filename.lower()
                if lower_name.endswith("vbaproject.bin") or lower_name.endswith("vbadata.xml"):
                    raise DocumentError(
                        "Macro-enabled Office files (.docm, .xlsm, .pptm) are not supported "
                        "because macros are never executed."
                    )
                member_names.add(info.filename)

            if (
                declared_uncompressed > _MIN_ZIP_RATIO_CHECK_BYTES
                and declared_uncompressed > max(declared_compressed, 1) * MAX_ZIP_RATIO
            ):
                raise DocumentError("The archive compression ratio exceeds the safety limit.")

            if "[Content_Types].xml" not in member_names:
                raise DocumentError(f"File content does not match the expected {fmt} format.")

            # Stream-check all non-media members for actual inflated size (guards lied headers) and DTD/XXE.
            _media_exts = (
                ".png",
                ".jpg",
                ".jpeg",
                ".gif",
                ".bmp",
                ".tif",
                ".tiff",
                ".webp",
                ".emf",
                ".wmf",
                ".ico",
                ".mp3",
                ".mp4",
                ".wav",
                ".ttf",
                ".otf",
                ".woff",
                ".woff2",
            )
            actual_total = 0
            content_types_bytes = b""
            for info in infos:
                lower_name = info.filename.lower()
                is_media = (
                    "/media/" in lower_name
                    or "/embeddings/" in lower_name
                    or "/printersettings/" in lower_name
                    or lower_name.endswith(_media_exts)
                )
                if is_media:
                    actual_total += info.file_size
                    continue
                tail = b""
                member_bytes = 0
                chunks: list[bytes] | None = [] if info.filename == "[Content_Types].xml" else None
                with zf.open(info, "r") as stream:
                    while True:
                        chunk = stream.read(65_536)
                        if not chunk:
                            break
                        member_bytes += len(chunk)
                        actual_total += len(chunk)
                        if actual_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                            limit_mb = MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)
                            raise DocumentError(f"The uncompressed archive exceeds the {limit_mb} MB limit.")
                        if (
                            member_bytes > _MIN_ZIP_RATIO_CHECK_BYTES
                            and member_bytes > max(info.compress_size, 1) * MAX_ZIP_RATIO
                        ):
                            raise DocumentError("The archive compression ratio exceeds the safety limit.")
                        tail = _check_xml_dtd_bytes(chunk, tail)
                        if chunks is not None:
                            chunks.append(chunk)
                if chunks is not None:
                    content_types_bytes = b"".join(chunks)

            if _MACRO_CONTENT_TYPE_RE.search(content_types_bytes):
                raise DocumentError(
                    "Macro-enabled Office files (.docm, .xlsm, .pptm) are not supported "
                    "because macros are never executed."
                )

            required_member, required_ct = _OOXML_REQUIRED[fmt]
            if required_member not in member_names and required_ct.encode("ascii") not in content_types_bytes:
                raise DocumentError(f"File content does not match the expected {fmt} format.")
    except DocumentError:
        raise
    except (zipfile.BadZipFile, EOFError, OSError, RuntimeError, ValueError):
        raise DocumentError(f"The {fmt} file is corrupt or truncated.") from None


def _join_cells(
    items: Iterable[tuple[str, str, dict[str, str]]],
    *,
    starts_part: str | None = None,
    preserve_empty: bool = True,
) -> Block:
    """Join row cells with ' | ', keeping empty slots before the last filled cell (without spans)."""
    seq = list(items)
    if preserve_empty:
        while seq and not seq[-1][0]:
            seq.pop()
    else:
        seq = [item for item in seq if item[0]]
    if not seq:
        return Block("", [], starts_part)

    parts: list[str] = []
    cells: list[tuple[int, int, str, dict[str, str]]] = []
    pos = 0
    for cell_text, location, detail in seq:
        if parts:
            pos += 3  # len(" | ")
        start = pos
        end = pos + len(cell_text)
        parts.append(cell_text)
        if cell_text:
            cells.append((start, end, location, detail))
        pos = end
    return Block(" | ".join(parts), cells, starts_part)


def _assemble_parts(
    blocks: Iterable[Block],
    *,
    label_part: Callable[[str | None, int, list[SpanTuple], int, int], str],
    empty_label: str = "document",
    preserve_blank_blocks: bool = False,
) -> list[PartTuple]:
    """Join blocks with '\\n' into parts, splitting at starts_part or once a part reaches 20,000 chars."""
    parts: list[PartTuple] = []
    total_chars = 0

    current_base_label: str | None = None
    split_index = 0
    chunks: list[str] = []
    spans: list[SpanTuple] = []
    cursor = 0
    has_started = False
    first_block_idx = 0
    last_block_idx = 0

    def flush() -> None:
        nonlocal chunks, spans, cursor, has_started, first_block_idx, last_block_idx
        if not has_started:
            return
        text = "\n".join(chunks)
        label = label_part(current_base_label, split_index, spans, first_block_idx, last_block_idx)
        parts.append(PartTuple(label, text, spans))
        chunks = []
        spans = []
        cursor = 0
        has_started = False

    for block_idx, block in enumerate(blocks, start=1):
        block_len = len(block.text)
        if block_len > MAX_BLOCK_CHARS:
            raise DocumentError(
                f"A block holds more than {MAX_BLOCK_CHARS:,} characters, which is the limit for one block."
            )

        if block.starts_part is not None:
            flush()
            current_base_label = block.starts_part
            split_index = 0
            has_started = True
            first_block_idx = block_idx
            last_block_idx = block_idx
            if not block.text and not preserve_blank_blocks:
                continue
        else:
            if has_started and chunks:
                projected = cursor + 1 + block_len
                if (
                    len(chunks) >= MAX_PART_TARGET_BLOCKS
                    or cursor >= MAX_PART_TARGET_CHARS
                    or projected > MAX_PART_CHARS
                ):
                    flush()
                    split_index += 1
                    has_started = True
                    first_block_idx = block_idx
                    last_block_idx = block_idx
            if not has_started:
                has_started = True
                first_block_idx = block_idx
                last_block_idx = block_idx

        if not block.text and not preserve_blank_blocks:
            continue

        sep = 1 if chunks else 0
        offset = cursor + sep
        chunks.append(block.text)
        for c_start, c_end, location, detail in block.cells:
            spans.append(SpanTuple(offset + c_start, offset + c_end, location, detail))
        cursor = offset + block_len
        last_block_idx = block_idx

        total_chars += sep + block_len
        if total_chars > MAX_TEXT_CHARS:
            raise DocumentError(
                f"The document holds more than {MAX_TEXT_CHARS:,} characters of text, which is the limit."
            )

    flush()
    if not parts:
        return [PartTuple(empty_label, "", [])]
    return parts


def _parse_lines(path: Path, fmt: str) -> tuple[list[PartTuple], list[str]]:
    """Parse plain text or Markdown line by line as written."""
    warnings: list[str] = []
    raw = _read_bytes(path)
    text = _decode_text(raw, fmt, warnings)
    if not text:
        return [PartTuple("lines 0", "", [])], warnings

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    lines = normalized.split("\n")

    def iter_blocks() -> Iterable[Block]:
        for line_num, line in enumerate(lines, start=1):
            if len(line) > MAX_BLOCK_CHARS:
                raise DocumentError(
                    f"Line {line_num} holds more than {MAX_BLOCK_CHARS:,} characters, which is the limit for one block."
                )
            cells = [(0, len(line), f"line {line_num}", {})] if line else []
            yield Block(line, cells, None)

    def label_lines(_base: str | None, _split: int, _spans: list[SpanTuple], first: int, last: int) -> str:
        return f"line {first}" if first == last else f"lines {first}-{last}"

    parts = _assemble_parts(iter_blocks(), label_part=label_lines, empty_label="lines 0", preserve_blank_blocks=True)
    return parts, warnings


# Prefer tab, semicolon, pipe over comma when consistent (comma may be a decimal or thousands separator).
_CSV_DELIMITERS = ("\t", ";", "|", ",")
_CSV_NUMERIC_RE = re.compile(r"^[+-]?(?:\d[\d,._ ]*|\.\d+)(?:%|e[+-]?\d+)?$", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sniff_csv_delimiter(text: str) -> str:
    """Pick the best delimiter among tab, semicolon, pipe, and comma using modal column count."""
    sample = text[:65_536]
    sample_lines = [line for line in sample.splitlines() if line.strip()][:50]
    if not sample_lines:
        return ","

    sample_body = "\n".join(sample_lines)
    best_delim: str | None = None
    best_score: tuple[int, int, int, int] = (-1, -1, -99, -1)
    for priority, delim in enumerate(_CSV_DELIMITERS):
        col_counts: dict[int, int] = {}
        unbalanced_quotes = False
        try:
            reader = csv.reader(io.StringIO(sample_body, newline=""), delimiter=delim)
            for row in reader:
                if not row:
                    continue
                if any(cell.count('"') % 2 == 1 for cell in row):
                    unbalanced_quotes = True
                n = len(row)
                if n >= 2:
                    col_counts[n] = col_counts.get(n, 0) + 1
        except csv.Error:
            continue
        if not col_counts:
            continue
        # Most frequent column count > 1 (ties go to more columns); title/footer rows cost every candidate equally.
        mode_cols, mode_rows = max(col_counts.items(), key=lambda kv: (kv[1], kv[0]))
        clean_quotes = 0 if unbalanced_quotes else 1
        # Prefer clean quotes, then most rows at modal count, then non-comma priority (for decimal/thousands commas),
        # then more columns.
        score = (clean_quotes, mode_rows, -priority, mode_cols)
        if score > best_score:
            best_score = score
            best_delim = delim

    if best_delim is not None:
        return best_delim

    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(_CSV_DELIMITERS))
        if dialect.delimiter in _CSV_DELIMITERS:
            return dialect.delimiter
    except csv.Error:
        pass

    return ","


def _extract_csv_headers(row: list[str]) -> dict[int, str]:
    """Return 1-based column -> header label when row 1 looks like clean column headers."""
    non_empty = [(idx, cell.strip()) for idx, cell in enumerate(row, start=1) if cell.strip()]
    if not non_empty:
        return {}
    has_text_header = any(
        len(val) <= 60 and not _CONTROL_RE.search(val) and not _CSV_NUMERIC_RE.fullmatch(val) for _, val in non_empty
    )
    if not has_text_header:
        return {}
    headers: dict[int, str] = {}
    for idx, val in non_empty:
        if len(val) <= 60 and not _CONTROL_RE.search(val):
            headers[idx] = val
    return headers


_CSV_SEP_HINT_RE = re.compile(r'^"?sep=([^\r\n"])"?$', re.IGNORECASE)


def _strip_csv_sep_hint(text: str) -> tuple[str | None, str]:
    """Extract Excel's leading 'sep=<char>' hint line if present, returning (delimiter, remaining_text)."""
    first_nl = text.find("\n")
    first_cr = text.find("\r")
    if first_nl == -1 and first_cr == -1:
        first_line, rest = text, ""
    elif first_cr != -1 and (first_nl == -1 or first_cr < first_nl):
        first_line = text[:first_cr]
        rest = text[first_cr + 2 :] if text[first_cr : first_cr + 2] == "\r\n" else text[first_cr + 1 :]
    else:
        first_line = text[:first_nl]
        rest = text[first_nl + 1 :]
    m_sep = _CSV_SEP_HINT_RE.match(first_line)
    if m_sep:
        return m_sep.group(1), rest
    return None, text


def _parse_csv(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse a CSV/TSV file with sniffed delimiter, encoding fallback, and row/column spans."""
    warnings: list[str] = []
    raw = _read_bytes(path)
    text = _decode_text(raw, "csv", warnings)
    if not text or not text.strip():
        return [PartTuple("rows 0", "", [])], warnings

    hint_delim, text = _strip_csv_sep_hint(text)
    if hint_delim is not None:
        if not text or not text.strip():
            return [PartTuple("rows 0", "", [])], warnings
        delimiter = hint_delim
    else:
        delimiter = _sniff_csv_delimiter(text)
    prev_limit = csv.field_size_limit()
    csv.field_size_limit(MAX_BLOCK_CHARS + 1024)
    row_numbers: list[int] = []
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        headers: dict[int, str] = {}

        def iter_blocks() -> Iterable[Block]:
            nonlocal headers
            try:
                for row_num, row in enumerate(reader, start=1):
                    if row_num == 1:
                        headers = _extract_csv_headers(row)
                    items: list[tuple[str, str, dict[str, str]]] = []
                    for col_num, raw_cell in enumerate(row, start=1):
                        cell = raw_cell.replace("\r\n", "\n").replace("\r", "\n")
                        if not cell:
                            items.append(("", "", {}))
                            continue
                        if len(cell) > MAX_BLOCK_CHARS:
                            raise DocumentError(
                                f"Row {row_num}, column {col_num} holds more than {MAX_BLOCK_CHARS:,} characters, "
                                "which is the limit for one block."
                            )
                        loc = f"row {row_num}, column {col_num}"
                        if row_num > 1 and col_num in headers:
                            loc = f"{loc} ({headers[col_num]})"
                        items.append((cell, loc, {}))
                    block = _join_cells(items)
                    if block.text:
                        row_numbers.append(row_num)
                        yield block
            except csv.Error:
                raise DocumentError(
                    f"A CSV field is malformed or exceeds the {MAX_BLOCK_CHARS:,}-character block limit."
                ) from None

        def label_rows(_base: str | None, _split: int, _spans: list[SpanTuple], first: int, last: int) -> str:
            r_first = row_numbers[first - 1]
            r_last = row_numbers[last - 1]
            return f"row {r_first}" if r_first == r_last else f"rows {r_first}-{r_last}"

        parts = _assemble_parts(iter_blocks(), label_part=label_rows, empty_label="rows 0")
    finally:
        csv.field_size_limit(prev_limit)
    return parts, warnings


_HTML_SKIP_TAGS = frozenset({"head", "script", "style", "noscript", "template", "iframe", "object", "embed"})
_HTML_HEADING_TAGS: dict[str, int] = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_HTML_INLINE_TAGS = frozenset(
    {
        "a",
        "abbr",
        "acronym",
        "b",
        "bdi",
        "bdo",
        "big",
        "cite",
        "code",
        "data",
        "del",
        "dfn",
        "em",
        "font",
        "i",
        "ins",
        "kbd",
        "mark",
        "nobr",
        "output",
        "q",
        "rp",
        "rt",
        "ruby",
        "s",
        "samp",
        "slot",
        "small",
        "span",
        "strike",
        "strong",
        "sub",
        "sup",
        "time",
        "tt",
        "u",
        "var",
        "wbr",
    }
)
_HTML_STRIKE_TAGS = frozenset({"del", "s", "strike"})
_HTML_OWN_RULE_INLINE = frozenset({"sup", "sub", "wbr"})
_HTML_BLOCK_LABELS: dict[str, tuple[str, str]] = {
    "p": ("paragraph", "paragraph"),
    "li": ("list_item", "list item"),
    "blockquote": ("blockquote", "blockquote"),
    "pre": ("pre", "preformatted"),
    "dt": ("dt", "term"),
    "dd": ("dd", "definition"),
    "figcaption": ("figcaption", "caption"),
    "address": ("address", "address"),
    "summary": ("summary", "summary"),
    "option": ("option", "option"),
    "button": ("button", "button"),
    "label": ("label", "label"),
}
_DISPLAY_NONE_RE = re.compile(r"(?:^|;)\s*display\s*:\s*none(?:\s*!important)?\s*(?:;|$)", re.IGNORECASE)
_VISIBILITY_HIDDEN_RE = re.compile(
    r"(?:^|;)\s*visibility\s*:\s*(?:hidden|collapse)(?:\s*!important)?\s*(?:;|$)", re.IGNORECASE
)
_STYLE_DISPLAY_RE = re.compile(r"(?:^|;)\s*display\s*:\s*([a-z-]+)", re.IGNORECASE)
_STYLE_FLOAT_RE = re.compile(r"(?:^|;)\s*float\s*:\s*(left|right|inline-start|inline-end)\b", re.IGNORECASE)
_STYLE_POS_RE = re.compile(r"(?:^|;)\s*position\s*:\s*(absolute|fixed)\b", re.IGNORECASE)
_STYLE_SUPER_RE = re.compile(r"(?:^|;)\s*vertical-align\s*:\s*super\b", re.IGNORECASE)
_STYLE_LINE_THROUGH_RE = re.compile(r"(?:^|;)\s*text-decoration(?:-line)?\s*:[^;]*\bline-through\b", re.IGNORECASE)
_HTML_VISIBLE_INPUT_TYPES = frozenset(
    {"", "text", "number", "date", "month", "week", "time", "datetime-local", "email", "tel", "url"}
)
_XML_DECL_RE = re.compile(r"^\s*<\?xml\b[^>]*\?>", re.IGNORECASE)
_HTML_COMMENT_BYTES_RE = re.compile(rb"<!--.*?-->", re.DOTALL)
_CLOSING_BODY_HTML_RE = re.compile(r"</(?:body|html)\s*>", re.IGNORECASE)
_CLOSING_P_RE = re.compile(r"</p\s*>", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t\r\n\f]+")
_HSPACE_RE = re.compile(r"[ \t\r\f]+")
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]*?\bcharset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)

# WHATWG Encoding Standard labels accepted by browsers; non-browser codecs (utf-7, punycode, etc.) are excluded.
_HTML_CHARSET_MAP: dict[str, str] = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "unicode-1-1-utf-8": "utf-8",
    # Per HTML spec, <meta charset="utf-16*"> is treated as UTF-8 when no UTF-16 BOM is present.
    "utf-16": "utf-8",
    "utf-16le": "utf-8",
    "utf-16be": "utf-8",
    "iso-8859-1": "cp1252",
    "iso8859-1": "cp1252",
    "iso88591": "cp1252",
    "iso_8859-1": "cp1252",
    "latin1": "cp1252",
    "latin-1": "cp1252",
    "l1": "cp1252",
    "ascii": "cp1252",
    "us-ascii": "cp1252",
    "ansi_x3.4-1968": "cp1252",
    "cp1252": "cp1252",
    "windows-1252": "cp1252",
    "x-cp1252": "cp1252",
    "gb2312": "gbk",
    "gb_2312": "gbk",
    "gb_2312-80": "gbk",
    "csgb2312": "gbk",
    "chinese": "gbk",
    "gbk": "gbk",
    "x-gbk": "gbk",
    "gb18030": "gb18030",
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "sjis": "cp932",
    "s_jis": "cp932",
    "ms_kanji": "cp932",
    "csshiftjis": "cp932",
    "x-sjis": "cp932",
    "cp932": "cp932",
    "windows-31j": "cp932",
    "euc-kr": "cp949",
    "cseuckr": "cp949",
    "korean": "cp949",
    "ks_c_5601-1987": "cp949",
    "ks_c_5601-1989": "cp949",
    "ksc5601": "cp949",
    "ksc_5601": "cp949",
    "cp949": "cp949",
    "windows-949": "cp949",
    "euc-jp": "euc_jp",
    "iso-2022-jp": "iso2022_jp",
    "big5": "big5hkscs",
    "big5-hkscs": "big5hkscs",
    "koi8-r": "koi8_r",
    "koi8-u": "koi8_u",
    "ibm866": "cp866",
    "cp866": "cp866",
    "macintosh": "mac_roman",
    "x-mac-cyrillic": "mac_cyrillic",
    "tis-620": "cp874",
    "windows-874": "cp874",
    "iso-8859-2": "iso8859_2",
    "iso-8859-3": "iso8859_3",
    "iso-8859-4": "iso8859_4",
    "iso-8859-5": "iso8859_5",
    "iso-8859-6": "iso8859_6",
    "iso-8859-7": "iso8859_7",
    "iso-8859-8": "iso8859_8",
    "iso-8859-8-i": "iso8859_8",
    "iso-8859-10": "iso8859_10",
    "iso-8859-13": "iso8859_13",
    "iso-8859-14": "iso8859_14",
    "iso-8859-15": "iso8859_15",
    "iso-8859-16": "iso8859_16",
    "windows-1250": "cp1250",
    "cp1250": "cp1250",
    "windows-1251": "cp1251",
    "cp1251": "cp1251",
    "windows-1253": "cp1253",
    "cp1253": "cp1253",
    "windows-1254": "cp1254",
    "cp1254": "cp1254",
    "windows-1255": "cp1255",
    "cp1255": "cp1255",
    "windows-1256": "cp1256",
    "cp1256": "cp1256",
    "windows-1257": "cp1257",
    "cp1257": "cp1257",
    "windows-1258": "cp1258",
    "cp1258": "cp1258",
}


def _decode_html_bytes(raw: bytes, warnings: list[str]) -> str:
    """Decode HTML bytes: BOM wins, valid non-ASCII UTF-8 overrides non-UTF-8 <meta charset>, else declared/UTF-8."""
    _reject_binary_bytes(raw, "html")
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            warnings.append("HTML file contained invalid UTF-8 byte(s); invalid bytes were replaced.")
            return raw.decode("utf-8-sig", errors="replace")
    if raw[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff") or raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return _decode_text(raw, "html", warnings)

    # Strip HTML comments before scanning for <meta charset=...> so commented tags are ignored.
    head = _HTML_COMMENT_BYTES_RE.sub(b"", raw[:4096])
    match = _META_CHARSET_RE.search(head)
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").strip().lower()
        codec_name = _HTML_CHARSET_MAP.get(declared)
        if codec_name:
            if codec_name != "utf-8" and not raw.isascii():
                try:
                    utf8_text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    utf8_text = None
                if utf8_text is not None:
                    warnings.append(
                        f"The page names the charset {declared}, but its bytes are valid UTF-8; it was read as UTF-8."
                    )
                    return utf8_text
            try:
                return raw.decode(codec_name)
            except UnicodeDecodeError:
                warnings.append(f"HTML file contained invalid {codec_name} byte(s); invalid bytes were replaced.")
                return raw.decode(codec_name, errors="replace")

    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        replaced = raw.decode("utf-8-sig", errors="replace")
        valid_mb = sum(1 for ch in replaced if ord(ch) >= 0x80 and ch != "\ufffd")
        bad_count = replaced.count("\ufffd")
        if valid_mb > 0 and bad_count <= max(2, valid_mb) and bad_count * 20 <= len(replaced):
            warnings.append("HTML file contained invalid UTF-8 byte(s); invalid bytes were replaced.")
            return replaced
        warnings.append("File is not valid UTF-8; decoded as cp1252.")
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("cp1252", errors="replace")


def _html_tag(el: object) -> str | None:
    tag = getattr(el, "tag", None)
    return tag.lower() if isinstance(tag, str) else None


def _html_skip_reason(el: object) -> str | None:
    tag = _html_tag(el)
    if tag is None or tag in _HTML_SKIP_TAGS:
        return "skip"
    attrib = el.attrib
    if "hidden" in attrib:
        return "skip"
    if tag == "dialog" and "open" not in attrib:
        return "skip"
    style = attrib.get("style")
    if style and (_DISPLAY_NONE_RE.search(style) or _VISIBILITY_HIDDEN_RE.search(style)):
        return "display_none"
    return None


def _html_keeps_place(el: object) -> bool:
    """Return True for visibility:hidden/collapse (keeps layout place), False for display:none."""
    return _html_skip_reason(el) == "display_none" and not _DISPLAY_NONE_RE.search(el.attrib.get("style") or "")


def _html_is_sup(el: object, tag: str | None) -> bool:
    if tag == "sup":
        return True
    style = el.attrib.get("style")
    return bool(style and _STYLE_SUPER_RE.search(style))


def _html_is_strike(el: object, tag: str | None) -> bool:
    if tag in _HTML_STRIKE_TAGS:
        return True
    style = el.attrib.get("style")
    return bool(style and _STYLE_LINE_THROUGH_RE.search(style))


def _html_input_value(el: object) -> str:
    """Return the visible value of a text-like HTML <input>, or '' for non-visible/control types."""
    itype = (el.attrib.get("type") or "").strip().lower()
    if itype not in _HTML_VISIBLE_INPUT_TYPES:
        return ""
    return (el.attrib.get("value") or "").strip()


def _html_is_hidden_input(el: object) -> bool:
    return (el.attrib.get("type") or "").strip().lower() == "hidden"


def _html_select_selected_options(select_el: object) -> list[object] | None:
    """Return selected visible <option> elements in document order, or None if none are marked selected."""
    selected: list[object] = []
    stack: list[object] = list(reversed(list(select_el)))
    while stack:
        node = stack.pop()
        if _html_skip_reason(node) is not None:
            continue
        ntag = _html_tag(node)
        if ntag == "option":
            if "selected" in node.attrib:
                selected.append(node)
        else:
            stack.extend(reversed(list(node)))
    return selected if selected else None


def _html_style_layout(el: object) -> tuple[bool, bool]:
    """Return (is_block_by_style, children_are_blocks) from an element's inline style."""
    style = el.attrib.get("style")
    if not style:
        return False, False
    is_block = False
    kids_block = False
    for m in _STYLE_DISPLAY_RE.finditer(style):
        val = m.group(1).lower()
        if val not in ("inline", "none", "contents"):
            is_block = True
        if val in ("flex", "inline-flex", "grid", "inline-grid"):
            kids_block = True
    if not is_block and (_STYLE_FLOAT_RE.search(style) or _STYLE_POS_RE.search(style)):
        is_block = True
    return is_block, kids_block


def _html_with_headings(headings: list[tuple[int, str]], elem_loc: str) -> str:
    if not headings:
        return elem_loc
    path = " > ".join(f'"{title}"' for _, title in headings)
    return f"under {path}, {elem_loc}"


def _last_nonempty_char(pieces: list[str]) -> str:
    for piece in reversed(pieces):
        if piece:
            return piece[-1]
    return ""


def _html_compute_pure_inline(root: object) -> tuple[set[object], set[object], set[object], set[object]]:
    """Bottom-up O(N) pass: returns (pure_inline_contents, style_block_elements, holds_real_table, has_text)."""
    pure_contents: set[object] = set()
    style_blocks: set[object] = set()
    has_text: set[object] = set()
    cell_text_count: dict[object, int] = {}
    has_real_row: set[object] = set()
    real_tables: set[object] = set()
    holds_real_table: set[object] = set()
    # Iterative post-order: (el, visited, parent_kids_block)
    stack: list[tuple[object, bool, bool]] = [(root, False, False)]
    while stack:
        el, visited, parent_kids_block = stack.pop()
        if not visited:
            if _html_skip_reason(el) is not None:
                continue
            is_sb, kids_block = _html_style_layout(el)
            if is_sb or parent_kids_block:
                style_blocks.add(el)
            stack.append((el, True, parent_kids_block))
            for child in el:
                stack.append((child, False, kids_block))
        else:
            tag = _html_tag(el)
            ok = True
            el_has_text = bool(el.text and any(not ch.isspace() for ch in el.text))
            if tag == "input" and _html_input_value(el):
                el_has_text = True
            el_cell_count = 0
            el_has_real_row = False
            el_holds_real = False
            loose_cell_count = 0
            for child in el:
                if child.tail and any(not ch.isspace() for ch in child.tail):
                    el_has_text = True
                if _html_skip_reason(child) is not None:
                    continue
                ctag = _html_tag(child)
                if child in has_text:
                    el_has_text = True
                if ctag == "table":
                    if child in real_tables or child in holds_real_table:
                        el_holds_real = True
                else:
                    if child in holds_real_table:
                        el_holds_real = True
                    if ctag in ("td", "th"):
                        c_cnt = cell_text_count.get(child, 0)
                        el_cell_count += c_cnt
                        loose_cell_count += c_cnt
                    else:
                        el_cell_count += cell_text_count.get(child, 0)
                        if child in has_real_row:
                            el_has_real_row = True
                if ctag in ("br", "img", "input"):
                    continue
                if ctag not in _HTML_INLINE_TAGS or child in style_blocks or child not in pure_contents:
                    ok = False
            if ok:
                pure_contents.add(el)
            if el_has_text:
                has_text.add(el)
            if tag in ("td", "th"):
                cell_text_count[el] = 1 if el_has_text else 0
            elif tag == "table":
                cell_text_count[el] = 0
                if el_has_real_row or loose_cell_count >= 2:
                    real_tables.add(el)
            else:
                cell_text_count[el] = el_cell_count
                if (tag == "tr" and el_cell_count >= 2) or (tag != "tr" and el_has_real_row):
                    has_real_row.add(el)
            if el_holds_real:
                holds_real_table.add(el)
    return pure_contents, style_blocks, holds_real_table, has_text


def _needs_touch_space(left_ch: str, right_ch: str) -> bool:
    """Separate touching inline elements when both border chars are letters/digits and at least one is a digit."""
    return left_ch.isalnum() and right_ch.isalnum() and (left_ch.isdigit() or right_ch.isdigit())


def _html_collect_inline(
    root: object,
    state: dict[str, int],
    *,
    style_blocks: set[object] | None = None,
    preserve_ws: bool = False,
    strip: bool = True,
) -> str:
    """Iteratively collect visible text under root in O(N), separating blocks and digit-adjacent touching inlines."""
    pieces: list[str] = []
    last_ch = ""
    nonws_count = 0
    # When two inline elements touch directly (close then open with nothing between), insert a space only if both
    # touching characters are letters/digits (isalnum) and at least one is a digit; sup/sub/wbr keep their own rules.
    prev_closed_inline: str | None = None
    has_nested_row_break = False
    line_start = 0  # nonws_count at the start of the current line; only rows of nested tables start a new one

    def emit(s: str, *, clear_touch: bool = True) -> None:
        nonlocal last_ch, nonws_count, prev_closed_inline
        if not s:
            return
        if not preserve_ws:
            s = _WS_RE.sub(" ", s)
        pieces.append(s)
        last_ch = s[-1]
        if any(not ch.isspace() for ch in s):
            nonws_count += 1
        if clear_touch:
            prev_closed_inline = None

    def end_line() -> None:
        nonlocal last_ch, prev_closed_inline, has_nested_row_break, line_start
        if nonws_count > line_start:
            pieces.append("\n")
            last_ch, prev_closed_inline = "\n", None
            has_nested_row_break = True
            line_start = nonws_count

    def first_nonempty_char_after(idx: int) -> str:
        for i in range(idx + 1, len(pieces)):
            if pieces[i]:
                return pieces[i][0]
        return ""

    # Stack entries: (phase, node, meta)
    # phase 0: enter node; phase 1: emit node.tail; phase 2: exit wrapper.
    stack: list[tuple[int, object, object]] = [(0, root, None)]
    while stack:
        phase, node, meta = stack.pop()
        if phase == 1:
            if node.tail:
                if (prev_closed_inline == "sup" and last_ch.isdigit() and node.tail[0].isdigit()) or (
                    prev_closed_inline == "input" and last_ch.isalnum() and node.tail[0].isalnum()
                ):
                    emit(" ", clear_touch=True)
                emit(node.tail, clear_touch=True)
            continue
        if phase == 2:
            kind = meta[0]  # type: ignore[index]
            if kind == "sup":
                _, slot, need_caret = meta  # type: ignore[misc]
                first_ch = first_nonempty_char_after(slot)
                if need_caret and first_ch and not first_ch.isspace() and first_ch != "^":
                    pieces[slot] = "^"
                if first_ch:
                    prev_closed_inline = "sup"
            elif kind == "strike":
                _, start_nonws, tag_name, touch_slot, prev_ch, saved_prev, from_input = meta  # type: ignore[misc]
                if nonws_count > start_nonws:
                    state["strikethrough"] += 1
                if touch_slot is not None:
                    first_ch = first_nonempty_char_after(touch_slot)
                    if first_ch and (
                        (from_input and prev_ch.isalnum() and first_ch.isalnum())
                        or _needs_touch_space(prev_ch, first_ch)
                    ):
                        pieces[touch_slot] = " "
                prev_closed_inline = tag_name if nonws_count > start_nonws else saved_prev
            elif kind == "inline":
                _, start_nonws, tag_name, touch_slot, prev_ch, saved_prev, from_input = meta  # type: ignore[misc]
                if touch_slot is not None:
                    first_ch = first_nonempty_char_after(touch_slot)
                    if first_ch and (
                        (from_input and prev_ch.isalnum() and first_ch.isalnum())
                        or _needs_touch_space(prev_ch, first_ch)
                    ):
                        pieces[touch_slot] = " "
                prev_closed_inline = tag_name if nonws_count > start_nonws else saved_prev
            elif kind == "sep":
                _, start_len, strike_nonws = meta  # type: ignore[misc]
                if strike_nonws is not None and nonws_count > strike_nonws:
                    state["strikethrough"] += 1
                if len(pieces) > start_len:
                    emit(" ", clear_touch=True)
            elif kind == "row":
                _, strike_nonws = meta  # type: ignore[misc]
                if strike_nonws is not None and nonws_count > strike_nonws:
                    state["strikethrough"] += 1
                end_line()
            elif kind == "cell":
                _, slot, start_nonws, start_line, is_strike_cell = meta  # type: ignore[misc]
                if nonws_count > start_nonws:
                    if line_start == start_line < start_nonws:
                        pieces[slot] = " | "
                    if is_strike_cell:
                        state["strikethrough"] += 1
                    emit(" ", clear_touch=True)
            continue

        if node is not root:
            reason = _html_skip_reason(node)
            if reason == "display_none":
                state["display_none"] += 1
                if _html_keeps_place(node):
                    emit(" ", clear_touch=True)
                continue
            if reason == "skip":
                continue

        tag = _html_tag(node)
        if tag == "img":
            state["images"] += 1
            continue
        if tag == "br":
            emit("\n" if preserve_ws else " ", clear_touch=True)
            continue
        if tag == "input":
            val = _html_input_value(node)
            if val:
                if last_ch.isalnum() and val[0].isalnum():
                    emit(" ", clear_touch=True)
                emit(val, clear_touch=True)
                prev_closed_inline = "input"
            elif not _html_is_hidden_input(node):
                emit(" ", clear_touch=True)
            continue

        if node is not root:
            is_sb = (style_blocks is not None and node in style_blocks) or (
                style_blocks is None and _html_style_layout(node)[0]
            )
            is_sup_node = _html_is_sup(node, tag)
            is_strike_node = _html_is_strike(node, tag)
            if is_sup_node and not is_sb:
                need_caret = last_ch.isdigit() and prev_closed_inline != "sup"
                slot = len(pieces)
                pieces.append("")
                prev_closed_inline = None
                stack.append((2, node, ("sup", slot, need_caret)))
            elif tag == "tr":
                end_line()
                stack.append((2, node, ("row", nonws_count if is_strike_node else None)))
            elif tag in ("td", "th"):
                stack.append((2, node, ("cell", len(pieces), nonws_count, line_start, is_strike_node)))
                pieces.append("")  # becomes " | " if this line has text before and in this cell
                last_ch, prev_closed_inline = " ", None
            elif tag not in _HTML_INLINE_TAGS or is_sb:
                if pieces and last_ch not in (" ", "\n"):
                    emit(" ", clear_touch=True)
                stack.append((2, node, ("sep", len(pieces), nonws_count if is_strike_node else None)))
            else:
                touch_slot: int | None = None
                prev_ch = ""
                saved_prev = prev_closed_inline
                from_input = prev_closed_inline == "input"
                if prev_closed_inline is not None and (
                    prev_closed_inline in ("sup", "input")
                    or (prev_closed_inline not in _HTML_OWN_RULE_INLINE and tag not in _HTML_OWN_RULE_INLINE)
                ):
                    touch_slot = len(pieces)
                    pieces.append("")
                    prev_ch = last_ch
                prev_closed_inline = None
                if is_strike_node:
                    stack.append((2, node, ("strike", nonws_count, tag, touch_slot, prev_ch, saved_prev, from_input)))
                else:
                    stack.append((2, node, ("inline", nonws_count, tag, touch_slot, prev_ch, saved_prev, from_input)))

        if tag == "select":
            selected_opts = _html_select_selected_options(node)
            if selected_opts is not None:
                for opt in reversed(selected_opts):
                    stack.append((0, opt, None))
                continue

        if node.text:
            emit(node.text, clear_touch=True)

        children = list(node)
        for child in reversed(children):
            stack.append((1, child, None))
            stack.append((0, child, None))

    if nonws_count > 0 and _html_is_strike(root, _html_tag(root)):
        state["strikethrough"] += 1

    raw = "".join(pieces)
    if preserve_ws:
        return raw.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if has_nested_row_break:
        lines = []
        for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            cleaned_line = _HSPACE_RE.sub(" ", line).strip()
            if cleaned_line:
                lines.append(cleaned_line)
        return "\n".join(lines)
    collapsed = _WS_RE.sub(" ", raw)
    return collapsed.strip() if strip else collapsed


def _html_parse_span_attr(val: str | None) -> int:
    if not val:
        return 1
    try:
        parsed = int(val.strip())
        return parsed if parsed >= 1 else 1
    except ValueError:
        return 1


def _html_parse_rowspan_attr(val: str | None) -> int:
    """Parse HTML rowspan: 0 means 'until end of current row group', negative/invalid defaults to 1."""
    if not val:
        return 1
    try:
        parsed = int(val.strip())
        return parsed if parsed >= 0 else 1
    except ValueError:
        return 1


def _html_contains_table_part(el: object, targets: frozenset[str]) -> bool:
    """Return True if el has a visible descendant in targets without crossing into a nested <table>."""
    stack = list(el)
    while stack:
        child = stack.pop()
        if _html_skip_reason(child) is not None:
            continue
        ctag = _html_tag(child)
        if ctag == "table":
            continue
        if ctag in targets:
            return True
        stack.extend(child)
    return False


def _html_extract_table(
    table_el: object,
    headings: list[tuple[int, str]],
    state: dict[str, int],
    style_blocks: set[object],
    holds_real_table: set[object],
    has_text: set[object],
    walk_container: Callable[[object], Iterable[Block]],
) -> Iterable[Block]:
    """Extract one HTML table row by row, walking layout rows with real nested tables cell by cell."""
    t_idx = 0
    if table_el in has_text and _html_is_strike(table_el, "table"):
        state["strikethrough"] += 1

    def ensure_table_idx() -> int:
        nonlocal t_idx
        if t_idx == 0:
            state["table"] += 1
            t_idx = state["table"]
        return t_idx

    row_idx = 0
    active_rowspans: dict[int, float] = {}  # column -> last 1-based row covered from above

    def emit_row(
        cells: list[object],
        stray_texts: list[str],
        *,
        from_tr: bool = False,
        hidden_row: bool = False,
    ) -> Iterable[Block]:
        nonlocal row_idx
        for stray in stray_texts:
            cleaned = _WS_RE.sub(" ", stray).strip()
            if cleaned:
                tbl_no = ensure_table_idx()
                state["block"] += 1
                loc = _html_with_headings(headings, f"table {tbl_no}, text block {state['block']}")
                yield Block(cleaned, [(0, len(cleaned), loc, {})], None)
        if not cells:
            if from_tr:
                row_idx += 1
            return
        row_idx += 1
        items: list[tuple[str, str, dict[str, str]]] = []
        col_cursor = 0
        cell_idx = 0
        is_layout_row = not hidden_row and any(cell in holds_real_table for cell in cells)

        def consume_rowspans() -> None:
            nonlocal col_cursor
            while active_rowspans.get(col_cursor, 0) >= row_idx:
                if not is_layout_row:
                    items.append(("", "", {}))
                col_cursor += 1

        if is_layout_row:
            for cell in cells:
                consume_rowspans()
                colspan = _html_parse_span_attr(cell.attrib.get("colspan"))
                rowspan = _html_parse_rowspan_attr(cell.attrib.get("rowspan"))
                if colspan > MAX_TABLE_COLSPAN or rowspan > MAX_TABLE_COLSPAN:
                    state["huge_spans"] += 1
                    if colspan > MAX_TABLE_COLSPAN:
                        colspan = 1
                    if rowspan > MAX_TABLE_COLSPAN:
                        rowspan = 1
                width = min(colspan, _MAX_COLSPAN_PAD)
                height = rowspan
                if rowspan != 1:
                    last_row = row_idx + height - 1 if rowspan else float("inf")
                    for col in range(col_cursor, min(col_cursor + width, MAX_TABLE_COLSPAN)):
                        active_rowspans[col] = max(active_rowspans.get(col, 0), last_row)
                col_cursor += width
                yield from walk_container(cell)
            return

        tbl_no = ensure_table_idx()
        for cell in cells:
            consume_rowspans()
            cell_idx += 1
            colspan = _html_parse_span_attr(cell.attrib.get("colspan"))
            rowspan = _html_parse_rowspan_attr(cell.attrib.get("rowspan"))
            if colspan > MAX_TABLE_COLSPAN or rowspan > MAX_TABLE_COLSPAN:
                state["huge_spans"] += 1
                if colspan > MAX_TABLE_COLSPAN:
                    colspan = 1
                if rowspan > MAX_TABLE_COLSPAN:
                    rowspan = 1
            width = min(colspan, _MAX_COLSPAN_PAD)
            height = rowspan
            if hidden_row or _html_skip_reason(cell) is not None:
                if not hidden_row:
                    state["display_none"] += 1
                text = ""
            else:
                text = _html_collect_inline(cell, state, style_blocks=style_blocks)
            loc = _html_with_headings(headings, f"table {tbl_no}, row {row_idx}, cell {cell_idx}")
            items.append((text, loc, {}))
            if rowspan != 1:
                last_row = row_idx + height - 1 if rowspan else float("inf")
                for col in range(col_cursor, min(col_cursor + width, MAX_TABLE_COLSPAN)):
                    active_rowspans[col] = max(active_rowspans.get(col, 0), last_row)
            for _ in range(width - 1):
                items.append(("", "", {}))
            col_cursor += width

        block = _join_cells(items)
        if block.text:
            yield block

    def collect_tr_cells(tr_el: object) -> tuple[list[object], list[str]]:
        """Collect all td/th cells inside a tr (unwrapping forms/custom wrappers) plus any stray text."""
        cells: list[object] = []
        stray: list[str] = []
        if tr_el.text and tr_el.text.strip():
            stray.append(tr_el.text)
        # Iterative DFS inside tr: (kind, payload)
        stack: list[tuple[str, object]] = []
        for child in reversed(list(tr_el)):
            if child.tail and child.tail.strip():
                stack.append(("text", child.tail))
            stack.append(("el", child))
        while stack:
            kind, payload = stack.pop()
            if kind == "text":
                stray.append(str(payload))
                continue
            node = payload
            reason = _html_skip_reason(node)
            tag = _html_tag(node)
            if tag in ("td", "th") and _html_keeps_place(node):
                cells.append(node)
                continue
            if reason == "display_none":
                state["display_none"] += 1
                continue
            if reason == "skip":
                continue
            if tag in ("td", "th"):
                cells.append(node)
            elif tag != "table" and _html_contains_table_part(node, frozenset({"td", "th"})):
                if node.text and node.text.strip():
                    stray.append(node.text)
                for sub in reversed(list(node)):
                    if sub.tail and sub.tail.strip():
                        stack.append(("text", sub.tail))
                    stack.append(("el", sub))
            else:
                txt = _html_collect_inline(node, state, style_blocks=style_blocks)
                if txt:
                    stray.append(txt)
        return cells, stray

    # Walk all children of table_el, unwrapping thead/tbody/tfoot and any wrapper containing tr/td/th.
    loose_cells: list[object] = []
    loose_stray: list[str] = []

    def flush_loose() -> Iterable[Block]:
        if loose_cells or loose_stray:
            c, s = list(loose_cells), list(loose_stray)
            loose_cells.clear()
            loose_stray.clear()
            yield from emit_row(c, s)

    stack: list[tuple[str, object]] = []
    for child in reversed(list(table_el)):
        if child.tail and child.tail.strip():
            stack.append(("text", child.tail))
        stack.append(("el", child))
    if table_el.text and table_el.text.strip():
        stack.append(("text", table_el.text))

    row_or_cell = frozenset({"tr", "td", "th"})
    while stack:
        kind, payload = stack.pop()
        if kind == "end_group":
            yield from flush_loose()
            active_rowspans.clear()
            continue
        if kind == "text":
            txt = _WS_RE.sub(" ", str(payload)).strip()
            if txt:
                yield from flush_loose()
                tbl_no = ensure_table_idx()
                state["block"] += 1
                loc = _html_with_headings(headings, f"table {tbl_no}, text block {state['block']}")
                yield Block(txt, [(0, len(txt), loc, {})], None)
            continue

        node = payload
        reason = _html_skip_reason(node)
        tag = _html_tag(node)
        if tag in ("td", "th") and _html_keeps_place(node):
            loose_cells.append(node)
            continue
        if reason == "display_none":
            state["display_none"] += 1
            if tag == "tr" and _html_keeps_place(node):
                yield from flush_loose()
                counted = state["display_none"]
                yield from emit_row(collect_tr_cells(node)[0], [], from_tr=True, hidden_row=True)
                state["display_none"] = counted
            continue
        if reason == "skip":
            continue
        if tag == "caption":
            yield from flush_loose()
            cap = _html_collect_inline(node, state, style_blocks=style_blocks)
            if cap:
                tbl_no = ensure_table_idx()
                loc = _html_with_headings(headings, f"table {tbl_no}, caption")
                yield Block(cap, [(0, len(cap), loc, {})], None)
        elif tag == "tr":
            yield from flush_loose()
            if node in has_text and _html_is_strike(node, tag):
                state["strikethrough"] += 1
            cells, stray = collect_tr_cells(node)
            yield from emit_row(cells, stray, from_tr=True)
        elif tag in ("td", "th"):
            loose_cells.append(node)
        elif tag in ("thead", "tbody", "tfoot"):
            yield from flush_loose()
            if node in has_text and _html_is_strike(node, tag):
                state["strikethrough"] += 1
            active_rowspans.clear()
            stack.append(("end_group", None))
            for sub in reversed(list(node)):
                if sub.tail and sub.tail.strip():
                    stack.append(("text", sub.tail))
                stack.append(("el", sub))
            if node.text and node.text.strip():
                stack.append(("text", node.text))
        elif tag != "table" and _html_contains_table_part(node, row_or_cell):
            yield from flush_loose()
            for sub in reversed(list(node)):
                if sub.tail and sub.tail.strip():
                    stack.append(("text", sub.tail))
                stack.append(("el", sub))
            if node.text and node.text.strip():
                stack.append(("text", node.text))
        elif tag == "table":
            yield from flush_loose()
            yield from _html_extract_table(
                node, headings, state, style_blocks, holds_real_table, has_text, walk_container
            )
        else:
            yield from flush_loose()
            txt = _html_collect_inline(node, state, style_blocks=style_blocks)
            if txt:
                tbl_no = ensure_table_idx()
                state["block"] += 1
                loc = _html_with_headings(headings, f"table {tbl_no}, text block {state['block']}")
                yield Block(txt, [(0, len(txt), loc, {})], None)

    yield from flush_loose()


def _parse_html(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse static or rendered HTML into visible text blocks with heading-path locations."""
    warnings: list[str] = []
    raw = _read_bytes(path)
    text = _decode_html_bytes(raw, warnings)
    if not text or not text.strip():
        return [PartTuple("html", "", [])], warnings

    cleaned = _XML_DECL_RE.sub("", text, count=1)
    # Strip optional closing </body>/</html> so trailing content or second documents are not dropped by libxml2,
    # and turn stray </p> into an empty paragraph boundary matching browser rendering.
    cleaned = _CLOSING_BODY_HTML_RE.sub("", cleaned)
    cleaned = _CLOSING_P_RE.sub("</p><p></p>", cleaned)

    parser = lxml_html.HTMLParser(no_network=True, huge_tree=False, recover=True, remove_comments=False)
    try:
        doc = lxml_html.fromstring(cleaned, parser=parser)
    except (ValueError, TypeError):
        return [PartTuple("html", "", [])], warnings
    except Exception:
        raise DocumentError("The html file is corrupt or could not be parsed.") from None

    for err in parser.error_log:
        if err.type_name == "ERR_RESOURCE_LIMIT" or "Excessive depth" in err.message:
            raise DocumentError("HTML document exceeds the maximum nesting depth.")

    # Walk the full parsed root (head is skipped by _HTML_SKIP_TAGS), so multiple bodies are all visited.
    root = doc
    pure_inline_contents, style_blocks, holds_real_table, has_text = _html_compute_pure_inline(root)

    state: dict[str, int] = {
        "display_none": 0,
        "images": 0,
        "huge_spans": 0,
        "strikethrough": 0,
        "table": 0,
        "block": 0,
        "paragraph": 0,
        "list_item": 0,
        "blockquote": 0,
        "pre": 0,
        "dt": 0,
        "dd": 0,
        "figcaption": 0,
        "address": 0,
        "summary": 0,
        "option": 0,
        "button": 0,
        "label": 0,
    }
    headings: list[tuple[int, str]] = []

    def iter_blocks_from(start_el: object) -> Iterable[Block]:
        inline_buf: list[str] = []
        last_buf_ch = ""
        prev_buf_inline: str | None = None

        def append_inline(s: str, *, closed_tag: str | None = None) -> None:
            nonlocal last_buf_ch, prev_buf_inline
            if not s:
                return
            inline_buf.append(s)
            last_buf_ch = s[-1]
            prev_buf_inline = closed_tag

        def flush_inline() -> Block | None:
            nonlocal last_buf_ch, prev_buf_inline
            if not inline_buf:
                last_buf_ch = ""
                prev_buf_inline = None
                return None
            joined = _WS_RE.sub(" ", "".join(inline_buf)).strip()
            inline_buf.clear()
            last_buf_ch = ""
            prev_buf_inline = None
            if not joined:
                return None
            state["block"] += 1
            loc = _html_with_headings(headings, f"text block {state['block']}")
            return Block(joined, [(0, len(joined), loc, {})], None)

        # Iterative traversal: ("enter", el) | ("flush", None) | ("tail", text)
        stack: list[tuple[str, object]] = [("enter", start_el)]
        while stack:
            action, payload = stack.pop()
            if action == "tail":
                if isinstance(payload, str) and payload:
                    if (prev_buf_inline == "sup" and last_buf_ch.isdigit() and payload[0].isdigit()) or (
                        prev_buf_inline == "input" and last_buf_ch.isalnum() and payload[0].isalnum()
                    ):
                        append_inline(" ", closed_tag=None)
                    append_inline(payload, closed_tag=None)
                continue
            if action == "flush":
                blk = flush_inline()
                if blk is not None:
                    yield blk
                continue

            el = payload
            reason = _html_skip_reason(el)
            if reason == "display_none":
                state["display_none"] += 1
                if _html_keeps_place(el):
                    append_inline(" ", closed_tag=None)
                continue
            if reason == "skip":
                continue

            tag = _html_tag(el)
            if tag == "img":
                state["images"] += 1
                continue
            if tag == "br":
                append_inline(" ", closed_tag=None)
                continue
            if tag == "input":
                val = _html_input_value(el)
                if val:
                    if last_buf_ch.isalnum() and val[0].isalnum():
                        append_inline(" ", closed_tag=None)
                    append_inline(val, closed_tag="input")
                elif not _html_is_hidden_input(el):
                    append_inline(" ", closed_tag=None)
                continue
            if tag == "select":
                selected_opts = _html_select_selected_options(el)
                if selected_opts is not None:
                    blk = flush_inline()
                    if blk is not None:
                        yield blk
                    stack.append(("flush", None))
                    for opt in reversed(selected_opts):
                        stack.append(("enter", opt))
                    continue

            if tag in _HTML_HEADING_TAGS:
                blk = flush_inline()
                if blk is not None:
                    yield blk
                level = _HTML_HEADING_TAGS[tag]
                heading_text = _html_collect_inline(el, state, style_blocks=style_blocks)
                if heading_text:
                    while headings and headings[-1][0] >= level:
                        headings.pop()
                    loc = _html_with_headings(headings, f"heading {level}")
                    headings.append((level, heading_text[:80]))
                    yield Block(heading_text, [(0, len(heading_text), loc, {})], None)
                continue

            if tag == "table":
                blk = flush_inline()
                if blk is not None:
                    yield blk
                yield from _html_extract_table(
                    el, headings, state, style_blocks, holds_real_table, has_text, iter_blocks_from
                )
                continue

            is_pure_kids = el in pure_inline_contents
            is_sb = el in style_blocks

            if tag in _HTML_BLOCK_LABELS and is_pure_kids:
                blk = flush_inline()
                if blk is not None:
                    yield blk
                key, label_name = _HTML_BLOCK_LABELS[tag]
                content = _html_collect_inline(el, state, style_blocks=style_blocks, preserve_ws=(tag == "pre"))
                if content:
                    state[key] += 1
                    loc = _html_with_headings(headings, f"{label_name} {state[key]}")
                    yield Block(content, [(0, len(content), loc, {})], None)
                continue

            # Only known phrasing elements without structural children or block/flex/float style stay inline.
            if tag in _HTML_INLINE_TAGS and not is_sb and is_pure_kids:
                inline_text = _html_collect_inline(el, state, style_blocks=style_blocks, strip=False)
                is_sup_el = _html_is_sup(el, tag)
                if is_sup_el and inline_text and not inline_text[0].isspace() and not inline_text.startswith("^"):
                    if last_buf_ch.isdigit() and prev_buf_inline != "sup":
                        append_inline("^", closed_tag=None)
                elif (
                    inline_text
                    and prev_buf_inline is not None
                    and (
                        (prev_buf_inline == "sup" and last_buf_ch.isdigit() and inline_text[0].isdigit())
                        or (prev_buf_inline == "input" and last_buf_ch.isalnum() and inline_text[0].isalnum())
                        or (
                            prev_buf_inline not in _HTML_OWN_RULE_INLINE
                            and tag not in _HTML_OWN_RULE_INLINE
                            and _needs_touch_space(last_buf_ch, inline_text[0])
                        )
                    )
                ):
                    append_inline(" ", closed_tag=None)
                if inline_text:
                    append_inline(inline_text, closed_tag="sup" if is_sup_el else tag)
                continue

            if el in has_text and _html_is_strike(el, tag):
                state["strikethrough"] += 1
            blk = flush_inline()
            if blk is not None:
                yield blk
            stack.append(("flush", None))
            children = list(el)
            for child in reversed(children):
                if child.tail:
                    stack.append(("tail", child.tail))
                stack.append(("enter", child))
            if el.text:
                stack.append(("tail", el.text))

        blk = flush_inline()
        if blk is not None:
            yield blk

    def label_html(_base: str | None, _split: int, _spans: list[SpanTuple], first: int, last: int) -> str:
        return f"block {first}" if first == last else f"blocks {first}-{last}"

    parts = _assemble_parts(iter_blocks_from(root), label_part=label_html, empty_label="html")
    if state["display_none"]:
        warnings.append(f"Skipped {state['display_none']} element(s) with inline display:none.")
    if state["images"]:
        warnings.append(f"Skipped {state['images']} image(s); images are not read (no OCR).")
    if state["huge_spans"]:
        warnings.append(f"Ignored {state['huge_spans']} table cell span attribute(s) exceeding {MAX_TABLE_COLSPAN:,}.")
    if state["strikethrough"]:
        warnings.append(
            f"Found {state['strikethrough']} struck-through text element(s) (<del>/<s>); their text was included."
        )
    return parts, warnings


_SAFE_XML_PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    load_dtd=False,
    dtd_validation=False,
    huge_tree=False,
)
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_A14_NS = "http://schemas.microsoft.com/office/drawing/2010/main"
_C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_CX_NS = "http://schemas.microsoft.com/office/drawing/2014/chartex"
_DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_O_NS = "urn:schemas-microsoft-com:office:office"
_V_NS = "urn:schemas-microsoft-com:vml"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_W_HEADING_RE = re.compile(r"^heading\s*([1-9])$", re.IGNORECASE)


def _wtag(local: str) -> str:
    return f"{{{_W_NS}}}{local}"


def _mtag(local: str) -> str:
    return f"{{{_M_NS}}}{local}"


def _docx_opt_bool_prop(rpr: etree._Element | None, tag: str) -> bool | None:
    """Return True/False if toggle property is explicitly set in rPr, else None."""
    if rpr is None:
        return None
    el = rpr.find(tag)
    if el is None:
        return None
    val = el.get(_wtag("val"))
    return val is None or val.lower() not in ("0", "false", "off")


def _docx_opt_vert_align(rpr: etree._Element | None) -> str | None:
    if rpr is None:
        return None
    va = rpr.find(_wtag("vertAlign"))
    if va is None:
        return None
    return (va.get(_wtag("val")) or "").lower()


def _docx_style_rpr_map(doc: object) -> dict[str, tuple[bool | None, bool | None, bool | None, str | None]]:
    """Resolve (vanish, strike, dstrike, vertAlign) for every DOCX style through w:basedOn."""
    raw: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] = {}
    based_on: dict[str, str] = {}
    rpr_tag = _wtag("rPr")
    based_tag = _wtag("basedOn")
    val_attr = _wtag("val")
    vanish_tag = _wtag("vanish")
    strike_tag = _wtag("strike")
    dstrike_tag = _wtag("dstrike")
    try:
        for st in doc.styles:
            sid = st.style_id
            if not sid:
                continue
            el = st._element
            b_el = el.find(based_tag)
            if b_el is not None and b_el.get(val_attr):
                based_on[sid] = b_el.get(val_attr)
            rpr = el.find(rpr_tag)
            if rpr is not None:
                raw[sid] = (
                    _docx_opt_bool_prop(rpr, vanish_tag),
                    _docx_opt_bool_prop(rpr, strike_tag),
                    _docx_opt_bool_prop(rpr, dstrike_tag),
                    _docx_opt_vert_align(rpr),
                )
    except Exception:
        return {}

    resolved: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] = {}
    for sid in set(raw) | set(based_on):
        vanish: bool | None = None
        strike: bool | None = None
        dstrike: bool | None = None
        valign: str | None = None
        cur: str | None = sid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            if cur in raw:
                rv, rs, rd, rva = raw[cur]
                if vanish is None:
                    vanish = rv
                if strike is None:
                    strike = rs
                if dstrike is None:
                    dstrike = rd
                if valign is None:
                    valign = rva
            cur = based_on.get(cur)
        if vanish is not None or strike is not None or dstrike is not None or valign is not None:
            resolved[sid] = (vanish, strike, dstrike, valign)
    return resolved


def _docx_scan_drawing(
    el: etree._Element,
    counters: dict[str, int],
    watermarks: list[str] | None = None,
) -> None:
    """Count skipped drawings/charts/SmartArt/OLE/textboxes and collect watermark text without double-counting."""
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    blip_tag = f"{{{_A_NS}}}blip"
    imgdata_tag = f"{{{_V_NS}}}imagedata"
    textpath_tag = f"{{{_V_NS}}}textpath"
    txbx_tag = _wtag("txbxContent")
    object_tag = _wtag("object")
    ole_tag = f"{{{_O_NS}}}OLEObject"
    chart_tags = (f"{{{_C_NS}}}chart", f"{{{_CX_NS}}}chart")
    dgm_tag = f"{{{_DGM_NS}}}relIds"

    stack: list[etree._Element] = [el]
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
            if chosen is not None:
                stack.append(chosen)
            continue
        if tag == object_tag:
            if node.find(f".//{ole_tag}") is not None:
                counters["ole_objects"] += 1
                continue
        if tag in chart_tags:
            counters["charts"] += 1
            continue
        if tag == dgm_tag:
            counters["smartart"] += 1
            continue
        if tag == textpath_tag:
            wm = (node.get("string") or "").strip()
            if wm and watermarks is not None and wm not in watermarks:
                watermarks.append(wm)
            continue
        if tag == txbx_tag:
            counters["textboxes"] += 1
            continue
        if tag in (blip_tag, imgdata_tag):
            counters["images"] += 1
            continue
        stack.extend(reversed(list(node)))


def _docx_legacy_form_field_text(fld_char: etree._Element) -> str:
    """Extract in-place text for legacy DOCX form fields (FORMCHECKBOX / FORMDROPDOWN)."""
    ffdata = fld_char.find(_wtag("ffData"))
    if ffdata is None:
        return ""
    val_attr = _wtag("val")
    cb = ffdata.find(_wtag("checkBox"))
    if cb is not None:
        state_el = cb.find(_wtag("checked"))
        if state_el is None:
            state_el = cb.find(_wtag("default"))
        if state_el is not None:
            raw = state_el.get(val_attr)
            checked = raw is None or raw.lower() not in ("0", "false", "off")
        else:
            checked = False
        return "\u2612" if checked else "\u2610"
    dd = ffdata.find(_wtag("ddList"))
    if dd is not None:
        entries = [e.get(val_attr, "") for e in dd.findall(_wtag("listEntry"))]
        if not entries:
            return ""
        idx = 0
        idx_el = dd.find(_wtag("result"))
        if idx_el is None:
            idx_el = dd.find(_wtag("default"))
        if idx_el is not None:
            try:
                idx = int(idx_el.get(val_attr, "0"))
            except ValueError:
                idx = 0
        return entries[idx] if 0 <= idx < len(entries) else entries[0]
    return ""


_SIMPLE_MATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9.,]+$")


def _math_group(text: str) -> str:
    """Wrap compound math numerator/denominator/base/exponent in parentheses unless already grouped."""
    if not text or _SIMPLE_MATH_TOKEN_RE.fullmatch(text):
        return text
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        balanced = True
        for i, ch in enumerate(text):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(text) - 1:
                    balanced = False
                    break
        if balanced and depth == 0:
            return text
    return f"({text})"


def _docx_extract_math_text(math_el: etree._Element, depth: int = 0) -> str:
    """Format an OMML equation element without gluing separate numbers/arguments."""
    if depth > 64:
        return ""
    local = math_el.tag.rsplit("}", 1)[-1] if isinstance(math_el.tag, str) else ""
    if local.endswith("Pr"):
        return ""
    if local == "t":
        return math_el.text or ""
    if local == "r":
        return "".join(
            child.text or "" for child in math_el if isinstance(child.tag, str) and child.tag.rsplit("}", 1)[-1] == "t"
        )
    if local == "f":
        num_el = math_el.find(_mtag("num"))
        den_el = math_el.find(_mtag("den"))
        num = _docx_extract_math_text(num_el, depth + 1).strip() if num_el is not None else ""
        den = _docx_extract_math_text(den_el, depth + 1).strip() if den_el is not None else ""
        if num and den:
            return f"{_math_group(num)}/{_math_group(den)}"
        return num or den
    if local == "sSup":
        e_el = math_el.find(_mtag("e"))
        s_el = math_el.find(_mtag("sup"))
        base = _docx_extract_math_text(e_el, depth + 1).strip() if e_el is not None else ""
        sup = _docx_extract_math_text(s_el, depth + 1).strip() if s_el is not None else ""
        return f"{_math_group(base)}^{_math_group(sup)}" if base and sup else (base or sup)
    if local == "sSub":
        e_el = math_el.find(_mtag("e"))
        s_el = math_el.find(_mtag("sub"))
        base = _docx_extract_math_text(e_el, depth + 1).strip() if e_el is not None else ""
        sub = _docx_extract_math_text(s_el, depth + 1).strip() if s_el is not None else ""
        return f"{_math_group(base)}_{_math_group(sub)}" if base and sub else (base or sub)
    if local == "sSubSup":
        e_el = math_el.find(_mtag("e"))
        sub_el = math_el.find(_mtag("sub"))
        sup_el = math_el.find(_mtag("sup"))
        base = _docx_extract_math_text(e_el, depth + 1).strip() if e_el is not None else ""
        sub = _docx_extract_math_text(sub_el, depth + 1).strip() if sub_el is not None else ""
        sup = _docx_extract_math_text(sup_el, depth + 1).strip() if sup_el is not None else ""
        out = _math_group(base) if base and (sub or sup) else base
        if sub:
            out = f"{out}_{_math_group(sub)}" if out else sub
        if sup:
            out = f"{out}^{_math_group(sup)}" if out else sup
        return out

    # For containers (oMath, e, num, den, d, nary, m, mr, etc.), separate distinct non-run children with spaces.
    parts: list[str] = []
    prev_was_run = False
    for child in math_el:
        c_local = child.tag.rsplit("}", 1)[-1] if isinstance(child.tag, str) else ""
        if c_local.endswith("Pr"):
            continue
        piece = _docx_extract_math_text(child, depth + 1)
        if not piece:
            continue
        is_run = c_local == "r"
        if parts and not (is_run and prev_was_run):
            if not parts[-1][-1].isspace() and not piece[0].isspace():
                parts.append(" ")
        parts.append(piece)
        prev_was_run = is_run
    return "".join(parts)


def _docx_extract_run(
    r_el: etree._Element,
    counters: dict[str, int],
    *,
    inline_breaks: bool,
    style_rpr: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] | None = None,
    para_rpr: tuple[bool | None, bool | None, bool | None, str | None] = (None, None, None, None),
    watermarks: list[str] | None = None,
) -> tuple[str, bool, bool]:
    """Extract text from one w:r element; returns (text, is_superscript, is_strikethrough)."""
    rpr = r_el.find(_wtag("rPr"))
    r_vanish = _docx_opt_bool_prop(rpr, _wtag("vanish"))
    r_strike = _docx_opt_bool_prop(rpr, _wtag("strike"))
    r_dstrike = _docx_opt_bool_prop(rpr, _wtag("dstrike"))
    r_valign = _docx_opt_vert_align(rpr)
    c_vanish = c_strike = c_dstrike = None
    c_valign = None
    if rpr is not None and style_rpr:
        rstyle_el = rpr.find(_wtag("rStyle"))
        if rstyle_el is not None:
            rstyle_id = rstyle_el.get(_wtag("val"), "")
            if rstyle_id in style_rpr:
                c_vanish, c_strike, c_dstrike, c_valign = style_rpr[rstyle_id]
    p_vanish, p_strike, p_dstrike, p_valign = para_rpr

    def first_val(a: object, b: object, c: object, default: object) -> object:
        if a is not None:
            return a
        if b is not None:
            return b
        if c is not None:
            return c
        return default

    is_hidden = bool(first_val(r_vanish, c_vanish, p_vanish, False))
    is_strike = bool(first_val(r_strike, c_strike, p_strike, False)) or bool(
        first_val(r_dstrike, c_dstrike, p_dstrike, False)
    )
    is_sup = str(first_val(r_valign, c_valign, p_valign, "")).lower() == "superscript"

    t_tag = _wtag("t")
    tab_tag = _wtag("tab")
    ptab_tag = _wtag("ptab")
    br_tag = _wtag("br")
    cr_tag = _wtag("cr")
    nbh_tag = _wtag("noBreakHyphen")
    sym_tag = _wtag("sym")
    ruby_tag = _wtag("ruby")
    fn_ref_tag = _wtag("footnoteReference")
    en_ref_tag = _wtag("endnoteReference")
    fld_char_tag = _wtag("fldChar")
    drawing_tag = _wtag("drawing")
    pict_tag = _wtag("pict")
    object_tag = _wtag("object")
    comment_ref_tag = _wtag("commentReference")
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"

    pieces: list[str] = []
    has_sym = False
    stack: list[etree._Element] = list(reversed(list(r_el)))
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == t_tag:
            if node.text:
                pieces.append(node.text)
        elif tag in (tab_tag, ptab_tag):
            pieces.append("\t")
        elif tag in (br_tag, cr_tag):
            pieces.append(" " if inline_breaks else "\n")
        elif tag == nbh_tag:
            pieces.append("-")
        elif tag == sym_tag:
            has_sym = True
            counters["symbols"] += 1
            pieces.append(" ")
        elif tag in (fn_ref_tag, en_ref_tag):
            pieces.append(" ")
        elif tag == fld_char_tag:
            ff_txt = _docx_legacy_form_field_text(node)
            if ff_txt:
                pieces.append(ff_txt)
        elif tag == ruby_tag:
            base_el = node.find(_wtag("rubyBase"))
            rt_el = node.find(_wtag("rt"))
            base_txt = (
                _docx_paragraph_text(
                    base_el, counters, inline_breaks=inline_breaks, style_rpr=style_rpr, watermarks=watermarks
                )
                if base_el is not None
                else ""
            )
            rt_txt = (
                _docx_paragraph_text(
                    rt_el, counters, inline_breaks=inline_breaks, style_rpr=style_rpr, watermarks=watermarks
                ).strip()
                if rt_el is not None
                else ""
            )
            if base_txt:
                pieces.append(base_txt)
            if rt_txt:
                pieces.append(f" ({rt_txt})" if base_txt else rt_txt)
        elif tag in (drawing_tag, pict_tag, object_tag):
            _docx_scan_drawing(node, counters, watermarks)
        elif tag == comment_ref_tag:
            counters["comments"] += 1
        elif tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
            if chosen is not None:
                stack.extend(reversed(list(chosen)))

    run_text = "".join(pieces)
    if is_hidden:
        if run_text.strip() or has_sym:
            counters["hidden_text"] += 1
        return "", False, False
    if is_strike and run_text.strip():
        counters["strikethrough"] += 1
    return run_text, is_sup, is_strike


def _docx_paragraph_text(
    p_el: etree._Element,
    counters: dict[str, int],
    *,
    inline_breaks: bool = False,
    style_rpr: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] | None = None,
    watermarks: list[str] | None = None,
) -> str:
    """Extract paragraph text including w:ins, w:bdo/w:dir, w:customXml, and m:oMath; skip w:del and w:vanish."""
    para_rpr: tuple[bool | None, bool | None, bool | None, str | None] = (None, None, None, None)
    if style_rpr:
        ppr = p_el.find(_wtag("pPr"))
        if ppr is not None:
            pstyle_el = ppr.find(_wtag("pStyle"))
            if pstyle_el is not None:
                pstyle_id = pstyle_el.get(_wtag("val"), "")
                para_rpr = style_rpr.get(pstyle_id, para_rpr)

    pieces: list[str] = []
    last_ch = ""
    prev_sup = False
    prev_math = False
    r_tag = _wtag("r")
    omath_tags = {_mtag("oMath"), _mtag("oMathPara")}
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    descend_tags = {
        _wtag("ins"),
        _wtag("moveTo"),
        _wtag("hyperlink"),
        _wtag("smartTag"),
        _wtag("fldSimple"),
        _wtag("sdt"),
        _wtag("sdtContent"),
        _wtag("customXml"),
        _wtag("bdo"),
        _wtag("dir"),
    }

    stack: list[etree._Element] = list(reversed(list(p_el)))
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == r_tag:
            run_text, is_sup, _ = _docx_extract_run(
                node,
                counters,
                inline_breaks=inline_breaks,
                style_rpr=style_rpr,
                para_rpr=para_rpr,
                watermarks=watermarks,
            )
            if run_text:
                if is_sup and not prev_sup and not run_text[0].isspace() and not run_text.startswith("^"):
                    if last_ch.isdigit():
                        pieces.append("^")
                elif not is_sup and (prev_sup or prev_math) and last_ch.isdigit() and run_text[0].isdigit():
                    pieces.append(" ")
                pieces.append(run_text)
                last_ch = run_text[-1]
                prev_sup = is_sup
                prev_math = False
        elif tag in omath_tags:
            eq_txt = _docx_extract_math_text(node)
            if eq_txt:
                if last_ch.isdigit() and eq_txt[0].isdigit():
                    pieces.append(" ")
                pieces.append(eq_txt)
                last_ch = eq_txt[-1]
                prev_sup = False
                prev_math = True
        elif tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
            if chosen is not None:
                stack.extend(reversed(list(chosen)))
        elif tag in descend_tags:
            stack.extend(reversed(list(node)))

    return "".join(pieces)


def _docx_numbered_styles(doc: object) -> set[str]:
    """Return styleIds whose style (or ancestor via w:basedOn) attaches automatic w:numPr numbering."""
    direct_num: dict[str, bool] = {}
    based_on: dict[str, str] = {}
    ppr_tag = _wtag("pPr")
    numpr_tag = _wtag("numPr")
    numid_tag = _wtag("numId")
    based_tag = _wtag("basedOn")
    val_attr = _wtag("val")
    try:
        for st in doc.styles:
            sid = st.style_id
            if not sid:
                continue
            el = st._element
            b_el = el.find(based_tag)
            if b_el is not None and b_el.get(val_attr):
                based_on[sid] = b_el.get(val_attr)
            ppr = el.find(ppr_tag)
            if ppr is not None:
                numpr = ppr.find(numpr_tag)
                if numpr is not None:
                    nid = numpr.find(numid_tag)
                    direct_num[sid] = nid is None or nid.get(val_attr, "") != "0"
    except Exception:
        return set()

    numbered: set[str] = set()
    for sid in set(direct_num) | set(based_on):
        cur: str | None = sid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            if cur in direct_num:
                if direct_num[cur]:
                    numbered.add(sid)
                break
            cur = based_on.get(cur)
    return numbered


def _docx_is_numbered(p_el: etree._Element, numbered_styles: set[str]) -> bool:
    """Return True if a paragraph carries automatic numbering directly or via its style."""
    ppr = p_el.find(_wtag("pPr"))
    if ppr is None:
        return False
    numpr = ppr.find(_wtag("numPr"))
    if numpr is not None:
        nid = numpr.find(_wtag("numId"))
        return nid is None or nid.get(_wtag("val"), "") != "0"
    pstyle = ppr.find(_wtag("pStyle"))
    if pstyle is not None:
        return pstyle.get(_wtag("val"), "") in numbered_styles
    return False


def _docx_heading_level(p_el: etree._Element, style_names: dict[str, str]) -> int | None:
    """Return 1-based heading level if paragraph uses a heading/title style or outlineLvl."""
    ppr = p_el.find(_wtag("pPr"))
    if ppr is None:
        return None
    pstyle = ppr.find(_wtag("pStyle"))
    if pstyle is not None:
        val = pstyle.get(_wtag("val"), "")
        for candidate in (val, style_names.get(val, "")):
            m = _W_HEADING_RE.match(candidate.strip())
            if m:
                return int(m.group(1))
            if candidate.strip().lower() == "title":
                return 1
    outline = ppr.find(_wtag("outlineLvl"))
    if outline is not None:
        raw_lvl = outline.get(_wtag("val"))
        if raw_lvl is not None and raw_lvl.isdigit():
            lvl = int(raw_lvl)
            if 0 <= lvl <= 8:
                return lvl + 1
    return None


def _docx_iter_unwrapped(parent: etree._Element) -> Iterable[etree._Element]:
    """Yield logical children transparently unwrapping w:sdt, w:customXml, w:ins, w:moveTo, and AlternateContent."""
    sdt_tag = _wtag("sdt")
    sdt_content_tag = _wtag("sdtContent")
    unwrap_tags = {_wtag("customXml"), _wtag("ins"), _wtag("moveTo")}
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"

    stack: list[etree._Element] = list(reversed(list(parent)))
    while stack:
        child = stack.pop()
        tag = child.tag
        if tag == sdt_tag:
            content = child.find(sdt_content_tag)
            if content is not None:
                stack.extend(reversed(list(content)))
        elif tag in unwrap_tags:
            stack.extend(reversed(list(child)))
        elif tag == mc_alt:
            choice = child.find(mc_choice)
            chosen = choice if choice is not None else child.find(mc_fallback)
            if chosen is not None:
                stack.extend(reversed(list(chosen)))
        else:
            yield child


def _docx_row_grid_before(tr_el: etree._Element) -> int:
    trpr = tr_el.find(_wtag("trPr"))
    if trpr is None:
        return 0
    gb = trpr.find(_wtag("gridBefore"))
    if gb is None:
        return 0
    raw = gb.get(_wtag("val"), "")
    try:
        val = int(raw)
        return val if val >= 0 else 0
    except ValueError:
        return 0


def _docx_cell_grid_span(tc_el: etree._Element) -> int:
    tcpr = tc_el.find(_wtag("tcPr"))
    if tcpr is None:
        return 1
    gs = tcpr.find(_wtag("gridSpan"))
    if gs is None:
        return 1
    raw = gs.get(_wtag("val"), "")
    try:
        val = int(raw)
        return val if val >= 1 else 1
    except ValueError:
        return 1


def _docx_extract_cell_text(
    tc_el: etree._Element,
    counters: dict[str, int],
    numbered_styles: set[str],
    *,
    style_rpr: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] | None = None,
    watermarks: list[str] | None = None,
) -> str:
    """Extract all paragraph text (and nested table text) from one w:tc element."""
    parts: list[str] = []
    p_tag = _wtag("p")
    tbl_tag = _wtag("tbl")
    tr_tag = _wtag("tr")
    tc_tag = _wtag("tc")
    alt_tag = _wtag("altChunk")

    stack: list[etree._Element] = list(reversed(list(_docx_iter_unwrapped(tc_el))))
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == p_tag:
            txt = _docx_paragraph_text(
                node, counters, inline_breaks=True, style_rpr=style_rpr, watermarks=watermarks
            ).strip()
            if txt:
                if _docx_is_numbered(node, numbered_styles):
                    counters["numbered"] += 1
                parts.append(txt)
        elif tag == alt_tag:
            counters["alt_chunks"] += 1
        elif tag in (tbl_tag, tr_tag, tc_tag):
            stack.extend(reversed(list(_docx_iter_unwrapped(node))))
    return " ".join(parts)


def _docx_cell_has_visible_text(tc_el: etree._Element) -> bool:
    """Return True if a DOCX table cell contains visible text outside deletions and text boxes."""
    t_tag = _wtag("t")
    mt_tag = f"{{{_M_NS}}}t"
    skip_tags = {_wtag("del"), _wtag("moveFrom"), _wtag("txbxContent")}
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    stack: list[etree._Element] = list(reversed(list(tc_el)))
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag in skip_tags:
            continue
        if tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
            if chosen is not None:
                stack.extend(reversed(list(chosen)))
            continue
        if tag in (t_tag, mt_tag) and node.text and any(not c.isspace() for c in node.text):
            return True
        for ch in reversed(list(node)):
            stack.append(ch)
    return False


def _docx_table_is_real(tbl_el: etree._Element) -> bool:
    """Return True if a DOCX table has at least one row with two or more cells holding visible text."""
    tr_tag = _wtag("tr")
    tc_tag = _wtag("tc")
    for tr in _docx_iter_unwrapped(tbl_el):
        if tr.tag != tr_tag:
            continue
        text_cells = 0
        for tc in _docx_iter_unwrapped(tr):
            if tc.tag == tc_tag and _docx_cell_has_visible_text(tc):
                text_cells += 1
                if text_cells >= 2:
                    return True
    return False


def _docx_compute_real_table_holders(root: etree._Element) -> set[etree._Element]:
    """Return DOCX <w:tc> elements holding a real nested table; work scales with nested tables only."""
    tbl_tag = _wtag("tbl")
    tc_tag = _wtag("tc")
    skip_tags = {_wtag("del"), _wtag("moveFrom"), _wtag("txbxContent")}
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    mc_choice = f"{{{_MC_NS}}}Choice"

    holders: set[etree._Element] = set()
    for tbl in root.iter(tbl_tag):
        anc_tcs: list[etree._Element] = []
        skipped = False
        for anc in tbl.iterancestors():
            if anc is root:
                break
            atag = anc.tag
            if atag in skip_tags:
                skipped = True
                break
            if atag == mc_fallback:
                parent = anc.getparent()
                choice = parent.find(mc_choice) if parent is not None else None
                if choice is not None and len(choice):
                    skipped = True
                    break
            if atag == tc_tag:
                anc_tcs.append(anc)
        if skipped or not anc_tcs or all(tc in holders for tc in anc_tcs):
            continue
        if _docx_table_is_real(tbl):
            holders.update(anc_tcs)
    return holders


def _docx_iter_container(
    container: etree._Element,
    style_names: dict[str, str],
    numbered_styles: set[str],
    counters: dict[str, int],
    *,
    prefix: str = "",
    single_label: str | None = None,
    real_table_holders: set[etree._Element] | None = None,
    style_rpr: dict[str, tuple[bool | None, bool | None, bool | None, str | None]] | None = None,
    watermarks: list[str] | None = None,
) -> Iterable[Block]:
    """Yield paragraphs, headings, and table rows from a DOCX XML container in exact document order."""
    p_tag = _wtag("p")
    tbl_tag = _wtag("tbl")
    tr_tag = _wtag("tr")
    tc_tag = _wtag("tc")
    alt_tag = _wtag("altChunk")

    if real_table_holders is None:
        real_table_holders = _docx_compute_real_table_holders(container)

    para_num = 0
    table_num = 0

    for child in _docx_iter_unwrapped(container):
        if child.tag == p_tag:
            txt = _docx_paragraph_text(child, counters, style_rpr=style_rpr, watermarks=watermarks).strip()
            if not txt:
                continue
            if _docx_is_numbered(child, numbered_styles):
                counters["numbered"] += 1
            para_num += 1
            heading = _docx_heading_level(child, style_names)
            if single_label is not None and para_num == 1 and heading is None:
                loc = single_label
            elif heading is not None:
                loc = f"{prefix}heading {heading}, paragraph {para_num}"
            else:
                loc = f"{prefix}paragraph {para_num}"
            yield Block(txt, [(0, len(txt), loc, {})], None)
        elif child.tag == alt_tag:
            counters["alt_chunks"] += 1
        elif child.tag == tbl_tag:
            table_num += 1
            row_num = 0
            for tr in _docx_iter_unwrapped(child):
                if tr.tag != tr_tag:
                    continue
                row_num += 1
                tcs = [tc for tc in _docx_iter_unwrapped(tr) if tc.tag == tc_tag]
                if any(tc in real_table_holders for tc in tcs):
                    for cell_num, tc in enumerate(tcs, start=1):
                        yield from _docx_iter_container(
                            tc,
                            style_names,
                            numbered_styles,
                            counters,
                            prefix=f"{prefix}table {table_num}, row {row_num}, cell {cell_num}, ",
                            real_table_holders=real_table_holders,
                            style_rpr=style_rpr,
                            watermarks=watermarks,
                        )
                    continue
                items: list[tuple[str, str, dict[str, str]]] = []
                gbefore = _docx_row_grid_before(tr)
                if gbefore > MAX_TABLE_COLSPAN:
                    counters["huge_spans"] += 1
                elif 1 <= gbefore <= _MAX_COLSPAN_PAD:
                    for _ in range(gbefore):
                        items.append(("", "", {}))
                for cell_num, tc in enumerate(tcs, start=1):
                    gspan = _docx_cell_grid_span(tc)
                    if gspan > MAX_TABLE_COLSPAN:
                        counters["huge_spans"] += 1
                        gspan = 1
                    cell_txt = _docx_extract_cell_text(
                        tc, counters, numbered_styles, style_rpr=style_rpr, watermarks=watermarks
                    )
                    loc = f"{prefix}table {table_num}, row {row_num}, cell {cell_num}"
                    items.append((cell_txt, loc, {}))
                    if 2 <= gspan <= _MAX_COLSPAN_PAD:
                        for _ in range(gspan - 1):
                            items.append(("", "", {}))
                block = _join_cells(items)
                if block.text:
                    yield block


def _parse_docx(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse a DOCX file in document order, including headers, footers, footnotes, endnotes, and tracked changes."""
    import docx

    _validate_ooxml_zip(path, "docx")
    warnings: list[str] = []
    try:
        doc = docx.Document(str(path))
    except Exception:
        raise DocumentError("The docx file is corrupt or could not be opened.") from None

    style_names: dict[str, str] = {}
    try:
        for st in doc.styles:
            if st.style_id and st.name:
                style_names[st.style_id] = st.name
    except Exception:
        pass
    numbered_styles = _docx_numbered_styles(doc)
    style_rpr = _docx_style_rpr_map(doc)
    watermarks: list[str] = []

    counters = {
        "images": 0,
        "textboxes": 0,
        "charts": 0,
        "smartart": 0,
        "ole_objects": 0,
        "comments": 0,
        "numbered": 0,
        "symbols": 0,
        "alt_chunks": 0,
        "hidden_text": 0,
        "strikethrough": 0,
        "huge_spans": 0,
    }

    def iter_blocks() -> Iterable[Block]:
        seen_parts: set[str] = set()
        header_blocks: list[Block] = []
        footer_blocks: list[Block] = []
        for sec_idx, section in enumerate(doc.sections, start=1):
            for kind, hf, target in (
                ("header", section.header, header_blocks),
                ("first-page header", section.first_page_header, header_blocks),
                ("even-page header", section.even_page_header, header_blocks),
                ("footer", section.footer, footer_blocks),
                ("first-page footer", section.first_page_footer, footer_blocks),
                ("even-page footer", section.even_page_footer, footer_blocks),
            ):
                if sec_idx > 1 and hf.is_linked_to_previous:
                    continue
                part_key = str(getattr(hf.part, "partname", ""))
                if not part_key or part_key in seen_parts:
                    continue
                seen_parts.add(part_key)
                target.extend(
                    _docx_iter_container(
                        hf._element,
                        style_names,
                        numbered_styles,
                        counters,
                        prefix=f"{kind} (section {sec_idx}), ",
                        style_rpr=style_rpr,
                        watermarks=watermarks,
                    )
                )

        yield from header_blocks
        yield from _docx_iter_container(
            doc.element.body, style_names, numbered_styles, counters, style_rpr=style_rpr, watermarks=watermarks
        )
        yield from footer_blocks

        # Reachable footnotes, endnotes, and comments
        def note_order_map(ref_local: str) -> dict[str, int]:
            ref_tag = _wtag(ref_local)
            id_attr = _wtag("id")
            custom_attr = _wtag("customMarkFollows")
            skip_tags = (_wtag("del"), _wtag("moveFrom"))
            order: dict[str, int] = {}
            num = 0
            for el in doc.element.body.iter(ref_tag):
                if any(parent.tag in skip_tags for parent in el.iterancestors()):
                    continue
                if (el.get(custom_attr) or "").lower() in ("1", "true", "on"):
                    continue
                ref_id = el.get(id_attr, "")
                if ref_id and ref_id not in order:
                    num += 1
                    order[ref_id] = num
            return order

        fn_numbers = note_order_map("footnoteReference")
        en_numbers = note_order_map("endnoteReference")

        for rel in doc.part.rels.values():
            if rel.is_external:
                continue
            reltype = rel.reltype
            if reltype.endswith("/footnotes") or reltype.endswith("/endnotes"):
                note_kind = "footnote" if reltype.endswith("/footnotes") else "endnote"
                note_numbers = fn_numbers if note_kind == "footnote" else en_numbers
                try:
                    note_root = etree.fromstring(rel.target_part.blob, parser=_SAFE_XML_PARSER)
                except Exception:
                    continue
                for note in note_root.findall(_wtag(note_kind)):
                    note_type = note.get(_wtag("type"), "")
                    if note_type in ("separator", "continuationSeparator", "continuationNotice"):
                        continue
                    note_id = note.get(_wtag("id"), "")
                    display_num = note_numbers.get(note_id)
                    note_label = (
                        f"{note_kind} {display_num}" if display_num is not None else f"{note_kind} without number"
                    )
                    yield from _docx_iter_container(
                        note,
                        style_names,
                        numbered_styles,
                        counters,
                        prefix=f"{note_label}, ",
                        single_label=note_label,
                        style_rpr=style_rpr,
                        watermarks=watermarks,
                    )
            elif reltype.endswith("/comments"):
                try:
                    cm_root = etree.fromstring(rel.target_part.blob, parser=_SAFE_XML_PARSER)
                    xml_comments = len(cm_root.findall(_wtag("comment")))
                    counters["comments"] = max(counters["comments"], xml_comments)
                except Exception:
                    pass

    def label_docx(_base: str | None, _split: int, _spans: list[SpanTuple], first: int, last: int) -> str:
        return f"block {first}" if first == last else f"blocks {first}-{last}"

    parts = _assemble_parts(iter_blocks(), label_part=label_docx, empty_label="document")
    if counters["images"]:
        warnings.append(f"Skipped {counters['images']} image(s); images are not read (no OCR).")
    if counters["textboxes"]:
        warnings.append(f"Skipped {counters['textboxes']} text box(es) in DOCX.")
    if counters["charts"]:
        warnings.append(f"Skipped {counters['charts']} chart(s) in DOCX.")
    if counters["smartart"]:
        warnings.append(f"Skipped {counters['smartart']} SmartArt diagram(s) in DOCX.")
    if counters["ole_objects"]:
        warnings.append(f"Skipped {counters['ole_objects']} embedded object(s) in DOCX.")
    for wm in watermarks:
        warnings.append(f'Watermark or WordArt, not in the text: "{wm}".')
    if counters["comments"]:
        warnings.append(f"Skipped {counters['comments']} comment(s) in DOCX.")
    if counters["numbered"]:
        warnings.append(
            f"Document has {counters['numbered']} automatically numbered/list paragraph(s); "
            "automatic list/clause numbers are not shown in the text."
        )
    if counters["symbols"]:
        warnings.append(
            f"Skipped {counters['symbols']} symbol character(s) (w:sym) "
            "whose font glyph cannot be mapped to plain text."
        )
    if counters["alt_chunks"]:
        warnings.append(f"Skipped {counters['alt_chunks']} embedded altChunk element(s) in DOCX.")
    if counters["hidden_text"]:
        warnings.append(f"Skipped {counters['hidden_text']} hidden text run(s) (w:vanish) in DOCX.")
    if counters["strikethrough"]:
        warnings.append(
            f"Found {counters['strikethrough']} struck-through text run(s) (w:strike) in DOCX; their text was included."
        )
    if counters["huge_spans"]:
        warnings.append(
            f"Ignored {counters['huge_spans']} table cell span attribute(s) exceeding {MAX_TABLE_COLSPAN:,}."
        )
    return parts, warnings


_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"


def _compress_int_ranges(nums: list[int]) -> str:
    """Format sorted integers compactly, e.g. [2, 3, 4, 7] -> '2-4, 7'."""
    if not nums:
        return ""
    ranges: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = n
    ranges.append(str(start) if start == prev else f"{start}-{prev}")
    return ", ".join(ranges)


def _format_xlsx_timedelta(value: dt.timedelta) -> str:
    """Format an Excel duration as total hours:minutes[:seconds] (e.g. '36:00')."""
    total_us = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total_us < 0 else ""
    total_us = abs(total_us)
    total_secs, micros = divmod(total_us, 1_000_000)
    hours, rem = divmod(total_secs, 3600)
    minutes, seconds = divmod(rem, 60)
    if micros:
        frac = f"{micros:06d}".rstrip("0")
        return f"{sign}{hours}:{minutes:02d}:{seconds:02d}.{frac}"
    if seconds:
        return f"{sign}{hours}:{minutes:02d}:{seconds:02d}"
    return f"{sign}{hours}:{minutes:02d}"


_XLSX_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clean_xlsx_text(text: str) -> str:
    """Decode Excel _xHHHH_ escapes in text values, normalize CR/CRLF to LF, and drop other control chars."""
    from openpyxl.utils.escape import unescape as xlsx_unescape

    cleaned = xlsx_unescape(text).replace("\r\n", "\n").replace("\r", "\n")
    return _XLSX_CONTROL_RE.sub("", cleaned)


def _format_xlsx_value(value: object, raw_value: str | None = None) -> str:
    """Format a raw XLSX cell value cleanly without float noise, preserving stored large numbers and ISO dates."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return str(value)
        if math.isinf(value):
            return raw_value.strip() if raw_value else str(value)
        if value == 0.0:
            return "0"
        if abs(value) >= 1e15 and raw_value:
            raw_clean = raw_value.strip()
            try:
                dec = Decimal(raw_clean)
                if -20 <= dec.adjusted() <= 25:
                    return format(dec.normalize(), "f")
            except Exception:
                pass
            return raw_clean
        sig = f"{value:.15g}"
        if 1e-6 <= abs(value) < 1e15:
            dec = Decimal(sig).normalize()
            rendered = format(dec, "f")
            return "0" if rendered == "-0" else rendered
        return sig
    if isinstance(value, dt.datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return _format_xlsx_timedelta(value)
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _xlsx_rich_element_info(container: etree._Element) -> tuple[str | None, bool]:
    """Return (formatted_text_or_None, has_struck_run) for a SpreadsheetML <si> or <is> with <r> runs."""
    runs = [ch for ch in container if isinstance(ch.tag, str) and ch.tag.rsplit("}", 1)[-1] == "r"]
    if not runs:
        return None, False
    pieces: list[str] = []
    last_ch = ""
    prev_kind: str | None = None
    has_strike = False
    for run in runs:
        kind: str | None = None
        run_strike = False
        run_txt = ""
        for ch in run:
            local = ch.tag.rsplit("}", 1)[-1] if isinstance(ch.tag, str) else ""
            if local == "rPr":
                for prop in ch:
                    plocal = prop.tag.rsplit("}", 1)[-1] if isinstance(prop.tag, str) else ""
                    if plocal == "vertAlign":
                        val = (prop.get("val") or "").lower()
                        if val == "superscript":
                            kind = "sup"
                        elif val == "subscript":
                            kind = "sub"
                    elif plocal == "strike":
                        sval = prop.get("val")
                        if sval is None or sval.lower() not in ("0", "false"):
                            run_strike = True
            elif local == "t" and ch.text:
                run_txt += ch.text
        if not run_txt:
            continue
        if run_strike and run_txt.strip():
            has_strike = True
        if (
            kind == "sup"
            and prev_kind != "sup"
            and last_ch.isdigit()
            and not run_txt[0].isspace()
            and not run_txt.startswith("^")
        ):
            pieces.append("^")
        elif (
            kind == "sub"
            and prev_kind != "sub"
            and last_ch.isdigit()
            and not run_txt[0].isspace()
            and not run_txt.startswith("_")
        ):
            pieces.append("_")
        elif kind is None and prev_kind in ("sup", "sub") and last_ch.isdigit() and run_txt[0].isdigit():
            pieces.append(" ")
        pieces.append(run_txt)
        last_ch = run_txt[-1]
        prev_kind = kind
    return "".join(pieces), has_strike


def _xlsx_patch_rich_shared_strings(path: Path, shared_strings: list[str]) -> tuple[list[str], set[int]]:
    """Update shared_strings for rich-text sup/sub runs and return indices containing struck runs."""
    struck_indices: set[int] = set()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            ss_name = next((n for n in zf.namelist() if n.lower() == "xl/sharedstrings.xml"), None)
            if ss_name is None:
                return shared_strings, struck_indices
            raw = zf.read(ss_name)
            if b"vertAlign" not in raw and b"strike" not in raw and b"x005F_" not in raw:
                return shared_strings, struck_indices
            root = etree.fromstring(raw, parser=_SAFE_XML_PARSER)
            updated = list(shared_strings)
            idx = 0
            for ch in root:
                if isinstance(ch.tag, str) and ch.tag.rsplit("}", 1)[-1] == "si":
                    if idx < len(updated):
                        rich, has_strike = _xlsx_rich_element_info(ch)
                        if rich is None:  # openpyxl already stripped x005F_ from plain shared strings
                            rich = next((t.text or "" for t in ch if _xml_local(t) == "t"), None)
                        if rich is not None:
                            updated[idx] = rich
                        if has_strike:
                            struck_indices.add(idx)
                    idx += 1
            return updated, struck_indices
    except Exception:
        return shared_strings, struck_indices


def _xlsx_scan_skipped_objects(path: Path) -> dict[str, int]:
    """Count skipped embedded pictures, drawing text boxes, charts, SmartArt, and cell comments safely."""
    pic_tag = f"{{{_XDR_NS}}}pic"
    sp_tag = f"{{{_XDR_NS}}}sp"
    txbody_tag = f"{{{_XDR_NS}}}txBody"
    dgm_tag = f"{{{_DGM_NS}}}relIds"
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    counts = {"images": 0, "textboxes": 0, "charts": 0, "smartart": 0, "comments": 0}
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for name in zf.namelist():
                low = name.lower()
                if low.startswith("xl/drawings/") and low.endswith(".xml"):
                    try:
                        root = etree.fromstring(zf.read(name), parser=_SAFE_XML_PARSER)
                    except Exception:
                        continue
                    stack: list[etree._Element] = [root]
                    while stack:
                        node = stack.pop()
                        tag = node.tag
                        if tag == mc_alt:
                            choice = node.find(mc_choice)
                            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
                            if chosen is not None:
                                stack.append(chosen)
                            continue
                        if tag == pic_tag:
                            counts["images"] += 1
                            continue
                        if tag == dgm_tag:
                            counts["smartart"] += 1
                            continue
                        if tag == sp_tag and node.find(txbody_tag) is not None:
                            counts["textboxes"] += 1
                        stack.extend(reversed(list(node)))
                elif low.startswith("xl/charts/chart") and low.endswith(".xml"):
                    counts["charts"] += 1
                elif (low.startswith("xl/comments") or low.startswith("xl/threadedcomments/")) and low.endswith(".xml"):
                    try:
                        root = etree.fromstring(zf.read(name), parser=_SAFE_XML_PARSER)
                    except Exception:
                        continue
                    for el in root.iter():
                        if isinstance(el.tag, str) and el.tag.rsplit("}", 1)[-1] in ("comment", "threadedComment"):
                            counts["comments"] += 1
    except Exception:
        pass
    return counts


def _xlsx_number_format(wb: object, style_id: int) -> str:
    """Resolve an openpyxl style index to its number format string."""
    from openpyxl.styles.numbers import BUILTIN_FORMATS, BUILTIN_FORMATS_MAX_SIZE

    cell_styles = getattr(wb, "_cell_styles", ())
    if not (0 <= style_id < len(cell_styles)):
        return "General"
    nfid = cell_styles[style_id].numFmtId
    if nfid < BUILTIN_FORMATS_MAX_SIZE:
        return BUILTIN_FORMATS.get(nfid, "General")
    custom = getattr(wb, "_number_formats", ())
    idx = nfid - BUILTIN_FORMATS_MAX_SIZE
    return custom[idx] if 0 <= idx < len(custom) else "General"


def _parse_xlsx(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse an XLSX workbook sheet-by-sheet in streaming read-only mode."""
    import openpyxl
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet._reader import FORMULA_TAG, INLINE_STRING, VALUE_TAG, WorkSheetParser
    from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

    _validate_ooxml_zip(path, "xlsx")
    warnings: list[str] = []
    skipped = _xlsx_scan_skipped_objects(path)

    class _DualSheetParser(WorkSheetParser):
        """Read cached values AND formulas in a single streaming pass without padding empty rows."""

        def parse_cell(self, element: etree._Element) -> dict[str, object]:
            raw_v = element.findtext(VALUE_TAG, None)
            cell = super().parse_cell(element)
            cell["raw_value"] = raw_v
            cell_type = element.get("t")
            cell["cell_type"] = cell_type
            if cell_type == "s" and raw_v is not None and raw_v.strip().isdigit():
                cell["shared_idx"] = int(raw_v.strip())
            if cell_type == "inlineStr":
                inline_el = element.find(INLINE_STRING)
                if inline_el is not None:
                    rich, rich_strike = _xlsx_rich_element_info(inline_el)
                    if rich is not None:
                        cell["value"] = rich
                    if rich_strike:
                        cell["rich_strike"] = True
            if element.find(FORMULA_TAG) is not None:
                cell["formula"] = self.parse_formula(element)
            return cell

    try:
        xlsx_fh = open(path, "rb")
    except OSError:
        raise DocumentError("Document file could not be read.") from None

    wb = None
    rich_shared_strings: list[str] | None = None
    struck_shared_indices: set[int] = set()
    struck_cells = 0
    all_parts: list[PartTuple] = []
    total_chars = 0
    try:
        try:
            wb = openpyxl.load_workbook(xlsx_fh, read_only=True, data_only=True, keep_links=False)
        except Exception:
            raise DocumentError(
                "The xlsx file is corrupt or could not be opened. "
                "If it opens in Excel or LibreOffice, save it again there as .xlsx and use the new copy."
            ) from None

        if not wb.sheetnames:
            raise DocumentError(
                "No worksheet of this workbook could be read. "
                "If it was saved as Strict Open XML, save it as a normal .xlsx workbook."
            )

        date_formats = set(getattr(wb, "_date_formats", ()))
        struck_styles: set[int] = set()
        fonts = getattr(wb, "_fonts", ())
        for s_idx, style in enumerate(getattr(wb, "_cell_styles", ())):
            nfid = getattr(style, "numFmtId", 0)
            if 27 <= nfid <= 36 or 50 <= nfid <= 58:
                date_formats.add(s_idx)
            fid = getattr(style, "fontId", None)
            if isinstance(fid, int) and 0 <= fid < len(fonts) and getattr(fonts[fid], "strike", False):
                struck_styles.add(s_idx)

        pad_count = 0
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            if not hasattr(ws, "_get_source"):
                warnings.append(f'Skipped non-worksheet tab "{sheet_name}".')
                continue
            if rich_shared_strings is None:
                rich_shared_strings, struck_shared_indices = _xlsx_patch_rich_shared_strings(path, ws._shared_strings)
            if ws.sheet_state != "visible":
                warnings.append(f'Sheet "{sheet_name}" is hidden ({ws.sheet_state}); its contents were included.')

            sheet_row_nums: list[int] = []
            non_empty_cells = 0
            uncached_formulas = 0
            shortened_gap = False
            hidden_rows: list[int] = []
            hidden_col_ranges: list[str] = []

            def iter_sheet_blocks() -> Iterable[Block]:
                nonlocal non_empty_cells, uncached_formulas, pad_count, shortened_gap, struck_cells
                with ws._get_source() as src:
                    parser = _DualSheetParser(
                        src,
                        rich_shared_strings,
                        data_only=True,
                        epoch=wb.epoch,
                        date_formats=date_formats,
                        timedelta_formats=wb._timedelta_formats,
                    )
                    for row_idx, raw_cells in parser.parse():
                        items: list[tuple[str, str, dict[str, str]]] = []
                        prev_col = 0
                        for cell in raw_cells:
                            val = cell.get("value")
                            raw_formula = cell.get("formula")
                            cell_type = cell.get("cell_type")
                            if val is None and cell_type == "str":
                                continue
                            if val is None and raw_formula is None:
                                continue

                            non_empty_cells += 1
                            if non_empty_cells > MAX_SHEET_CELLS:
                                raise DocumentError(
                                    f'Sheet "{sheet_name}" holds more than {MAX_SHEET_CELLS:,} non-empty cells, '
                                    "which is the limit for one sheet."
                                )

                            detail: dict[str, str] = {}
                            formula_str: str | None = None
                            if raw_formula is not None:
                                if isinstance(raw_formula, ArrayFormula):
                                    formula_str = raw_formula.text or "="
                                elif isinstance(raw_formula, DataTableFormula):
                                    formula_str = "=TABLE()"
                                else:
                                    formula_str = str(raw_formula)
                                if not formula_str.startswith("="):
                                    formula_str = "=" + formula_str
                                detail["formula"] = formula_str

                            style_id = int(cell.get("style_id") or 0)
                            num_fmt = _xlsx_number_format(wb, style_id)
                            if num_fmt and num_fmt.lower() != "general":
                                detail["number_format"] = num_fmt

                            if val is None and formula_str is not None:
                                cell_text = formula_str
                                uncached_formulas += 1
                            else:
                                if isinstance(val, str) and cell_type in ("s", "inlineStr", "str"):
                                    val = _clean_xlsx_text(val)
                                raw_v = cell.get("raw_value")
                                cell_text = _format_xlsx_value(val, raw_v if isinstance(raw_v, str) else None)
                                if not cell_text:
                                    continue

                            if (
                                style_id in struck_styles
                                or cell.get("rich_strike")
                                or (cell_type == "s" and cell.get("shared_idx") in struck_shared_indices)
                            ):
                                struck_cells += 1

                            col_idx = int(cell["column"])
                            gap = col_idx - prev_col - 1
                            if gap > 0:
                                if gap <= 20:
                                    pad = gap
                                elif gap <= _MAX_XLSX_COL_GAP and pad_count + gap <= _MAX_XLSX_PAD:
                                    pad = gap
                                    pad_count += pad
                                else:
                                    pad = 0 if prev_col == 0 else 1
                                    shortened_gap = True
                                for _ in range(pad):
                                    items.append(("", "", {}))
                            prev_col = col_idx
                            coord = f"{get_column_letter(col_idx)}{row_idx}"
                            items.append((cell_text, coord, detail))

                        block = _join_cells(items)
                        if block.text:
                            sheet_row_nums.append(row_idx)
                            yield block

                    # Collect hidden rows and columns discovered by the streaming parser
                    for r_key, attrs in parser.row_dimensions.items():
                        if str(attrs.get("hidden", "")).lower() in ("1", "true"):
                            try:
                                hidden_rows.append(int(r_key))
                            except ValueError:
                                pass
                    for attrs in parser.column_dimensions.values():
                        if str(attrs.get("hidden", "")).lower() in ("1", "true"):
                            try:
                                c_min = int(attrs["min"])
                                c_max = int(attrs.get("max", c_min))
                                start_l = get_column_letter(c_min)
                                end_l = get_column_letter(min(c_max, 16_384))
                                hidden_col_ranges.append(start_l if start_l == end_l else f"{start_l}:{end_l}")
                            except (KeyError, ValueError):
                                pass

            def label_sheet(_base: str | None, _split: int, _spans: list[SpanTuple], first: int, last: int) -> str:
                r1 = sheet_row_nums[first - 1]
                r2 = sheet_row_nums[last - 1]
                return f'sheet "{sheet_name}", rows {r1}-{r2}' if r1 != r2 else f'sheet "{sheet_name}", row {r1}'

            sheet_parts = _assemble_parts(
                iter_sheet_blocks(),
                label_part=label_sheet,
                empty_label=f'sheet "{sheet_name}"',
            )
            if len(sheet_parts) == 1:
                only = sheet_parts[0]
                sheet_parts = [PartTuple(f'sheet "{sheet_name}"', only.text, only.spans)]

            for part in sheet_parts:
                total_chars += len(part.text)
                if total_chars > MAX_TEXT_CHARS:
                    raise DocumentError(
                        f"The document holds more than {MAX_TEXT_CHARS:,} characters of text, which is the limit."
                    )
            all_parts.extend(sheet_parts)

            if uncached_formulas:
                warnings.append(
                    f'Sheet "{sheet_name}" has {uncached_formulas} formula cell(s) without cached values; '
                    "formula text shown instead."
                )
            if shortened_gap:
                warnings.append(
                    f'Sheet "{sheet_name}" has cells that are far apart; '
                    "some empty places between them are left out, "
                    "so values there may stand under another header. Use the cell locations."
                )
            if hidden_rows:
                hidden_rows.sort()
                warnings.append(
                    f'Sheet "{sheet_name}" has hidden row(s): {_compress_int_ranges(hidden_rows)}; '
                    "their contents were included."
                )
            if hidden_col_ranges:
                warnings.append(
                    f'Sheet "{sheet_name}" has hidden column(s): {", ".join(hidden_col_ranges)}; '
                    "their contents were included."
                )
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("The xlsx file is corrupt or could not be parsed.") from None
    finally:
        try:
            if wb is not None:
                wb.close()
        finally:
            xlsx_fh.close()

    if skipped["images"]:
        warnings.append(f"Skipped {skipped['images']} image(s); images are not read (no OCR).")
    if skipped["charts"]:
        warnings.append(f"Skipped {skipped['charts']} chart(s) in XLSX.")
    if skipped["smartart"]:
        warnings.append(f"Skipped {skipped['smartart']} SmartArt diagram(s) in XLSX.")
    if skipped["textboxes"]:
        warnings.append(f"Skipped {skipped['textboxes']} text box(es) in XLSX.")
    if skipped["comments"]:
        warnings.append(f"Skipped {skipped['comments']} cell comment(s) in XLSX.")
    if struck_cells:
        warnings.append(f"Found {struck_cells} struck-through cell(s) in XLSX; their contents were included.")
    return all_parts or [PartTuple("workbook", "", [])], warnings


def _pptx_clean_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n").strip()


def _pptx_run_baseline_kind(run_el: etree._Element) -> str | None:
    """Return 'sup' for positive DrawingML baseline, 'sub' for negative, else None."""
    rpr = run_el.find(f"{{{_A_NS}}}rPr")
    if rpr is None:
        return None
    raw = rpr.get("baseline")
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    if val > 0:
        return "sup"
    if val < 0:
        return "sub"
    return None


def _pptx_run_is_strike(run_el: etree._Element) -> bool:
    """Return True if a DrawingML run carries strike='sngStrike' or 'dblStrike'."""
    rpr = run_el.find(f"{{{_A_NS}}}rPr")
    if rpr is None:
        return False
    return (rpr.get("strike") or "") in ("sngStrike", "dblStrike")


def _pptx_is_hidden_shape(el: etree._Element) -> bool:
    """Return True if a PresentationML shape's p:cNvPr sets hidden='1' or 'true'."""
    for ch in el:
        local = _xml_local(ch)
        if local.startswith("nv") and local.endswith("Pr"):
            cnvpr = _xml_child(ch, "cNvPr")
            if cnvpr is not None:
                return (cnvpr.get("hidden") or "").lower() in ("1", "true")
    return False


def _pptx_extract_xml_paragraphs(el: etree._Element, counters: dict[str, int] | None = None) -> list[str]:
    """Extract paragraph texts from DrawingML <a:p>, reading a14:m equations and tracking struck runs."""
    p_tag = f"{{{_A_NS}}}p"
    r_tag = f"{{{_A_NS}}}r"
    t_tag = f"{{{_A_NS}}}t"
    br_tag = f"{{{_A_NS}}}br"
    fld_tag = f"{{{_A_NS}}}fld"
    a14_m_tag = f"{{{_A14_NS}}}m"
    omath_tags = {_mtag("oMath"), _mtag("oMathPara")}
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"

    # Collect <a:p> elements while respecting mc:AlternateContent (never both Choice and Fallback).
    p_elements: list[etree._Element] = []
    find_stack: list[etree._Element] = [el]
    while find_stack:
        node = find_stack.pop()
        if node.tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if (choice is not None and len(choice)) else node.find(mc_fallback)
            if chosen is not None:
                find_stack.append(chosen)
            continue
        if node.tag == p_tag:
            p_elements.append(node)
            continue
        find_stack.extend(reversed(list(node)))

    paras: list[str] = []
    for p_el in p_elements:
        pieces: list[str] = []
        last_ch = ""
        prev_kind: str | None = None
        prev_math = False
        child_stack: list[etree._Element] = list(reversed(list(p_el)))
        while child_stack:
            child = child_stack.pop()
            if child.tag == mc_alt:
                choice = child.find(mc_choice)
                chosen = choice if (choice is not None and len(choice)) else child.find(mc_fallback)
                if chosen is not None:
                    child_stack.extend(reversed(list(chosen)))
                continue
            if child.tag in (r_tag, fld_tag):
                t_el = child.find(t_tag)
                if t_el is None or not t_el.text:
                    continue
                run_txt = t_el.text.replace("\x0b", "\n")
                if counters is not None and run_txt.strip() and _pptx_run_is_strike(child):
                    counters["strikethrough"] += 1
                kind = _pptx_run_baseline_kind(child)
                if (
                    kind == "sup"
                    and prev_kind != "sup"
                    and last_ch.isdigit()
                    and not run_txt[0].isspace()
                    and not run_txt.startswith("^")
                ):
                    pieces.append("^")
                elif (
                    kind == "sub"
                    and prev_kind != "sub"
                    and last_ch.isdigit()
                    and not run_txt[0].isspace()
                    and not run_txt.startswith("_")
                ):
                    pieces.append("_")
                elif (
                    kind is None
                    and (prev_kind in ("sup", "sub") or prev_math)
                    and last_ch.isdigit()
                    and run_txt[0].isdigit()
                ):
                    pieces.append(" ")
                pieces.append(run_txt)
                last_ch = run_txt[-1]
                prev_kind = kind
                prev_math = False
            elif child.tag == a14_m_tag or child.tag in omath_tags:
                eq_txt = _docx_extract_math_text(child)
                if eq_txt:
                    if last_ch.isdigit() and eq_txt[0].isdigit():
                        pieces.append(" ")
                    pieces.append(eq_txt)
                    last_ch = eq_txt[-1]
                    prev_kind = None
                    prev_math = True
            elif child.tag == br_tag:
                pieces.append("\n")
                last_ch = "\n"
                prev_kind = None
                prev_math = False
        txt = _pptx_clean_text("".join(pieces))
        if txt:
            paras.append(txt)
    return paras


def _pptx_table_cell_text(tc_el: etree._Element, counters: dict[str, int] | None = None) -> str:
    """Extract paragraph text from one DrawingML <a:tc> table cell."""
    tx_body = tc_el.find(f"{{{_A_NS}}}txBody")
    if tx_body is None:
        return ""
    return " ".join(_pptx_extract_xml_paragraphs(tx_body, counters))


_PPTX_CHART_ALIASES: dict[str, str] = {
    "area3DChart": "areaChart",
    "bar3DChart": "barChart",
    "line3DChart": "lineChart",
    "pie3DChart": "pieChart",
    "ofPieChart": "pieChart",
    "stockChart": "lineChart",
    "surfaceChart": "lineChart",
    "surface3DChart": "lineChart",
}
_PPTX_AXIS_TAGS = frozenset({"valAx", "catAx", "dateAx", "serAx"})
_PPTX_AUTO_DLBL_FIELD_TYPES = frozenset(
    {"VALUE", "CATEGORYNAME", "SERIESNAME", "PERCENTAGE", "XVALUE", "YVALUE", "BUBBLESIZE"}
)


def _pptx_series_num_values(series: object, tag_name: str) -> list[str]:
    """Read indexed values from a chart series element (<c:val>, <c:yVal>, <c:xVal>, or <c:bubbleSize>)."""
    ser_el = getattr(series, "_element", None)
    if ser_el is None:
        return []
    box = _xml_child(ser_el, tag_name)
    if box is None:
        return []
    by_idx: dict[int, str] = {}
    for pt in box.iter():
        if _xml_local(pt) != "pt":
            continue
        v_el = _xml_child(pt, "v")
        if v_el is None or v_el.text is None:
            continue
        raw = v_el.text.strip()
        try:
            idx = int(pt.get("idx", str(len(by_idx))))
        except ValueError:
            idx = len(by_idx)
        if not (0 <= idx < _MAX_CHART_POINTS):
            continue
        try:
            num = int(raw) if ("." not in raw and "e" not in raw.lower()) else float(raw)
            formatted = _format_xlsx_value(num, raw)
        except ValueError:
            formatted = raw
        by_idx[idx] = formatted
    if not by_idx:
        return []
    count = min(max(by_idx) + 1, _MAX_CHART_POINTS)
    return [by_idx.get(i, "") for i in range(count)]


def _pptx_chart_title_text(title_el: etree._Element, counters: dict[str, int] | None = None) -> str:
    """Extract text from a DrawingML chart/axis <c:title> element (c:rich or c:strRef)."""
    tx = _xml_child(title_el, "tx")
    if tx is None:
        return ""
    rich = _xml_child(tx, "rich")
    if rich is not None:
        return " ".join(_pptx_extract_xml_paragraphs(rich, counters))
    str_ref = _xml_child(tx, "strRef")
    str_cache = _xml_child(str_ref, "strCache") if str_ref is not None else None
    if str_cache is not None:
        vals: list[str] = []
        for ch in str_cache:
            if _xml_local(ch) == "pt":
                v_el = _xml_child(ch, "v")
                if v_el is not None and v_el.text:
                    cleaned = _pptx_clean_text(v_el.text)
                    if cleaned:
                        vals.append(cleaned)
        return " ".join(vals)
    return ""


def _pptx_alias_unsupported_chart(chart: object) -> object:
    """If chartSpace has 3D/ofPie/stock/surface plots python-pptx rejects, return an aliased Chart copy."""
    chart_space = getattr(chart, "_chartSpace", None)
    if chart_space is None:
        return chart
    if not any(_xml_local(el) in _PPTX_CHART_ALIASES for el in chart_space.iter()):
        return chart
    from pptx.chart.chart import Chart
    from pptx.oxml import parse_xml

    copied = etree.fromstring(etree.tostring(chart_space), parser=_SAFE_XML_PARSER)
    for el in copied.iter():
        local = _xml_local(el)
        if local in _PPTX_CHART_ALIASES:
            q = etree.QName(el)
            el.tag = f"{{{q.namespace}}}{_PPTX_CHART_ALIASES[local]}"
    return Chart(parse_xml(etree.tostring(copied)), chart.part)


def _xml_local(el: etree._Element) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _xml_child(el: etree._Element, local_name: str) -> etree._Element | None:
    return next((ch for ch in el if _xml_local(ch) == local_name), None)


def _pptx_chart_epoch(chart: object) -> dt.datetime:
    """Return MAC_EPOCH if chartSpace sets c:date1904 to true, else WINDOWS_EPOCH."""
    from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH

    chart_space = getattr(chart, "_chartSpace", None)
    if chart_space is None:
        return WINDOWS_EPOCH
    el = _xml_child(chart_space, "date1904")
    if el is not None and (el.get("val", "1") or "").lower() in ("1", "true"):
        return MAC_EPOCH
    return WINDOWS_EPOCH


def _pptx_chart_categories(plot: object, epoch: dt.datetime) -> list[str]:
    """Read chart plot categories, supporting multi-level hierarchies, date serials, and clean numbers."""
    from openpyxl.styles.numbers import is_date_format
    from openpyxl.utils.datetime import from_excel

    plot_el = getattr(plot, "_element", None)
    if plot_el is not None:
        first_ser = _xml_child(plot_el, "ser")
        cat_el = _xml_child(first_ser, "cat") if first_ser is not None else None
        if cat_el is not None:
            mlvl_ref = _xml_child(cat_el, "multiLvlStrRef")
            mlvl_cache = _xml_child(mlvl_ref, "multiLvlStrCache") if mlvl_ref is not None else None
            if mlvl_cache is not None:
                levels: list[dict[int, str]] = []
                max_idx = -1
                for ch in mlvl_cache:
                    if _xml_local(ch) != "lvl":
                        continue
                    lvl_map: dict[int, str] = {}
                    for pt in ch:
                        if _xml_local(pt) != "pt":
                            continue
                        v_el = _xml_child(pt, "v")
                        if v_el is None:
                            continue
                        try:
                            idx = int(pt.get("idx", str(len(lvl_map))))
                        except ValueError:
                            continue
                        if not (0 <= idx < _MAX_CHART_POINTS):
                            continue
                        lvl_map[idx] = _pptx_clean_text(v_el.text or "")
                        if idx > max_idx:
                            max_idx = idx
                    levels.append(lvl_map)
                if levels and max_idx >= 0:
                    count = min(max_idx + 1, _MAX_CHART_POINTS)
                    current = [""] * len(levels)
                    labels: list[str] = []
                    for i in range(count):
                        current = [lvl.get(i, "" if n == 0 else current[n]) for n, lvl in enumerate(levels)]
                        labels.append(" ".join(text for text in reversed(current) if text))
                    return labels
            num_ref = _xml_child(cat_el, "numRef")
            num_box = _xml_child(num_ref, "numCache") if num_ref is not None else _xml_child(cat_el, "numLit")
            if num_box is not None:
                fmt_el = _xml_child(num_box, "formatCode")
                cache_fmt = fmt_el.text.strip() if (fmt_el is not None and fmt_el.text) else ""
                pts: dict[int, str] = {}
                max_idx = -1
                for ch in num_box:
                    if _xml_local(ch) != "pt":
                        continue
                    v_el = _xml_child(ch, "v")
                    if v_el is None or v_el.text is None:
                        continue
                    try:
                        idx = int(ch.get("idx", str(len(pts))))
                    except ValueError:
                        idx = len(pts)
                    if not (0 <= idx < _MAX_CHART_POINTS):
                        continue
                    raw = v_el.text.strip()
                    pt_fmt = (ch.get("formatCode") or "").strip() or cache_fmt
                    formatted = raw
                    try:
                        if pt_fmt and is_date_format(pt_fmt):
                            dt_val = from_excel(float(raw), epoch)
                            formatted = _format_xlsx_value(dt_val)
                        else:
                            num = int(raw) if ("." not in raw and "e" not in raw.lower()) else float(raw)
                            formatted = _format_xlsx_value(num, raw)
                    except (ValueError, OverflowError):
                        formatted = raw
                    pts[idx] = formatted
                    if idx > max_idx:
                        max_idx = idx
                if max_idx >= 0:
                    count = min(max_idx + 1, _MAX_CHART_POINTS)
                    return [pts.get(i, "") for i in range(count)]

    try:
        return [_pptx_clean_text(str(c)) for c in plot.categories]
    except Exception:
        return []


def _pptx_dlbl_unlinked_format(container: etree._Element | None) -> str:
    """Return c:numFmt/@formatCode when sourceLinked is false and label shows values (not percent-only)."""
    if container is None:
        return ""
    num_fmt = _xml_child(container, "numFmt")
    if num_fmt is None:
        return ""
    shows_value = _xml_child(container, "showVal")
    if shows_value is not None:
        if (shows_value.get("val") or "1").lower() in ("0", "false"):
            return ""
    else:
        shows_percent = _xml_child(container, "showPercent")
        if shows_percent is not None and (shows_percent.get("val") or "1").lower() not in ("0", "false"):
            return ""
    if (num_fmt.get("sourceLinked", "1") or "").lower() in ("0", "false"):
        return (num_fmt.get("formatCode") or "").strip()
    return ""


def _pptx_series_value_formats(
    plot_el: etree._Element | None,
    ser_el: etree._Element | None,
) -> tuple[str, dict[int, str]]:
    """Return (default_format, per_point_format_overrides) for a chart series."""
    plot_dlbl_fmt = _pptx_dlbl_unlinked_format(_xml_child(plot_el, "dLbls") if plot_el is not None else None)
    ser_dlbls = _xml_child(ser_el, "dLbls") if ser_el is not None else None
    ser_dlbl_fmt = _pptx_dlbl_unlinked_format(ser_dlbls)

    pt_dlbl_fmts: dict[int, str] = {}
    if ser_dlbls is not None:
        for ch in ser_dlbls:
            if _xml_local(ch) != "dLbl":
                continue
            idx_el = _xml_child(ch, "idx")
            fmt = _pptx_dlbl_unlinked_format(ch)
            if idx_el is not None and fmt:
                try:
                    pt_dlbl_fmts[int(idx_el.get("val", ""))] = fmt
                except ValueError:
                    pass

    cache_fmt = ""
    pt_cache_fmts: dict[int, str] = {}
    if ser_el is not None:
        val_el = _xml_child(ser_el, "val")
        if val_el is None:
            val_el = _xml_child(ser_el, "yVal")
        if val_el is not None:
            num_ref = _xml_child(val_el, "numRef")
            num_box = _xml_child(num_ref, "numCache") if num_ref is not None else _xml_child(val_el, "numLit")
            if num_box is not None:
                fmt_el = _xml_child(num_box, "formatCode")
                if fmt_el is not None and fmt_el.text:
                    cache_fmt = fmt_el.text.strip()
                for ch in num_box:
                    if _xml_local(ch) != "pt":
                        continue
                    pt_fmt = (ch.get("formatCode") or "").strip()
                    if pt_fmt:
                        try:
                            pt_cache_fmts[int(ch.get("idx", ""))] = pt_fmt
                        except ValueError:
                            pass

    dlbl_default = ser_dlbl_fmt or plot_dlbl_fmt
    default_fmt = dlbl_default or cache_fmt
    per_point: dict[int, str] = {}
    if not dlbl_default:
        per_point.update(pt_cache_fmts)
    per_point.update(pt_dlbl_fmts)
    return default_fmt, per_point


def _pptx_extract_chart_blocks(
    shape: object,
    loc_prefix: str,
    counters: dict[str, int] | None = None,
) -> list[Block]:
    """Extract chart title, axis titles, categories, XY/bubble values, and series values from a chart."""
    blocks: list[Block] = []
    try:
        chart = _pptx_alias_unsupported_chart(shape.chart)
    except Exception:
        if counters is not None:
            counters["skipped_charts"] += 1
        return blocks

    try:
        if chart.has_title:
            title = _pptx_chart_title_text(chart.chart_title._element, counters)
            if title:
                blocks.append(Block(title, [(0, len(title), f"{loc_prefix}, title", {})], None))
    except Exception:
        pass

    chart_space = getattr(chart, "_chartSpace", None)
    chart_el = _xml_child(chart_space, "chart") if chart_space is not None else None
    plot_area = _xml_child(chart_el, "plotArea") if chart_el is not None else None

    # Axis titles in document order, omitting any axis that declares c:dispUnits (warn once per chart).
    has_disp_units = False
    if plot_area is not None:
        axis_title_idx = 0
        for ax in plot_area:
            if _xml_local(ax) not in _PPTX_AXIS_TAGS:
                continue
            if _xml_child(ax, "dispUnits") is not None:
                has_disp_units = True
                continue
            title_el = _xml_child(ax, "title")
            if title_el is not None:
                ax_title = _pptx_chart_title_text(title_el, counters)
                if ax_title:
                    axis_title_idx += 1
                    blocks.append(
                        Block(ax_title, [(0, len(ax_title), f"{loc_prefix}, axis title {axis_title_idx}", {})], None)
                    )
    if has_disp_units and counters is not None:
        counters["disp_units_charts"] += 1

    # Count data labels that carry their own typed text (ignoring automatic fields such as [VALUE]).
    if chart_space is not None and counters is not None:
        for el in chart_space.iter():
            if _xml_local(el) != "dLbl":
                continue
            tx = _xml_child(el, "tx")
            rich = _xml_child(tx, "rich") if tx is not None else None
            if rich is not None and any(
                _xml_local(t) == "t"
                and (t.text or "").strip()
                and not (
                    t.getparent() is not None
                    and _xml_local(t.getparent()) == "fld"
                    and t.getparent().get("type") in _PPTX_AUTO_DLBL_FIELD_TYPES
                )
                for t in rich.iter()
            ):
                counters["custom_dlbls"] += 1

    epoch = _pptx_chart_epoch(chart)
    had_unreadable_plot = False
    raw_chart_els = [ch for ch in plot_area if _xml_local(ch).endswith("Chart")] if plot_area is not None else []
    try:
        num_plots = len(chart.plots)
    except Exception:
        num_plots = 0
        had_unreadable_plot = True

    if num_plots < len(raw_chart_els) or (num_plots == 0 and not raw_chart_els):
        had_unreadable_plot = True

    for plot_idx in range(num_plots):
        try:
            plot = chart.plots[plot_idx]
            plot_el = getattr(plot, "_element", None)
            cats = _pptx_chart_categories(plot, epoch)
            if any(cats):
                cat_items: list[tuple[str, str, dict[str, str]]] = [("", "", {})]
                for c_i, c_val in enumerate(cats, start=1):
                    cat_items.append((c_val, f"{loc_prefix}, category {c_i}", {}))
                blk = _join_cells(cat_items)
                if blk.text:
                    blocks.append(blk)
            for s_idx, series in enumerate(plot.series, start=1):
                s_name = _pptx_clean_text(str(series.name or "")) or f"Series {s_idx}"
                ser_el = getattr(series, "_element", None)
                default_fmt, per_point_fmts = _pptx_series_value_formats(plot_el, ser_el)
                x_vals = [] if any(cats) else _pptx_series_num_values(series, "xVal")
                if x_vals:
                    x_items: list[tuple[str, str, dict[str, str]]] = [
                        (f"{s_name} (x)", f"{loc_prefix}, series {s_idx} ({s_name}), x", {})
                    ]
                    for x_i, x_txt in enumerate(x_vals, start=1):
                        x_items.append((x_txt, f"{loc_prefix}, series {s_idx} ({s_name}), x {x_i}", {}))
                    x_blk = _join_cells(x_items)
                    if x_blk.text:
                        blocks.append(x_blk)
                items: list[tuple[str, str, dict[str, str]]] = [(s_name, f"{loc_prefix}, series {s_idx}", {})]
                values = _pptx_series_num_values(series, "val") or _pptx_series_num_values(series, "yVal")
                for v_idx, v_txt in enumerate(values, start=1):
                    if v_idx - 1 < len(cats) and cats[v_idx - 1]:
                        v_loc = f"{loc_prefix}, series {s_idx} ({s_name}), {cats[v_idx - 1]}"
                    elif v_idx - 1 < len(x_vals) and x_vals[v_idx - 1]:
                        v_loc = f"{loc_prefix}, series {s_idx} ({s_name}), x={x_vals[v_idx - 1]}"
                    else:
                        v_loc = f"{loc_prefix}, series {s_idx} ({s_name}), value {v_idx}"
                    v_fmt = per_point_fmts.get(v_idx - 1, default_fmt)
                    v_detail = {"number_format": v_fmt} if (v_fmt and v_fmt.lower() != "general") else {}
                    items.append((v_txt, v_loc, v_detail))
                blk = _join_cells(items)
                if blk.text:
                    blocks.append(blk)
                bubble_vals = _pptx_series_num_values(series, "bubbleSize")
                if bubble_vals:
                    b_items: list[tuple[str, str, dict[str, str]]] = [
                        (f"{s_name} (size)", f"{loc_prefix}, series {s_idx} ({s_name}), size", {})
                    ]
                    for b_i, b_txt in enumerate(bubble_vals, start=1):
                        b_items.append((b_txt, f"{loc_prefix}, series {s_idx} ({s_name}), size {b_i}", {}))
                    b_blk = _join_cells(b_items)
                    if b_blk.text:
                        blocks.append(b_blk)
        except Exception:
            had_unreadable_plot = True

    if had_unreadable_plot and counters is not None:
        counters["skipped_charts"] += 1
    return blocks


def _parse_pptx(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse a PPTX presentation with one part per slide, grouped shapes, tables, charts, and speaker notes."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    _validate_ooxml_zip(path, "pptx")
    warnings: list[str] = []
    try:
        prs = Presentation(str(path))
    except Exception:
        raise DocumentError("The pptx file is corrupt or could not be opened.") from None

    slides = list(prs.slides)
    if len(slides) > MAX_SLIDES:
        raise DocumentError(f"The presentation has more than {MAX_SLIDES} slides, which is the limit.")

    all_parts: list[PartTuple] = []
    total_chars = 0
    image_count = 0
    skipped_graphics = 0
    hidden_shapes = 0
    huge_spans = 0
    pptx_counters = {"strikethrough": 0, "skipped_charts": 0, "disp_units_charts": 0, "custom_dlbls": 0}
    blip_tag = f"{{{_A_NS}}}blip"
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"

    for slide_num, slide in enumerate(slides, start=1):
        if str(slide._element.get("show", "")).lower() in ("0", "false"):
            warnings.append(f"Slide {slide_num} is hidden; its contents were included.")

        title_shape = slide.shapes.title
        shape_num = 0
        group_num = 0
        table_num = 0
        chart_num = 0
        alt_num = 0

        def iter_table_xml(tbl_el: etree._Element, grp_prefix: str) -> Iterable[Block]:
            nonlocal table_num, huge_spans
            table_num += 1
            tr_tag = f"{{{_A_NS}}}tr"
            tc_tag = f"{{{_A_NS}}}tc"
            for r_idx, tr in enumerate(tbl_el.findall(tr_tag), start=1):
                items: list[tuple[str, str, dict[str, str]]] = []
                c_idx = 0
                for tc in tr.findall(tc_tag):
                    c_idx += 1
                    is_hmerge = tc.get("hMerge") in ("1", "true")
                    is_vmerge = tc.get("vMerge") in ("1", "true")
                    if is_vmerge:
                        items.append(("", "", {}))
                        continue
                    if is_hmerge:
                        continue
                    gspan = _html_parse_span_attr(tc.get("gridSpan"))
                    if gspan > MAX_TABLE_COLSPAN:
                        huge_spans += 1
                        gspan = 1
                    cell_txt = _pptx_table_cell_text(tc, pptx_counters)
                    loc = f"{grp_prefix}table {table_num}, row {r_idx}, cell {c_idx}"
                    items.append((cell_txt, loc, {}))
                    if 2 <= gspan <= _MAX_COLSPAN_PAD:
                        for _ in range(gspan - 1):
                            items.append(("", "", {}))
                block = _join_cells(items)
                if block.text:
                    yield block

        def iter_slide_blocks() -> Iterable[Block]:
            nonlocal image_count, skipped_graphics, hidden_shapes, huge_spans
            nonlocal shape_num, group_num, table_num, chart_num, alt_num
            # Walk _spTree and group XML children in exact document order so mc:AlternateContent keeps its position.
            shape_map: dict[etree._Element, object] = {s._element: s for s in slide.shapes}
            sp_tree = getattr(slide.shapes, "_spTree", None)
            initial_nodes = list(sp_tree) if sp_tree is not None else [s._element for s in slide.shapes]
            stack: list[tuple[etree._Element, str, int]] = [(el, "", 0) for el in reversed(initial_nodes)]
            tbl_tag = f"{{{_A_NS}}}tbl"
            while stack:
                el, grp_prefix, depth = stack.pop()
                local = el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""
                if el.tag == mc_alt:
                    if depth < 64:
                        choice = el.find(mc_choice)
                        chosen = choice if (choice is not None and len(choice)) else el.find(mc_fallback)
                        if chosen is not None:
                            for sub in reversed(list(chosen)):
                                stack.append((sub, grp_prefix, depth + 1))
                    continue

                if local in ("nvGrpSpPr", "grpSpPr"):
                    continue

                is_hidden = _pptx_is_hidden_shape(el)

                shape = shape_map.get(el)
                if shape is not None:
                    try:
                        stype = shape.shape_type
                    except NotImplementedError:
                        stype = None

                    if stype == MSO_SHAPE_TYPE.PICTURE:
                        image_count += 1
                        continue
                    if stype == MSO_SHAPE_TYPE.GROUP:
                        if is_hidden:
                            hidden_shapes += 1
                        if depth < 64:
                            group_num += 1
                            prefix = f"{grp_prefix}group {group_num}, "
                            for child_s in shape.shapes:
                                shape_map[child_s._element] = child_s
                            for sub in reversed(list(el)):
                                stack.append((sub, prefix, depth + 1))
                        continue

                    if getattr(shape, "has_table", False):
                        tbl_blocks = list(iter_table_xml(shape.table._tbl, grp_prefix))
                        if is_hidden and tbl_blocks:
                            hidden_shapes += 1
                        yield from tbl_blocks
                        continue

                    if getattr(shape, "has_chart", False):
                        chart_num += 1
                        prev_skipped = pptx_counters["skipped_charts"]
                        chart_blocks = _pptx_extract_chart_blocks(
                            shape, f"{grp_prefix}chart {chart_num}", pptx_counters
                        )
                        if chart_blocks:
                            if is_hidden:
                                hidden_shapes += 1
                            yield from chart_blocks
                        elif pptx_counters["skipped_charts"] == prev_skipped:
                            pptx_counters["skipped_charts"] += 1
                        continue

                    if local == "graphicFrame":
                        skipped_graphics += 1
                        continue

                    blips = len(el.findall(f".//{blip_tag}"))
                    if blips:
                        image_count += blips

                    if getattr(shape, "has_text_frame", False):
                        paras = _pptx_extract_xml_paragraphs(shape.text_frame._txBody, pptx_counters)
                        if not paras:
                            continue
                        if is_hidden:
                            hidden_shapes += 1
                        if shape == title_shape:
                            base_loc = "title"
                        else:
                            shape_num += 1
                            base_loc = f"{grp_prefix}shape {shape_num}"
                        for p_idx, p_txt in enumerate(paras, start=1):
                            loc = base_loc if len(paras) == 1 else f"{base_loc}, paragraph {p_idx}"
                            yield Block(p_txt, [(0, len(p_txt), loc, {})], None)
                    continue

                # Raw XML shape unwrapped from mc:AlternateContent (at slide or group level).
                if local == "grpSp":
                    if is_hidden:
                        hidden_shapes += 1
                    if depth < 64:
                        group_num += 1
                        prefix = f"{grp_prefix}group {group_num}, "
                        for sub in reversed(list(el)):
                            stack.append((sub, prefix, depth + 1))
                    continue
                if local == "pic":
                    image_count += 1
                    continue
                if local == "graphicFrame":
                    tbl_el = el.find(f".//{tbl_tag}")
                    if tbl_el is not None:
                        tbl_blocks = list(iter_table_xml(tbl_el, grp_prefix))
                        if is_hidden and tbl_blocks:
                            hidden_shapes += 1
                        yield from tbl_blocks
                    else:
                        skipped_graphics += 1
                    continue
                blips = len(el.findall(f".//{blip_tag}"))
                if blips:
                    image_count += blips
                alt_paras = _pptx_extract_xml_paragraphs(el, pptx_counters)
                if alt_paras:
                    if is_hidden:
                        hidden_shapes += 1
                    alt_num += 1
                    for p_idx, p_txt in enumerate(alt_paras, start=1):
                        loc = (
                            f"{grp_prefix}alternate content {alt_num}"
                            if len(alt_paras) == 1
                            else f"{grp_prefix}alternate content {alt_num}, paragraph {p_idx}"
                        )
                        yield Block(p_txt, [(0, len(p_txt), loc, {})], None)
                elif not blips and local not in ("cxnSp",):
                    skipped_graphics += 1

            if slide.has_notes_slide:
                notes_tf = slide.notes_slide.notes_text_frame
                if notes_tf is not None:
                    for n_txt in _pptx_extract_xml_paragraphs(notes_tf._txBody, pptx_counters):
                        yield Block(n_txt, [(0, len(n_txt), "notes", {})], None)

        def label_slide(_base: str | None, split: int, _spans: list[SpanTuple], _first: int, _last: int) -> str:
            return f"slide {slide_num} (part {split + 1})"

        slide_parts = _assemble_parts(
            iter_slide_blocks(),
            label_part=label_slide,
            empty_label=f"slide {slide_num}",
        )
        if len(slide_parts) == 1:
            only = slide_parts[0]
            slide_parts = [PartTuple(f"slide {slide_num}", only.text, only.spans)]

        for part in slide_parts:
            total_chars += len(part.text)
            if total_chars > MAX_TEXT_CHARS:
                raise DocumentError(
                    f"The document holds more than {MAX_TEXT_CHARS:,} characters of text, which is the limit."
                )
        all_parts.extend(slide_parts)

    if image_count:
        warnings.append(f"Skipped {image_count} image(s); images are not read (no OCR).")
    if pptx_counters["skipped_charts"]:
        warnings.append(f"Skipped {pptx_counters['skipped_charts']} unreadable chart(s) in PPTX.")
    if pptx_counters["disp_units_charts"]:
        warnings.append(
            f"{pptx_counters['disp_units_charts']} chart(s) show their values in display units "
            "such as thousands or millions; the full stored values are given."
        )
    if pptx_counters["custom_dlbls"]:
        warnings.append(f"Skipped {pptx_counters['custom_dlbls']} data label(s) with their own text in charts.")
    if skipped_graphics:
        warnings.append(f"Skipped {skipped_graphics} SmartArt or graphic frame element(s) in PPTX.")
    if hidden_shapes:
        warnings.append(f"Found {hidden_shapes} hidden shape(s) in PPTX; their contents were included.")
    if pptx_counters["strikethrough"]:
        warnings.append(
            f"Found {pptx_counters['strikethrough']} struck-through text run(s) in PPTX; their text was included."
        )
    if huge_spans:
        warnings.append(f"Ignored {huge_spans} table cell span attribute(s) exceeding {MAX_TABLE_COLSPAN:,}.")
    return all_parts or [PartTuple("presentation", "", [])], warnings


_PARSERS: dict[str, Callable[[Path], tuple[list[PartTuple], list[str]]]] = {
    "txt": lambda path: _parse_lines(path, "txt"),
    "md": lambda path: _parse_lines(path, "md"),
    "csv": _parse_csv,
    "html": _parse_html,
    "docx": _parse_docx,
    "xlsx": _parse_xlsx,
    "pptx": _parse_pptx,
}


def parse(path: Path, format: str) -> tuple[list[PartTuple], list[str]]:
    """Parse a resolved file into numbered parts with exact location spans and warnings."""
    if format not in FORMATS:
        raise DocumentError(f"Unsupported format: {format!r}. Supported formats: {', '.join(FORMATS)}.")
    parser_fn = _PARSERS.get(format)
    if parser_fn is None:
        raise DocumentError(f"The format {format!r} is not implemented yet.")
    return parser_fn(Path(path))
