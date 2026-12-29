"""Read-only, offline document parsers producing numbered text parts with exact location spans."""

from __future__ import annotations

import codecs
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
MAX_BLOCK_CHARS = 200_000
MAX_PART_CHARS = 200_000
MAX_SHEET_CELLS = 200_000
MAX_SLIDES = 500
MAX_TABLE_COLSPAN = 1_000
_MAX_COLSPAN_PAD = 50
_MAX_XLSX_COL_GAP = 20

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
                ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".emf", ".wmf",
                ".ico", ".mp3", ".mp4", ".wav", ".ttf", ".otf", ".woff", ".woff2",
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
                if cursor >= MAX_PART_TARGET_CHARS or projected > MAX_PART_CHARS:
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
                    f"Line {line_num} holds more than {MAX_BLOCK_CHARS:,} characters, "
                    "which is the limit for one block."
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
    """Pick the best delimiter among tab, semicolon, pipe, and comma."""
    sample = text[:32_768]
    sample_lines = [line for line in sample.splitlines() if line.strip()][:20]
    if not sample_lines:
        return ","

    best_delim: str | None = None
    best_score: tuple[int, int] = (-1, -99)
    for priority, delim in enumerate(_CSV_DELIMITERS):
        counts: list[int] = []
        try:
            reader = csv.reader(io.StringIO("\n".join(sample_lines), newline=""), delimiter=delim)
            for row in reader:
                if row:
                    counts.append(len(row))
        except csv.Error:
            continue
        if not counts or min(counts) < 2:
            continue
        consistent = 1 if len(set(counts)) == 1 else 0
        score = (consistent, -priority)
        if score > best_score:
            best_score = score
            best_delim = delim

    if best_delim is not None and best_score[0] == 1:
        return best_delim

    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(_CSV_DELIMITERS))
        if dialect.delimiter in _CSV_DELIMITERS:
            return dialect.delimiter
    except csv.Error:
        pass

    return best_delim or ","


def _extract_csv_headers(row: list[str]) -> dict[int, str]:
    """Return 1-based column -> header label when row 1 looks like clean column headers."""
    non_empty = [(idx, cell.strip()) for idx, cell in enumerate(row, start=1) if cell.strip()]
    if not non_empty:
        return {}
    has_text_header = any(
        len(val) <= 60 and not _CONTROL_RE.search(val) and not _CSV_NUMERIC_RE.fullmatch(val)
        for _, val in non_empty
    )
    if not has_text_header:
        return {}
    headers: dict[int, str] = {}
    for idx, val in non_empty:
        if len(val) <= 60 and not _CONTROL_RE.search(val):
            headers[idx] = val
    return headers


def _parse_csv(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse a CSV/TSV file with sniffed delimiter, encoding fallback, and row/column spans."""
    warnings: list[str] = []
    raw = _read_bytes(path)
    text = _decode_text(raw, "csv", warnings)
    if not text or not text.strip():
        return [PartTuple("rows 0", "", [])], warnings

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
        "a", "abbr", "b", "bdi", "bdo", "big", "cite", "code", "data", "del", "dfn", "em", "font", "i", "ins",
        "kbd", "mark", "q", "rp", "rt", "ruby", "s", "samp", "small", "span", "strike", "strong", "sub", "sup",
        "time", "tt", "u", "var", "wbr",
    }
)
_HTML_STRIKE_TAGS = frozenset({"del", "s", "strike"})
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
_XML_DECL_RE = re.compile(r"^\s*<\?xml\b[^>]*\?>", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t\r\n\f]+")
_HSPACE_RE = re.compile(r"[ \t\r\f]+")
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]*?\bcharset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


def _decode_html_bytes(raw: bytes, warnings: list[str]) -> str:
    """Decode HTML bytes: BOM wins over <meta charset>, else honor declared charset, else UTF-8/cp1252."""
    _reject_binary_bytes(raw, "html")
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    if raw[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff") or raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return _decode_text(raw, "html", warnings)

    head = raw[:4096]
    match = _META_CHARSET_RE.search(head)
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").strip()
        try:
            info = codecs.lookup(declared)
            if getattr(info, "_is_text_encoding", True):
                return raw.decode(info.name)
        except (LookupError, UnicodeDecodeError):
            pass

    return _decode_text(raw, "html", warnings)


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
    style = attrib.get("style")
    if style and _DISPLAY_NONE_RE.search(style):
        return "display_none"
    return None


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


def _html_collect_inline(
    root: object, state: dict[str, int], *, preserve_ws: bool = False, strip: bool = True
) -> str:
    """Iteratively collect visible text under root, separating any nested block/cell/unknown elements."""
    pieces: list[str] = []
    # Stack entries: (phase, node, meta)
    # phase 0: enter node; phase 1: emit node.tail; phase 2: exit block/cell/sup/strike wrapper.
    stack: list[tuple[int, object, object]] = [(0, root, None)]
    has_nested_row_break = False
    while stack:
        phase, node, meta = stack.pop()
        if phase == 1:
            if node.tail:
                pieces.append(node.tail)
            continue
        if phase == 2:
            kind, start_idx = meta  # type: ignore[misc]
            if kind == "sup":
                # If a digit immediately preceded <sup> and the superscript produced text, prefix '^'.
                if start_idx > 0:
                    prev_ch = _last_nonempty_char(pieces[:start_idx])
                    sup_txt = "".join(pieces[start_idx:])
                    if prev_ch.isdigit() and sup_txt and not sup_txt[0].isspace() and not sup_txt.startswith("^"):
                        pieces.insert(start_idx, "^")
            elif kind == "strike":
                if "".join(pieces[start_idx:]).strip():
                    state["strikethrough"] += 1
            elif kind == "sep":
                if len(pieces) > start_idx:
                    pieces.append(" ")
            elif kind == "row":
                if len(pieces) > start_idx:
                    pieces.append("\n")
                    has_nested_row_break = True
            continue

        if node is not root:
            reason = _html_skip_reason(node)
            if reason == "display_none":
                state["display_none"] += 1
                continue
            if reason == "skip":
                continue

        tag = _html_tag(node)
        if tag == "img":
            state["images"] += 1
            continue
        if tag == "br":
            pieces.append("\n" if preserve_ws else " ")
            continue

        if node is not root:
            if tag == "sup":
                stack.append((2, node, ("sup", len(pieces))))
            elif tag in _HTML_STRIKE_TAGS:
                stack.append((2, node, ("strike", len(pieces))))
            elif tag == "tr":
                if pieces and not pieces[-1].endswith("\n"):
                    pieces.append("\n")
                    has_nested_row_break = True
                stack.append((2, node, ("row", len(pieces))))
            elif tag in ("td", "th"):
                if pieces and not pieces[-1].endswith(("\n", " | ")):
                    pieces.append(" | ")
            elif tag not in _HTML_INLINE_TAGS:
                # Any non-inline element (div, p, option, unknown custom tag, etc.) separates text.
                if pieces and not pieces[-1].endswith((" ", "\n", " | ")):
                    pieces.append(" ")
                stack.append((2, node, ("sep", len(pieces))))

        if node.text:
            pieces.append(node.text)

        children = list(node)
        for child in reversed(children):
            stack.append((1, child, None))
            stack.append((0, child, None))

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


def _html_is_pure_inline_subtree(el: object) -> bool:
    """Return True if every visible descendant of el is a known inline phrasing tag (or br/img)."""
    stack = list(el)
    while stack:
        child = stack.pop()
        if _html_skip_reason(child) is not None:
            continue
        tag = _html_tag(child)
        if tag not in _HTML_INLINE_TAGS and tag not in ("br", "img"):
            return False
        stack.extend(child)
    return True


def _html_parse_span_attr(val: str | None) -> int:
    if not val:
        return 1
    try:
        parsed = int(val.strip())
        return parsed if parsed >= 1 else 1
    except ValueError:
        return 1


def _html_extract_table(
    table_el: object, headings: list[tuple[int, str]], state: dict[str, int]
) -> Iterable[Block]:
    """Extract one HTML table row by row, keeping empty cells and bounded colspan alignment."""
    state["table"] += 1
    t_idx = state["table"]
    row_idx = 0

    rows: list[object] = []
    for child in table_el:
        reason = _html_skip_reason(child)
        if reason == "display_none":
            state["display_none"] += 1
            continue
        if reason == "skip":
            continue
        tag = _html_tag(child)
        if tag == "caption":
            cap = _html_collect_inline(child, state)
            if cap:
                loc = _html_with_headings(headings, f"table {t_idx}, caption")
                yield Block(cap, [(0, len(cap), loc, {})], None)
        elif tag == "tr":
            rows.append(child)
        elif tag in ("thead", "tbody", "tfoot"):
            for sub in child:
                sub_reason = _html_skip_reason(sub)
                if sub_reason == "display_none":
                    state["display_none"] += 1
                    continue
                if sub_reason == "skip":
                    continue
                if _html_tag(sub) == "tr":
                    rows.append(sub)

    for tr in rows:
        row_idx += 1
        items: list[tuple[str, str, dict[str, str]]] = []
        cell_idx = 0
        for cell in tr:
            c_reason = _html_skip_reason(cell)
            if c_reason == "display_none":
                state["display_none"] += 1
                continue
            if c_reason == "skip":
                continue
            if _html_tag(cell) not in ("td", "th"):
                continue
            cell_idx += 1
            colspan = _html_parse_span_attr(cell.attrib.get("colspan"))
            rowspan = _html_parse_span_attr(cell.attrib.get("rowspan"))
            if colspan > MAX_TABLE_COLSPAN or rowspan > MAX_TABLE_COLSPAN:
                state["huge_spans"] += 1
                colspan = 1
            text = _html_collect_inline(cell, state)
            loc = _html_with_headings(headings, f"table {t_idx}, row {row_idx}, cell {cell_idx}")
            items.append((text, loc, {}))
            if 2 <= colspan <= _MAX_COLSPAN_PAD:
                for _ in range(colspan - 1):
                    items.append(("", "", {}))
        block = _join_cells(items)
        if block.text:
            yield block


def _parse_html(path: Path) -> tuple[list[PartTuple], list[str]]:
    """Parse static or rendered HTML into visible text blocks with heading-path locations."""
    warnings: list[str] = []
    raw = _read_bytes(path)
    text = _decode_html_bytes(raw, warnings)
    if not text or not text.strip():
        return [PartTuple("html", "", [])], warnings

    cleaned = _XML_DECL_RE.sub("", text, count=1)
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

    body = doc.find("body")
    root = body if body is not None else doc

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

    def iter_blocks() -> Iterable[Block]:
        inline_buf: list[str] = []

        def flush_inline() -> Block | None:
            if not inline_buf:
                return None
            joined = _WS_RE.sub(" ", "".join(inline_buf)).strip()
            inline_buf.clear()
            if not joined:
                return None
            state["block"] += 1
            loc = _html_with_headings(headings, f"text block {state['block']}")
            return Block(joined, [(0, len(joined), loc, {})], None)

        # Iterative traversal: ("enter", el) | ("flush", None) | ("tail", text)
        stack: list[tuple[str, object]] = [("enter", root)]
        while stack:
            action, payload = stack.pop()
            if action == "tail":
                if isinstance(payload, str) and payload:
                    inline_buf.append(payload)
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
                continue
            if reason == "skip":
                continue

            tag = _html_tag(el)
            if tag == "img":
                state["images"] += 1
                continue
            if tag == "br":
                inline_buf.append(" ")
                continue

            if tag in _HTML_HEADING_TAGS:
                blk = flush_inline()
                if blk is not None:
                    yield blk
                level = _HTML_HEADING_TAGS[tag]
                heading_text = _html_collect_inline(el, state)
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
                yield from _html_extract_table(el, headings, state)
                continue

            if tag in _HTML_BLOCK_LABELS and _html_is_pure_inline_subtree(el):
                blk = flush_inline()
                if blk is not None:
                    yield blk
                key, label_name = _HTML_BLOCK_LABELS[tag]
                content = _html_collect_inline(el, state, preserve_ws=(tag == "pre"))
                if content:
                    state[key] += 1
                    loc = _html_with_headings(headings, f"{label_name} {state[key]}")
                    yield Block(content, [(0, len(content), loc, {})], None)
                continue

            # Only known phrasing elements without structural children stay inline; everything else is a container.
            if tag in _HTML_INLINE_TAGS and _html_is_pure_inline_subtree(el):
                inline_text = _html_collect_inline(el, state, strip=False)
                if tag == "sup" and inline_text and not inline_text[0].isspace() and not inline_text.startswith("^"):
                    if _last_nonempty_char(inline_buf).isdigit():
                        inline_buf.append("^")
                if tag in _HTML_STRIKE_TAGS and inline_text.strip():
                    state["strikethrough"] += 1
                if inline_text:
                    inline_buf.append(inline_text)
                continue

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

    parts = _assemble_parts(iter_blocks(), label_part=label_html, empty_label="html")
    if state["display_none"]:
        warnings.append(f"Skipped {state['display_none']} element(s) with inline display:none.")
    if state["images"]:
        warnings.append(f"Skipped {state['images']} image(s); images are not read (no OCR).")
    if state["huge_spans"]:
        warnings.append(
            f"Ignored {state['huge_spans']} table cell span attribute(s) exceeding {MAX_TABLE_COLSPAN:,}."
        )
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
_V_NS = "urn:schemas-microsoft-com:vml"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_W_HEADING_RE = re.compile(r"^heading\s*([1-9])$", re.IGNORECASE)


def _wtag(local: str) -> str:
    return f"{{{_W_NS}}}{local}"


def _mtag(local: str) -> str:
    return f"{{{_M_NS}}}{local}"


def _docx_bool_prop(rpr: etree._Element | None, tag: str) -> bool:
    """Return True if an OOXML toggle property like w:strike or w:vanish is active."""
    if rpr is None:
        return False
    el = rpr.find(tag)
    if el is None:
        return False
    val = el.get(_wtag("val"))
    return val is None or val.lower() not in ("0", "false", "off")


def _docx_is_superscript(rpr: etree._Element | None) -> bool:
    if rpr is None:
        return False
    va = rpr.find(_wtag("vertAlign"))
    return va is not None and va.get(_wtag("val"), "").lower() == "superscript"


def _docx_scan_drawing(el: etree._Element, counters: dict[str, int]) -> None:
    """Count skipped images and text boxes inside a drawing/pict element without double-counting mc:Fallback."""
    mc_alt = f"{{{_MC_NS}}}AlternateContent"
    mc_choice = f"{{{_MC_NS}}}Choice"
    mc_fallback = f"{{{_MC_NS}}}Fallback"
    blip_tag = f"{{{_A_NS}}}blip"
    imgdata_tag = f"{{{_V_NS}}}imagedata"
    txbx_tag = _wtag("txbxContent")

    stack: list[etree._Element] = [el]
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if choice is not None else node.find(mc_fallback)
            if chosen is not None:
                stack.append(chosen)
            continue
        if tag == txbx_tag:
            counters["textboxes"] += 1
            continue
        if tag in (blip_tag, imgdata_tag):
            counters["images"] += 1
            continue
        stack.extend(reversed(list(node)))


def _docx_extract_math_text(math_el: etree._Element) -> str:
    """Read visible text (<m:t> and <w:t>) inside an OMML equation element."""
    mt_tag = _mtag("t")
    wt_tag = _wtag("t")
    pieces: list[str] = []
    stack: list[etree._Element] = list(reversed(list(math_el)))
    while stack:
        node = stack.pop()
        if node.tag in (mt_tag, wt_tag):
            if node.text:
                pieces.append(node.text)
        else:
            stack.extend(reversed(list(node)))
    return "".join(pieces)


def _docx_extract_run(
    r_el: etree._Element, counters: dict[str, int], *, inline_breaks: bool
) -> tuple[str, bool, bool]:
    """Extract text from one w:r element; returns (text, is_superscript, is_strikethrough)."""
    rpr = r_el.find(_wtag("rPr"))
    is_hidden = _docx_bool_prop(rpr, _wtag("vanish")) or _docx_bool_prop(rpr, _wtag("webHidden"))
    is_strike = _docx_bool_prop(rpr, _wtag("strike")) or _docx_bool_prop(rpr, _wtag("dstrike"))
    is_sup = _docx_is_superscript(rpr)

    t_tag = _wtag("t")
    tab_tag = _wtag("tab")
    br_tag = _wtag("br")
    cr_tag = _wtag("cr")
    nbh_tag = _wtag("noBreakHyphen")
    sym_tag = _wtag("sym")
    drawing_tag = _wtag("drawing")
    pict_tag = _wtag("pict")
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
        elif tag == tab_tag:
            pieces.append("\t")
        elif tag in (br_tag, cr_tag):
            pieces.append(" " if inline_breaks else "\n")
        elif tag == nbh_tag:
            pieces.append("-")
        elif tag == sym_tag:
            has_sym = True
            counters["symbols"] += 1
        elif tag in (drawing_tag, pict_tag):
            _docx_scan_drawing(node, counters)
        elif tag == comment_ref_tag:
            counters["comments"] += 1
        elif tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if choice is not None else node.find(mc_fallback)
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


def _docx_paragraph_text(p_el: etree._Element, counters: dict[str, int], *, inline_breaks: bool = False) -> str:
    """Extract paragraph text including w:ins, w:bdo/w:dir, w:customXml, and m:oMath; skip w:del and w:vanish."""
    pieces: list[str] = []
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
            run_text, is_sup, _ = _docx_extract_run(node, counters, inline_breaks=inline_breaks)
            if run_text:
                if is_sup and not run_text[0].isspace() and not run_text.startswith("^"):
                    if _last_nonempty_char(pieces).isdigit():
                        pieces.append("^")
                pieces.append(run_text)
        elif tag in omath_tags:
            eq_txt = _docx_extract_math_text(node)
            if eq_txt:
                pieces.append(eq_txt)
        elif tag == mc_alt:
            choice = node.find(mc_choice)
            chosen = choice if choice is not None else node.find(mc_fallback)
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
    tc_el: etree._Element, counters: dict[str, int], numbered_styles: set[str]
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
            txt = _docx_paragraph_text(node, counters, inline_breaks=True).strip()
            if txt:
                if _docx_is_numbered(node, numbered_styles):
                    counters["numbered"] += 1
                parts.append(txt)
        elif tag == alt_tag:
            counters["alt_chunks"] += 1
        elif tag in (tbl_tag, tr_tag, tc_tag):
            stack.extend(reversed(list(_docx_iter_unwrapped(node))))
    return " ".join(parts)


def _docx_iter_container(
    container: etree._Element,
    style_names: dict[str, str],
    numbered_styles: set[str],
    counters: dict[str, int],
    *,
    prefix: str = "",
    single_label: str | None = None,
) -> Iterable[Block]:
    """Yield paragraphs, headings, and table rows from a DOCX XML container in exact document order."""
    p_tag = _wtag("p")
    tbl_tag = _wtag("tbl")
    tr_tag = _wtag("tr")
    tc_tag = _wtag("tc")
    alt_tag = _wtag("altChunk")

    para_num = 0
    table_num = 0

    for child in _docx_iter_unwrapped(container):
        if child.tag == p_tag:
            txt = _docx_paragraph_text(child, counters).strip()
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
                items: list[tuple[str, str, dict[str, str]]] = []
                cell_num = 0
                for tc in _docx_iter_unwrapped(tr):
                    if tc.tag != tc_tag:
                        continue
                    cell_num += 1
                    gspan = _docx_cell_grid_span(tc)
                    if gspan > MAX_TABLE_COLSPAN:
                        counters["huge_spans"] += 1
                        gspan = 1
                    cell_txt = _docx_extract_cell_text(tc, counters, numbered_styles)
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

    counters = {
        "images": 0,
        "textboxes": 0,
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
                    )
                )

        yield from header_blocks
        yield from _docx_iter_container(doc.element.body, style_names, numbered_styles, counters)
        yield from footer_blocks

        # Reachable footnotes, endnotes, and comments
        for rel in doc.part.rels.values():
            if rel.is_external:
                continue
            reltype = rel.reltype
            if reltype.endswith("/footnotes") or reltype.endswith("/endnotes"):
                note_kind = "footnote" if reltype.endswith("/footnotes") else "endnote"
                try:
                    note_root = etree.fromstring(rel.target_part.blob, parser=_SAFE_XML_PARSER)
                except Exception:
                    continue
                for note in note_root.findall(_wtag(note_kind)):
                    note_type = note.get(_wtag("type"), "")
                    note_id = note.get(_wtag("id"), "")
                    if note_type in ("separator", "continuationSeparator") or note_id in ("-1", "0", ""):
                        continue
                    yield from _docx_iter_container(
                        note,
                        style_names,
                        numbered_styles,
                        counters,
                        prefix=f"{note_kind} {note_id}, ",
                        single_label=f"{note_kind} {note_id}",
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


def _format_xlsx_value(value: object, raw_value: str | None = None) -> str:
    """Format a raw XLSX cell value cleanly without float noise, preserving big integers and ISO dates."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        if value == 0.0:
            return "0"
        if abs(value) >= 1e15 and raw_value:
            try:
                dec = Decimal(raw_value.strip())
                if dec == dec.to_integral_value() and abs(value) < 1e25:
                    return format(dec.to_integral_value(), "f")
            except Exception:
                pass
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


def _xlsx_scan_skipped_objects(path: Path) -> dict[str, int]:
    """Count skipped embedded pictures, drawing text boxes, charts, and cell comments safely."""
    pic_tag = f"{{{_XDR_NS}}}pic"
    sp_tag = f"{{{_XDR_NS}}}sp"
    txbody_tag = f"{{{_XDR_NS}}}txBody"
    counts = {"images": 0, "textboxes": 0, "charts": 0, "comments": 0}
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for name in zf.namelist():
                low = name.lower()
                if low.startswith("xl/drawings/") and low.endswith(".xml"):
                    try:
                        root = etree.fromstring(zf.read(name), parser=_SAFE_XML_PARSER)
                    except Exception:
                        continue
                    counts["images"] += len(root.findall(f".//{pic_tag}"))
                    for sp in root.findall(f".//{sp_tag}"):
                        if sp.find(txbody_tag) is not None:
                            counts["textboxes"] += 1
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
    from openpyxl.worksheet._reader import FORMULA_TAG, VALUE_TAG, WorkSheetParser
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
            if element.find(FORMULA_TAG) is not None:
                cell["formula"] = self.parse_formula(element)
            return cell

    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except Exception:
        raise DocumentError("The xlsx file is corrupt or could not be opened.") from None

    all_parts: list[PartTuple] = []
    total_chars = 0
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            if not hasattr(ws, "_get_source"):
                warnings.append(f'Skipped non-worksheet tab "{sheet_name}".')
                continue
            if ws.sheet_state != "visible":
                warnings.append(f'Sheet "{sheet_name}" is hidden ({ws.sheet_state}); its contents were included.')

            sheet_row_nums: list[int] = []
            non_empty_cells = 0
            uncached_formulas = 0
            hidden_rows: list[int] = []
            hidden_col_ranges: list[str] = []

            def iter_sheet_blocks() -> Iterable[Block]:
                nonlocal non_empty_cells, uncached_formulas
                with ws._get_source() as src:
                    parser = _DualSheetParser(
                        src,
                        ws._shared_strings,
                        data_only=True,
                        epoch=wb.epoch,
                        date_formats=wb._date_formats,
                        timedelta_formats=wb._timedelta_formats,
                    )
                    for row_idx, raw_cells in parser.parse():
                        items: list[tuple[str, str, dict[str, str]]] = []
                        prev_col = 0
                        for cell in raw_cells:
                            val = cell.get("value")
                            raw_formula = cell.get("formula")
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
                                raw_v = cell.get("raw_value")
                                cell_text = _format_xlsx_value(val, raw_v if isinstance(raw_v, str) else None)
                                if not cell_text:
                                    continue

                            col_idx = int(cell["column"])
                            gap = col_idx - prev_col - 1
                            if gap > 0:
                                if prev_col == 0:
                                    pad = gap if gap <= _MAX_XLSX_COL_GAP else 0
                                else:
                                    pad = gap if gap <= _MAX_XLSX_COL_GAP else 1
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
        wb.close()

    if skipped["images"]:
        warnings.append(f"Skipped {skipped['images']} image(s); images are not read (no OCR).")
    if skipped["charts"]:
        warnings.append(f"Skipped {skipped['charts']} chart(s) in XLSX.")
    if skipped["textboxes"]:
        warnings.append(f"Skipped {skipped['textboxes']} text box(es) in XLSX.")
    if skipped["comments"]:
        warnings.append(f"Skipped {skipped['comments']} cell comment(s) in XLSX.")
    return all_parts or [PartTuple("workbook", "", [])], warnings


def _pptx_clean_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n").strip()


def _pptx_extract_xml_paragraphs(el: etree._Element) -> list[str]:
    """Extract paragraph texts from DrawingML <a:p> elements under el."""
    p_tag = f"{{{_A_NS}}}p"
    r_tag = f"{{{_A_NS}}}r"
    t_tag = f"{{{_A_NS}}}t"
    br_tag = f"{{{_A_NS}}}br"
    fld_tag = f"{{{_A_NS}}}fld"

    paras: list[str] = []
    for p_el in el.iter(p_tag):
        pieces: list[str] = []
        for child in p_el:
            if child.tag in (r_tag, fld_tag):
                t_el = child.find(t_tag)
                if t_el is not None and t_el.text:
                    pieces.append(t_el.text)
            elif child.tag == br_tag:
                pieces.append("\n")
        txt = _pptx_clean_text("".join(pieces))
        if txt:
            paras.append(txt)
    return paras


def _pptx_table_cell_text(tc_el: etree._Element) -> str:
    """Extract paragraph text from one DrawingML <a:tc> table cell."""
    tx_body = tc_el.find(f"{{{_A_NS}}}txBody")
    if tx_body is None:
        return ""
    return " ".join(_pptx_extract_xml_paragraphs(tx_body))


def _pptx_extract_chart_blocks(shape: object, loc_prefix: str) -> list[Block]:
    """Extract title, categories, and series values from a python-pptx chart shape."""
    blocks: list[Block] = []
    try:
        chart = shape.chart
    except Exception:
        return blocks

    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            title = _pptx_clean_text(chart.chart_title.text_frame.text)
            if title:
                blocks.append(Block(title, [(0, len(title), f"{loc_prefix}, title", {})], None))
    except Exception:
        pass

    try:
        for p_idx, plot in enumerate(chart.plots, start=1):
            cats: list[str] = []
            try:
                cats = [_pptx_clean_text(str(c)) for c in plot.categories]
            except Exception:
                cats = []
            if any(cats):
                cat_items: list[tuple[str, str, dict[str, str]]] = [("", "", {})]
                for c_i, c_val in enumerate(cats, start=1):
                    cat_items.append((c_val, f"{loc_prefix}, category {c_i}", {}))
                blk = _join_cells(cat_items)
                if blk.text:
                    blocks.append(blk)
            for s_idx, series in enumerate(plot.series, start=1):
                s_name = _pptx_clean_text(str(series.name or "")) or f"Series {s_idx}"
                items: list[tuple[str, str, dict[str, str]]] = [
                    (s_name, f"{loc_prefix}, series {s_idx}", {})
                ]
                for v_idx, val in enumerate(series.values, start=1):
                    v_txt = _format_xlsx_value(val) if val is not None else ""
                    v_loc = (
                        f"{loc_prefix}, series {s_idx} ({s_name}), {cats[v_idx - 1]}"
                        if v_idx - 1 < len(cats) and cats[v_idx - 1]
                        else f"{loc_prefix}, series {s_idx} ({s_name}), value {v_idx}"
                    )
                    items.append((v_txt, v_loc, {}))
                blk = _join_cells(items)
                if blk.text:
                    blocks.append(blk)
    except Exception:
        pass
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
    skipped_charts = 0
    skipped_graphics = 0
    huge_spans = 0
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

        def iter_slide_blocks() -> Iterable[Block]:
            nonlocal image_count, skipped_charts, skipped_graphics, huge_spans
            nonlocal shape_num, group_num, table_num, chart_num, alt_num
            # Iterative DFS over shapes and nested groups (depth capped at 64).
            stack: list[tuple[object, str, int]] = [(s, "", 0) for s in reversed(list(slide.shapes))]
            while stack:
                shape, grp_prefix, depth = stack.pop()
                try:
                    stype = shape.shape_type
                except NotImplementedError:
                    stype = None

                if stype == MSO_SHAPE_TYPE.PICTURE:
                    image_count += 1
                    continue
                if stype == MSO_SHAPE_TYPE.GROUP:
                    if depth < 64:
                        group_num += 1
                        prefix = f"{grp_prefix}group {group_num}, "
                        for child in reversed(list(shape.shapes)):
                            stack.append((child, prefix, depth + 1))
                    continue

                if getattr(shape, "has_table", False):
                    table_num += 1
                    tbl_el = shape.table._tbl
                    tr_tag = f"{{{_A_NS}}}tr"
                    tc_tag = f"{{{_A_NS}}}tc"
                    for r_idx, tr in enumerate(tbl_el.findall(tr_tag), start=1):
                        items: list[tuple[str, str, dict[str, str]]] = []
                        c_idx = 0
                        for tc in tr.findall(tc_tag):
                            c_idx += 1
                            if tc.get("hMerge") in ("1", "true") or tc.get("vMerge") in ("1", "true"):
                                continue
                            gspan = _html_parse_span_attr(tc.get("gridSpan"))
                            if gspan > MAX_TABLE_COLSPAN:
                                huge_spans += 1
                                gspan = 1
                            cell_txt = _pptx_table_cell_text(tc)
                            loc = f"{grp_prefix}table {table_num}, row {r_idx}, cell {c_idx}"
                            items.append((cell_txt, loc, {}))
                            if 2 <= gspan <= _MAX_COLSPAN_PAD:
                                for _ in range(gspan - 1):
                                    items.append(("", "", {}))
                        block = _join_cells(items)
                        if block.text:
                            yield block
                    continue

                if getattr(shape, "has_chart", False):
                    chart_num += 1
                    chart_blocks = _pptx_extract_chart_blocks(shape, f"{grp_prefix}chart {chart_num}")
                    if chart_blocks:
                        yield from chart_blocks
                    else:
                        skipped_charts += 1
                    continue

                el = getattr(shape, "_element", None)
                if el is not None and isinstance(el.tag, str) and el.tag.endswith("}graphicFrame"):
                    skipped_graphics += 1
                    continue

                # Count embedded pictures inside placeholders or non-picture shapes.
                if el is not None:
                    blips = len(el.findall(f".//{blip_tag}"))
                    if blips:
                        image_count += blips

                if getattr(shape, "has_text_frame", False):
                    paras = [_pptx_clean_text(p.text) for p in shape.text_frame.paragraphs]
                    paras = [p for p in paras if p]
                    if not paras:
                        continue
                    if shape == title_shape:
                        base_loc = "title"
                    else:
                        shape_num += 1
                        base_loc = f"{grp_prefix}shape {shape_num}"
                    for p_idx, p_txt in enumerate(paras, start=1):
                        loc = base_loc if len(paras) == 1 else f"{base_loc}, paragraph {p_idx}"
                        yield Block(p_txt, [(0, len(p_txt), loc, {})], None)

            # Inspect mc:AlternateContent shapes on slide (python-pptx slide.shapes omits them).
            sp_tree = getattr(slide.shapes, "_spTree", None)
            if sp_tree is not None:
                for child in sp_tree:
                    if child.tag != mc_alt:
                        continue
                    choice = child.find(mc_choice)
                    chosen = choice if choice is not None else child.find(mc_fallback)
                    if chosen is None:
                        continue
                    blips = len(chosen.findall(f".//{blip_tag}"))
                    if blips:
                        image_count += blips
                    alt_paras = _pptx_extract_xml_paragraphs(chosen)
                    if alt_paras:
                        alt_num += 1
                        for p_idx, p_txt in enumerate(alt_paras, start=1):
                            loc = (
                                f"alternate content {alt_num}"
                                if len(alt_paras) == 1
                                else f"alternate content {alt_num}, paragraph {p_idx}"
                            )
                            yield Block(p_txt, [(0, len(p_txt), loc, {})], None)
                    elif not blips:
                        skipped_graphics += 1

            if slide.has_notes_slide:
                notes_tf = slide.notes_slide.notes_text_frame
                if notes_tf is not None:
                    for p in notes_tf.paragraphs:
                        n_txt = _pptx_clean_text(p.text)
                        if n_txt:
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
    if skipped_charts:
        warnings.append(f"Skipped {skipped_charts} unreadable chart(s) in PPTX.")
    if skipped_graphics:
        warnings.append(f"Skipped {skipped_graphics} SmartArt or graphic frame element(s) in PPTX.")
    if huge_spans:
        warnings.append(
            f"Ignored {huge_spans} table cell span attribute(s) exceeding {MAX_TABLE_COLSPAN:,}."
        )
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
