"""Local PDF resolution, text extraction, and rendering powered by pypdfium2.

PDFium runs only in a child process, which is this module started as a program.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageDraw, ImageFont

try:
    import resource
except ImportError:  # Windows: only the time limit applies
    resource = None

ROOT_ENV_VAR = "DEEPSEEK_VISION_ROOT"

MIN_DPI = 72
MAX_DPI = 400
MAX_CONTACT_SHEET_PAGES = 20

# Output render caps so abnormally large PDF pages cannot exhaust memory.
# US Letter and A4 at 400 DPI (~15.0-15.5 MP) stay uncapped.
MAX_RENDER_PIXELS = 16_000_000
MAX_RENDER_DIM = 8192

# A tiny file can hold a page that takes hours to load or draw, or many GB of memory. PDFium cannot be
# interrupted, so each call runs in a child process, which ends itself at the first limit it reaches.
MAX_SECONDS = 20
MAX_MEMORY = 2**30
# Quotes are matched in the server, outside those limits, so the text handed to it is limited too.
MAX_TEXT_CHARS = 20_000_000
# One page needs far more memory to match than the same text on many pages.
MAX_PAGE_CHARS = 200_000
# The parent kills a child that has not ended this long after its time limit.
_GRACE_SECONDS = 5
# PDFium keeps what it read of every page until the document is closed, which is over 1 GB for some scans.
_REOPEN_PAGES = 20
_TIME_EXIT, _MEMORY_EXIT = 71, 72
_FAILED = "The PDF could not be processed."
_STOPPED = "The call was cancelled."
# -P keeps the working directory, which may hold downloaded files, off the child's import path.
_CHILD = [sys.executable, "-P", "-m", "deepseek_vision.pdf"]

_THUMB_MAX_W = 360
_THUMB_MAX_H = 460
_LABEL_HEIGHT = 28
_CELL_PAD = 12
_GRID_MAX_COLS = 4
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_SINGLE_PAGE_RE = re.compile(r"[0-9]{1,9}")
_PAGE_RANGE_RE = re.compile(r"([0-9]{1,9})\s*-\s*([0-9]{1,9})")

# PDFium replaces a line-end hyphen and its line break with U+FFFE (U+0002 in some versions).
_PDFIUM_HYPHEN_RE = re.compile(r"\ufffe|(?<=[^\W\d_])\x02(?=[^\W\d_])")

# Annotations whose meaning the text of a page cannot show.
_MARKS = {
    pdfium_c.FPDF_ANNOT_TEXT, pdfium_c.FPDF_ANNOT_LINE, pdfium_c.FPDF_ANNOT_SQUARE, pdfium_c.FPDF_ANNOT_CIRCLE,
    pdfium_c.FPDF_ANNOT_POLYGON, pdfium_c.FPDF_ANNOT_POLYLINE, pdfium_c.FPDF_ANNOT_STRIKEOUT, pdfium_c.FPDF_ANNOT_STAMP,
    pdfium_c.FPDF_ANNOT_CARET, pdfium_c.FPDF_ANNOT_INK,
}  # fmt: skip
_HIDDEN = pdfium_c.FPDF_ANNOT_FLAG_HIDDEN | pdfium_c.FPDF_ANNOT_FLAG_NOVIEW

# One child at a time, so that parallel calls cannot use several times the memory limit.
_PDFIUM_LOCK = threading.Lock()
# Set when the call that this thread works for is cancelled.
_CANCELLED: ContextVar[threading.Event | None] = ContextVar("cancelled", default=None)
_POLL_SECONDS = 0.1


class DocumentError(Exception):
    """User-safe document error containing no document content."""


def resolve_document(path: str) -> Path:
    """Resolve a PDF path against DEEPSEEK_VISION_ROOT with symlink containment."""
    resolved = resolve_path(path)
    if not resolved.is_file():
        raise DocumentError("Document path must be a regular file.")
    if resolved.suffix.lower() != ".pdf":
        raise DocumentError("Document must have a .pdf suffix.")
    return resolved


def resolve_path(path: str) -> Path:
    """Resolve the path of an existing file or folder of any kind inside DEEPSEEK_VISION_ROOT.

    Reads ``DEEPSEEK_VISION_ROOT`` at call time. Escapes via ``..``, absolute
    paths, or symlinks raise ``DocumentError`` with a uniform message that does
    not reveal whether an outside-root file exists.
    """
    root_env = os.environ.get(ROOT_ENV_VAR)
    if not root_env or "\x00" in root_env:
        raise DocumentError(f"{ROOT_ENV_VAR} is not configured.")

    try:
        root_resolved = Path(root_env).resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise DocumentError(f"{ROOT_ENV_VAR} is not an accessible directory.") from exc

    if not root_resolved.is_dir():
        raise DocumentError(f"{ROOT_ENV_VAR} must be a directory.")

    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise DocumentError("Invalid document path.")

    raw = Path(path)
    candidate = raw if raw.is_absolute() else (root_resolved / raw)

    try:
        # As text first: following "<outside>/x/.." would tell whether x is a link.
        resolved = Path(os.path.normpath(candidate)).resolve(strict=False)
    except (OSError, ValueError, RuntimeError) as exc:  # RuntimeError: a link to itself, before Python 3.13
        raise DocumentError("Document path could not be resolved.") from exc

    # Check containment before existence, file type, or suffix to avoid an
    # existence oracle for paths outside the allowed root.
    if not resolved.is_relative_to(root_resolved):
        raise DocumentError(f"Document path must resolve inside {ROOT_ENV_VAR}.")

    try:
        resolved.stat()
    except OSError as exc:
        raise DocumentError("Document file does not exist or is not accessible.") from exc

    return resolved


def parse_pages(spec: str | None, page_count: int) -> list[int]:
    """Parse a 1-based page spec like ``'1-3,7'`` into sorted unique page numbers.

    ``None`` selects all pages. Bounds are validated before expanding ranges so
    malicious inputs such as ``'1-999999999'`` cannot exhaust memory.
    """
    if not isinstance(page_count, int) or isinstance(page_count, bool) or page_count < 0:
        raise DocumentError("Invalid document page count.")

    if spec is None:
        return list(range(1, page_count + 1))

    if not isinstance(spec, str):
        raise DocumentError("Page specification must be a string or None.")

    stripped = spec.strip()
    if not stripped:
        raise DocumentError("Page specification cannot be empty.")

    selected: set[int] = set()
    for raw_part in stripped.split(","):
        part = raw_part.strip()
        if not part:
            raise DocumentError("Malformed page specification.")

        if _SINGLE_PAGE_RE.fullmatch(part) is not None:
            num = int(part)
            if num < 1 or num > page_count:
                raise DocumentError(
                    f"Page {num} is out of range (document has {page_count} pages)."
                )
            selected.add(num)
            continue

        range_match = _PAGE_RANGE_RE.fullmatch(part)
        if range_match is not None:
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            if start > end:
                raise DocumentError(f"Invalid page range {part!r}: start exceeds end.")
            if start < 1 or end > page_count:
                raise DocumentError(
                    f"Page range {part!r} is out of range (document has {page_count} pages)."
                )
            selected.update(range(start, end + 1))
            continue

        raise DocumentError(f"Malformed page specification token: {part!r}.")

    return sorted(selected)


def page_ranges(pages: list[int]) -> str:
    """The page numbers as the pages argument takes them, such as "1-3,7"."""
    known = set(pages)
    starts = [page for page in pages if page - 1 not in known]
    ends = [page for page in pages if page + 1 not in known]
    return ",".join(str(start) if start == end else f"{start}-{end}" for start, end in zip(starts, ends, strict=True))


def _open_pdf(path: Path) -> pdfium.PdfDocument:
    """Open a PDF with PDFium."""
    pdf_path = Path(path)
    if not pdf_path.is_file():
        raise DocumentError("PDF file does not exist or is not a regular file.")

    try:
        document = pdfium.PdfDocument(pdf_path)
    except pdfium.PdfiumError as exc:
        msg = str(exc).lower()
        if "password" in msg:
            raise DocumentError("PDF is password-protected and cannot be opened.") from None
        raise DocumentError("PDF is corrupt or cannot be opened.") from None
    except (OSError, ValueError):
        raise DocumentError("PDF could not be read.") from None
    with contextlib.suppress(pdfium.PdfiumError):  # the pages can be read without their form fields
        document.init_forms()  # before any page is loaded, or the fields are not drawn
    return document


def _file_version(path: Path) -> tuple[int, ...] | None:
    """What changes when a file is replaced or rewritten; None if it cannot be read."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


def _bound_scale(
    width_pts: float,
    height_pts: float,
    scale: float,
    *,
    max_dim: int,
    max_pixels: int,
) -> float:
    if width_pts <= 0 or height_pts <= 0:
        raise DocumentError("PDF page has invalid dimensions.")

    w_px = width_pts * scale
    h_px = height_pts * scale
    if w_px > max_dim or h_px > max_dim:
        scale *= min(max_dim / w_px, max_dim / h_px)
        w_px = width_pts * scale
        h_px = height_pts * scale

    pixels = w_px * h_px
    if pixels > max_pixels:
        # Leave a tiny margin so integer rounding in PDFium never exceeds max_pixels.
        scale *= math.sqrt((max_pixels * 0.995) / pixels)

    return max(scale, 1.0 / max(width_pts, height_pts))


async def run_in_thread(function: Callable[..., Any], *arguments: Any) -> Any:
    """``asyncio.to_thread``, except that cancelling the call also ends its child process or its wait for one."""
    import asyncio  # only here, because it would delay the start of every child process

    cancelled = threading.Event()
    token = _CANCELLED.set(cancelled)
    try:
        return await asyncio.to_thread(function, *arguments)
    finally:
        cancelled.set()
        _CANCELLED.reset(token)


@contextlib.contextmanager
def _turn(cancelled: threading.Event) -> Iterator[None]:
    """Wait for the lock, and hold it."""
    while not _PDFIUM_LOCK.acquire(timeout=_POLL_SECONDS):
        if cancelled.is_set():
            raise DocumentError(_STOPPED)
    try:
        if cancelled.is_set():
            raise DocumentError(_STOPPED)
        yield
    finally:
        _PDFIUM_LOCK.release()


def _output(child: subprocess.Popen[bytes], seconds: float, cancelled: threading.Event) -> bytes:
    """What the child writes until it ends."""
    end = time.monotonic() + seconds
    while True:
        if cancelled.is_set():
            raise DocumentError(_STOPPED)
        try:
            return child.communicate(timeout=min(_POLL_SECONDS, max(0, end - time.monotonic())))[0]
        except subprocess.TimeoutExpired:
            if time.monotonic() >= end:
                raise


def _run(operation: str, path: Path, *arguments: Any) -> tuple[Any, bytes]:
    """Run ``_<operation>`` in a child process and return its result, or raise ``DocumentError``."""
    return run_child(_CHILD, "PDF", "Try fewer pages, a lower dpi or a smaller PDF.", operation, path, *arguments)


def run_child(
    command: list[str], kind: str, advice: str, operation: str, path: Path, *arguments: Any
) -> tuple[Any, bytes]:
    """Run one operation of ``child_main`` in a new process with the limits on time and memory."""
    failed = f"The {kind} could not be processed."
    request = json.dumps([operation, MAX_SECONDS, MAX_MEMORY, str(path), *arguments])
    environment = {name: value for name, value in os.environ.items() if name != "DEEPSEEK_API_KEY"}
    cancelled = _CANCELLED.get() or threading.Event()
    output = b""
    with _turn(cancelled):
        try:
            with subprocess.Popen(
                [*command, request],
                stdin=subprocess.DEVNULL,  # never the MCP protocol stream
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # may quote the document
                env=environment,
            ) as child:
                try:
                    output = _output(child, MAX_SECONDS + _GRACE_SECONDS, cancelled)
                finally:
                    child.kill()  # does nothing if it has ended
            status = child.returncode
        except subprocess.TimeoutExpired:
            status = _TIME_EXIT
        except OSError:
            raise DocumentError(failed) from None

    advice = f"and was stopped. {advice}"
    if status == _TIME_EXIT:
        raise DocumentError(f"The {kind} took longer than {MAX_SECONDS} seconds to process {advice}")
    if status == _MEMORY_EXIT:
        raise DocumentError(f"The {kind} needed more than {MAX_MEMORY / 2**30:g} GB of memory {advice}")
    if status != 0:
        raise DocumentError(failed)
    # The child read an untrusted file, so its answer is only parsed as JSON and checked, never unpickled.
    header, _, data = output.partition(b"\n")
    try:
        answer = json.loads(header)
        if "error" in answer:
            raise DocumentError(str(answer["error"]))
        return answer["result"], data
    except (ValueError, LookupError, TypeError, RecursionError):
        raise DocumentError(failed) from None


def _peak_memory() -> int:
    """Peak resident memory of this process in bytes; 0 if the platform cannot tell."""
    try:
        # Linux passes the parent's peak on in ru_maxrss, but not in VmHWM.
        with open("/proc/self/status", encoding="ascii", errors="replace") as status:
            return next(int(line.split()[1]) * 1024 for line in status if line.startswith("VmHWM:"))
    except (OSError, StopIteration):
        pass
    if resource is None:
        return 0
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)


def _watch(seconds: float, memory: int) -> None:
    """End this process at the first limit. PDFium releases the GIL, so this also runs during a stuck call."""
    end = time.monotonic() + seconds
    while True:
        if _peak_memory() > memory:
            os._exit(_MEMORY_EXIT)
        if time.monotonic() > end:
            os._exit(_TIME_EXIT)
        time.sleep(0.02)


def child_main(operations: dict[str, Callable[..., tuple[Any, bytes]]]) -> None:
    """Answer the request of ``run_child`` on standard output, then end this process."""
    operation, seconds, memory, path, *arguments = json.loads(sys.argv[1])
    threading.Thread(target=_watch, args=(seconds, memory), daemon=True).start()
    data = b""
    try:
        result, data = operations[operation](Path(path), *arguments)
        answer = {"result": result}
    except DocumentError as error:
        answer = {"error": str(error)}
    sys.stdout.buffer.write(json.dumps(answer).encode() + b"\n" + data)
    sys.stdout.buffer.flush()
    os._exit(0)  # the limits would not cover the interpreter's shutdown


def extract_pages(path: Path, pages: str | None = None) -> tuple[int, dict[int, str], list[str]]:
    """Extract text for selected pages.

    Returns ``(total_page_count, {page_number: text}, warnings)``. Scanned or
    whitespace-only pages return ``""``. More than ``MAX_PAGE_CHARS`` on one
    page or ``MAX_TEXT_CHARS`` in total raise ``DocumentError``.
    """
    result, _ = _run("extract_pages", path, pages, MAX_TEXT_CHARS, MAX_PAGE_CHARS)
    try:
        total, texts, warnings = result
        extracted = {int(number): text for number, text in texts.items()}
        if isinstance(total, int) and all(isinstance(text, str) for text in [*extracted.values(), *warnings]):
            return total, extracted, warnings
    except (ValueError, TypeError, AttributeError):
        pass
    raise DocumentError(_FAILED)


def _extract_pages(
    path: Path, pages: str | None, max_chars: int = MAX_TEXT_CHARS, max_page_chars: int = MAX_PAGE_CHARS
) -> tuple[tuple[int, dict[int, str], list[str]], bytes]:
    version = _file_version(path)

    def check_unchanged() -> None:
        if _file_version(path) != version:
            raise DocumentError("The PDF changed while it was being read. Try again.")

    doc = _open_pdf(path)
    try:
        total = len(doc)
        selected = parse_pages(pages, total)
        extracted: dict[int, str] = {}
        added, marked = [], []
        chars = 0
        interval = max(_REOPEN_PAGES, len(selected) // 100)  # opening a very long document is slow
        for index, num in enumerate(selected):
            # PDFium builds the whole form again each time, so a document with a form is reopened only to save memory.
            if index and index % interval == 0 and (not doc.formenv or _peak_memory() > MAX_MEMORY // 4):
                doc.close()
                check_unchanged()
                doc = _open_pdf(path)
            pdf_page = doc[num - 1]
            try:
                text = _page_text(pdf_page)
                annotated, has_marks = _annotations(doc, pdf_page)
                if has_marks:
                    marked.append(num)
                # Only in memory: this puts form values and text boxes behind the page's own text.
                if annotated and pdfium_c.FPDFPage_Flatten(pdf_page, pdfium_c.FLAT_NORMALDISPLAY):
                    pdf_page.close()
                    pdf_page = doc[num - 1]
                    complete = _page_text(pdf_page)
                    if complete.split() != text.split():
                        added.append(num)
                        text = complete
            finally:
                pdf_page.close()
            extracted[num] = "" if not text.strip() else text
            if len(extracted[num]) > max_page_chars:
                raise DocumentError(
                    f"Page {num} holds more than {max_page_chars:,} characters of text, which is the limit for one "
                    "page. Leave it out with the pages argument if the tool has one, or remove it from the PDF."
                )
            chars += len(extracted[num])
            if chars > max_chars:
                raise DocumentError(
                    f"The PDF holds more than {max_chars:,} characters of text, which is the limit. "
                    "Select fewer pages if the tool has a pages argument, or split the PDF."
                )
        check_unchanged()
        warnings = []
        if added:
            warnings.append(
                f"Page(s) {page_ranges(added)}: filled form fields or text added to the PDF stand at the end of the "
                "page's text, away from their labels. Check them with render_page_zoom."
            )
        if marked:
            warnings.append(
                f"Page(s) {page_ranges(marked)} have marks that the text does not show, such as strike-outs, ticked "
                "boxes, notes, stamps or signatures. Struck-out text is read like any other. "
                "Look at these pages with render_page_zoom."
            )
        return (total, extracted, warnings), b""
    except DocumentError:
        raise
    except pdfium.PdfiumError:
        raise DocumentError("Failed to extract text from PDF.") from None
    finally:
        doc.close()


def _page_text(page: pdfium.PdfPage) -> str:
    textpage = page.get_textpage()
    try:
        return _PDFIUM_HYPHEN_RE.sub("-\r\n", textpage.get_text_range())
    finally:
        textpage.close()


def _annotations(document: pdfium.PdfDocument, page: pdfium.PdfPage) -> tuple[bool, bool]:
    """Whether the page has annotations that may add text, and whether it has marks that text cannot show."""
    annotated = marked = False
    for index in range(pdfium_c.FPDFPage_GetAnnotCount(page)):
        annotation = pdfium_c.FPDFPage_GetAnnot(page, index)
        if not annotation:
            continue
        kind = pdfium_c.FPDFAnnot_GetSubtype(annotation)
        flags = pdfium_c.FPDFAnnot_GetFlags(annotation)
        if flags & _HIDDEN:
            # FPDFPage_Flatten knows only this flag, and would show what a screen does not.
            pdfium_c.FPDFAnnot_SetFlags(annotation, flags | pdfium_c.FPDF_ANNOT_FLAG_HIDDEN)
        elif kind not in (pdfium_c.FPDF_ANNOT_LINK, pdfium_c.FPDF_ANNOT_POPUP):
            annotated = True
            marked = marked or kind in _MARKS or (
                kind == pdfium_c.FPDF_ANNOT_WIDGET and _is_ticked_or_signed(document, annotation)
            )
        pdfium_c.FPDFPage_CloseAnnot(annotation)
    return annotated, marked


def _is_ticked_or_signed(document: pdfium.PdfDocument, widget: pdfium_c.FPDF_ANNOTATION) -> bool:
    if not document.formenv:
        return False
    kind = pdfium_c.FPDFAnnot_GetFormFieldType(document.formenv, widget)
    if kind == pdfium_c.FPDF_FORMFIELD_SIGNATURE:
        # The value may belong to a parent field, which PDFium does not show; then any signature of the file counts.
        return bool(
            pdfium_c.FPDFAnnot_HasKey(widget, b"V")
            or (pdfium_c.FPDFAnnot_HasKey(widget, b"Parent") and pdfium_c.FPDF_GetSignatureCount(document) > 0)
        )
    return kind in (pdfium_c.FPDF_FORMFIELD_CHECKBOX, pdfium_c.FPDF_FORMFIELD_RADIOBUTTON) and bool(
        pdfium_c.FPDFAnnot_IsChecked(document.formenv, widget)
    )


def render_contact_sheet(path: Path, pages: str | None = None) -> tuple[bytes, list[int]]:
    """Render a labelled PNG thumbnail grid of up to 20 selected pages."""
    shown, png = _run("contact_sheet", path, pages)
    if not isinstance(shown, list) or not png.startswith(_PNG_SIGNATURE):
        raise DocumentError(_FAILED)
    return png, shown


def _contact_sheet(path: Path, pages: str | None) -> tuple[list[int], bytes]:
    thumbnails: list[tuple[int, Image.Image]] = []

    doc = _open_pdf(path)
    try:
        total = len(doc)
        selected = parse_pages(pages, total)
        if not selected:
            raise DocumentError("Document has no pages to render.")
        if len(selected) > MAX_CONTACT_SHEET_PAGES:
            raise DocumentError(
                f"Contact sheet supports at most {MAX_CONTACT_SHEET_PAGES} pages "
                f"(requested {len(selected)}); select pages explicitly with 'pages'."
            )

        for num in selected:
            pdf_page = doc[num - 1]
            try:
                w_pts, h_pts = pdf_page.get_size()
                if w_pts <= 0 or h_pts <= 0:
                    raise DocumentError("PDF page has invalid dimensions.")
                scale = min(_THUMB_MAX_W / w_pts, _THUMB_MAX_H / h_pts)
                scale = _bound_scale(
                    w_pts,
                    h_pts,
                    scale,
                    max_dim=max(_THUMB_MAX_W, _THUMB_MAX_H),
                    max_pixels=_THUMB_MAX_W * _THUMB_MAX_H,
                )
                thumb = pdf_page.render(scale=scale).to_pil()
                if thumb.width > _THUMB_MAX_W or thumb.height > _THUMB_MAX_H:
                    thumb.thumbnail((_THUMB_MAX_W, _THUMB_MAX_H))
            finally:
                pdf_page.close()
            thumbnails.append((num, thumb))
    except DocumentError:
        raise
    except pdfium.PdfiumError:
        raise DocumentError("Failed to render PDF contact sheet.") from None
    finally:
        doc.close()

    cols = min(len(thumbnails), _GRID_MAX_COLS)
    rows = math.ceil(len(thumbnails) / cols)
    cell_w = _THUMB_MAX_W + 2 * _CELL_PAD
    cell_h = _THUMB_MAX_H + _LABEL_HEIGHT + 2 * _CELL_PAD
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), color=(242, 242, 242))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=16)

    for idx, (page_num, thumb) in enumerate(thumbnails):
        col = idx % cols
        row = idx // cols
        cell_x = col * cell_w
        cell_y = row * cell_h

        label = f"Page {page_num}"
        draw.text((cell_x + _CELL_PAD, cell_y + 8), label, fill=(20, 20, 20), font=font)

        img_x = cell_x + _CELL_PAD + (_THUMB_MAX_W - thumb.width) // 2
        img_y = cell_y + _LABEL_HEIGHT + _CELL_PAD + (_THUMB_MAX_H - thumb.height) // 2
        sheet.paste(thumb, (img_x, img_y))
        draw.rectangle(
            [img_x - 1, img_y - 1, img_x + thumb.width, img_y + thumb.height],
            outline=(150, 150, 150),
            width=1,
        )

    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    return [num for num, _ in thumbnails], buf.getvalue()


def render_page(path: Path, page: int, dpi: int = 200) -> bytes:
    """Render a single 1-based page to PNG bytes at 72-400 DPI with bounded pixels."""
    if not isinstance(dpi, int) or isinstance(dpi, bool) or not (MIN_DPI <= dpi <= MAX_DPI):
        raise DocumentError(f"DPI must be an integer between {MIN_DPI} and {MAX_DPI}.")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise DocumentError("Page number must be a positive integer.")

    _, png = _run("page", path, page, dpi)
    if not png.startswith(_PNG_SIGNATURE):
        raise DocumentError(_FAILED)
    return png


def _page(path: Path, page: int, dpi: int) -> tuple[None, bytes]:
    doc = _open_pdf(path)
    try:
        total = len(doc)
        if page > total:
            raise DocumentError(
                f"Page {page} is out of range (document has {total} pages)."
            )
        pdf_page = doc[page - 1]
        try:
            w_pts, h_pts = pdf_page.get_size()
            scale = _bound_scale(
                w_pts,
                h_pts,
                dpi / 72.0,
                max_dim=MAX_RENDER_DIM,
                max_pixels=MAX_RENDER_PIXELS,
            )
            pil_image = pdf_page.render(scale=scale).to_pil()
        finally:
            pdf_page.close()
    except DocumentError:
        raise
    except pdfium.PdfiumError:
        raise DocumentError("Failed to render PDF page.") from None
    finally:
        doc.close()

    buf = io.BytesIO()
    pil_image.save(buf, format="PNG")
    return None, buf.getvalue()


if __name__ == "__main__":
    child_main({"extract_pages": _extract_pages, "contact_sheet": _contact_sheet, "page": _page})
