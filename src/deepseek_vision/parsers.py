"""Read-only, offline document parsers producing numbered text parts with exact location spans."""

from __future__ import annotations

import csv
import io
import os
import re
import stat
import zipfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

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

            # Stream-check XML/rels members for actual inflated size (guards lied headers) and DTD/XXE.
            actual_total = 0
            content_types_bytes = b""
            for info in infos:
                lower_name = info.filename.lower()
                is_xml = lower_name.endswith(".xml") or lower_name.endswith(".rels")
                if not is_xml:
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
) -> Block:
    """Join non-empty cells of a row with ' | ' and compute exact offsets within the block text."""
    parts: list[str] = []
    cells: list[tuple[int, int, str, dict[str, str]]] = []
    pos = 0
    for cell_text, location, detail in items:
        if not cell_text:
            continue
        if parts:
            pos += 3  # len(" | ")
        start = pos
        end = pos + len(cell_text)
        parts.append(cell_text)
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


_CSV_DELIMITERS = (",", ";", "\t", "|")
_CSV_NUMERIC_RE = re.compile(r"^[+-]?(?:\d[\d,._ ]*|\.\d+)(?:%|e[+-]?\d+)?$", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sniff_csv_delimiter(text: str) -> str:
    """Pick the best delimiter among comma, semicolon, tab, and pipe."""
    sample = text[:32_768]
    sample_lines = [line for line in sample.splitlines() if line.strip()][:20]
    if not sample_lines:
        return ","

    best_delim: str | None = None
    best_score: tuple[int, int, int] = (0, 0, 0)
    for priority, delim in enumerate(_CSV_DELIMITERS):
        counts: list[int] = []
        try:
            reader = csv.reader(io.StringIO("\n".join(sample_lines), newline=""), delimiter=delim)
            for row in reader:
                if row:
                    counts.append(len(row))
        except csv.Error:
            continue
        if not counts or max(counts) < 2:
            continue
        consistent = 1 if len(set(counts)) == 1 else 0
        min_cols = min(counts)
        score = (consistent, min_cols, -priority)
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


_PARSERS: dict[str, Callable[[Path], tuple[list[PartTuple], list[str]]]] = {
    "txt": lambda path: _parse_lines(path, "txt"),
    "md": lambda path: _parse_lines(path, "md"),
    "csv": _parse_csv,
}


def parse(path: Path, format: str) -> tuple[list[PartTuple], list[str]]:
    """Parse a resolved file into numbered parts with exact location spans and warnings."""
    if format not in FORMATS:
        raise DocumentError(f"Unsupported format: {format!r}. Supported formats: {', '.join(FORMATS)}.")
    parser_fn = _PARSERS.get(format)
    if parser_fn is None:
        raise DocumentError(f"The format {format!r} is not implemented yet.")
    return parser_fn(Path(path))
