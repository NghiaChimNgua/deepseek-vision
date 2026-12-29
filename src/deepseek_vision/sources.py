"""Find and identify documents: files and folders under the document root, URLs, and IDs of sources found before."""

import asyncio
import atexit
import hashlib
import os
import re
import secrets
import shutil
import tempfile
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatch
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from .documents import Document, pdf_document, read_document, short_name
from .pdf import ROOT_ENV_VAR, DocumentError, extract_pages, resolve_document, resolve_path, run_in_thread

SCHEMA_VERSION = 1
MAX_DEPTH = 5
MAX_PAGES = 100
MAX_TIMEOUT = 300
# Downloads are kept until the server ends or this is full; then the oldest go first.
MAX_STORE_BYTES = 500 * 2**20
MAX_STORED_SOURCES = 5_000
MAX_HASH_BYTES = 200 * 2**20
MAX_FOLDER_ENTRIES = 10_000

_SUFFIXES = {
    ".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx", ".html": "html", ".htm": "html", ".xhtml": "html",
    ".csv": "csv", ".tsv": "csv", ".md": "md", ".markdown": "md", ".txt": "txt",
}  # fmt: skip
_OFFICE = "application/vnd.openxmlformats-officedocument."
_MIME_TYPES = {
    "application/pdf": "pdf",
    f"{_OFFICE}wordprocessingml.document": "docx",
    f"{_OFFICE}spreadsheetml.sheet": "xlsx",
    f"{_OFFICE}presentationml.presentation": "pptx",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/csv": "csv",
    "text/tab-separated-values": "csv",
    "text/markdown": "md",
    "text/plain": "txt",
}
FORMATS = tuple(dict.fromkeys(_SUFFIXES.values()))
_SUPPORTED = "Supported formats: " + ", ".join(FORMATS) + "."
_ZIP_MAIN_PARTS = {b"word/document.xml": "docx", b"xl/workbook.xml": "xlsx", b"ppt/presentation.xml": "pptx"}
_NUMBERED_MAIN_PART = re.compile(rb"word/document\d+\.xml")  # as Word for the web writes it
# PDFium accepts these four bytes at any offset up to 1,024.
_PDF_MARK_WINDOW = 1024 + 4
_LEGACY = {".doc", ".xls", ".ppt"}
_MACROS = {".docm", ".xlsm", ".pptm"}

_ID = re.compile(r"src_[0-9a-f]{12}")
_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*)://", re.IGNORECASE)


class Source(NamedTuple):
    """One entry of the source inventory."""

    id: str
    type: str  # "local_file", "web_page" or "web_document"
    format: str | None
    origin: str  # the original URL, or the path relative to the document root
    final_url: str | None  # after redirects
    filename: str
    mime_type: str | None
    size: int | None
    sha256: str | None  # None if it was not fetched, or is larger than MAX_HASH_BYTES
    retrieved_at: str | None
    parent_id: str | None
    depth: int
    status: str  # "ready", "discovered" (a link that was not fetched) or "failed"
    warnings: list[str] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {name: value for name, value in self._asdict().items() if value is not None}

    def provenance(self) -> dict[str, Any]:
        names = ("id", "type", "origin", "final_url", "format", "sha256", "retrieved_at")
        return {name: value for name, value in self.to_dict().items() if name in names}


class _Unsupported(DocumentError):
    pass


_lock = threading.RLock()
# By ID, oldest first: the path (None for local files), the source, and what identifies its content.
_known: dict[str, tuple[Path | None, Source, str | None]] = {}
_store: Path | None = None


async def open_document(
    path: str,
    pages: str | None = None,
    resolve_pdf: Callable[[str], Path] = resolve_document,
    extract_pdf: Callable[..., tuple[int, dict[int, str], list[str]]] = extract_pages,
) -> tuple[Source, Document]:
    """Resolve a path, source ID or URL, and read it."""
    file, source = await resolve(path, resolve_pdf)

    def read() -> Document:
        try:
            if source.format == "pdf":
                document = pdf_document(*extract_pdf(file, pages))
            else:
                document = read_document(file, source.format, pages)
        except DocumentError:
            if source.sha256 and not file.exists():
                raise DocumentError("The file of this source is gone. Crawl or discover it again.") from None
            raise
        # The path was resolved before; now it may lead through a link.
        if source.sha256 != _digest(file) or os.path.realpath(file) != str(file):
            raise DocumentError("The document changed while it was being read. Try again.")
        return document

    document = await run_in_thread(read)
    warnings = [*(source.warnings or []), *document.warnings]
    if source.type == "web_page" and not any(part.text for part in document.parts.values()):
        warnings.append(
            "The page has no text. If it needs JavaScript, call discover_sources with render_js true and use that ID."
        )
    return source, document._replace(warnings=warnings)


async def resolve(path: str, resolve_pdf: Callable[[str], Path] = resolve_document) -> tuple[Path, Source]:
    """The file of a path under the document root, of a source ID, or of an http(s) URL, which is fetched."""
    if _is_url(path):
        found, _ = await _crawl(path)
        source = next((source for source in found if source.depth == 0), None)
        if source is None:
            raise DocumentError("The URL could not be fetched.")
        path = source.id
    return await asyncio.to_thread(_resolve_local, path, resolve_pdf)


def _resolve_local(path: str, resolve_pdf: Callable[[str], Path]) -> tuple[Path, Source]:
    if not isinstance(path, str) or not _ID.fullmatch(path):
        return _describe(path, resolve_pdf)
    with _lock:
        file, source, content = _known.get(path, (None, None, None))
    if source is None:
        raise DocumentError("Unknown or expired source ID. Call discover_sources again, or pass the path or URL.")
    if source.status == "failed":
        raise DocumentError(f"This source could not be read: {source.error}")
    if source.status == "discovered":
        raise DocumentError("This link was found but not fetched. Pass its URL (origin) instead of the source ID.")
    try:
        if file is None:
            file = resolve_path(source.origin)  # again, because a link may point elsewhere now
        unchanged = file.is_file() and content is not None and _content_key(file) == content
    except (OSError, DocumentError):
        unchanged = False
    if not unchanged:
        raise DocumentError("The file of this source ID is gone or has changed. Crawl or discover it again.")
    return file, source


async def discover(
    source: str,
    *,
    max_depth: int = 0,
    max_pages: int = 10,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    formats: list[str] | None = None,
    timeout: float = 60,
    **web_options: Any,
) -> dict[str, Any]:
    """The inventory of a website, a folder or a single document."""
    if not 0 <= max_depth <= MAX_DEPTH:
        raise DocumentError(f"max_depth must be between 0 and {MAX_DEPTH}.")
    if not 1 <= max_pages <= MAX_PAGES:
        raise DocumentError(f"max_pages must be between 1 and {MAX_PAGES}.")
    if not 1 <= timeout <= MAX_TIMEOUT:
        raise DocumentError(f"timeout must be between 1 and {MAX_TIMEOUT} seconds.")
    if unknown := set(formats or ()) - set(FORMATS):
        raise DocumentError(f"Unknown format: {', '.join(sorted(unknown))}. {_SUPPORTED}")
    limits = {
        "max_depth": max_depth,
        "max_pages": max_pages,
        "include": include,
        "exclude": exclude,
        "formats": formats,
    }
    if _is_url(source):
        found, warnings = await _crawl(source, **limits, timeout=timeout, **web_options)
    else:
        found, warnings = await asyncio.to_thread(_discover_local, source, **limits)
    statuses = Counter(item.status for item in found)
    return {
        "schema_version": SCHEMA_VERSION,
        "sources": [item.to_dict() for item in found],
        "summary": {
            "total": len(found),
            **{status: statuses[status] for status in ("ready", "discovered", "failed")},
            "formats": dict(Counter(item.format for item in found if item.status == "ready")),
        },
        "warnings": warnings,
    }


def _is_url(path: str) -> bool:
    scheme = _SCHEME.match(path.strip()) if isinstance(path, str) else None
    if scheme and scheme[1].lower() not in ("http", "https"):
        raise DocumentError("Only http and https URLs are supported. Pass a local file as a path.")
    return scheme is not None


# --- local files ------------------------------------------------------------


def _describe(path: str, resolve_pdf: Callable[[str], Path] = resolve_document, depth: int = 0) -> tuple[Path, Source]:
    """Identify one local file."""
    if isinstance(path, str) and path.strip().lower().endswith(".pdf"):
        file, format = resolve_pdf(path), "pdf"  # PDFium tells whether it really is one
    else:
        file = resolve_path(path)
        if not file.is_file():
            raise DocumentError("Document path must be a regular file. To list a folder, use discover_sources.")
        format = _detect(file, file.name)
    try:
        size = file.stat().st_size
    except OSError:
        size = None  # reading it gives the error
    digest, content, origin = _digest(file), _content_key(file), _relative(file)
    source = Source(
        id=_make_id(origin, content),
        type="local_file",
        format=format,
        origin=origin,
        final_url=None,
        filename=short_name(file.name),
        mime_type=None,
        size=size,
        sha256=digest,
        retrieved_at=None,
        parent_id=None,
        depth=depth,
        status="ready",
    )
    source = _remember(None, source, content)
    _evict({source.id})
    return file, source


def _inspect(path: str, depth: int = 0) -> Source:
    """Like ``_describe``, but also checks that a .pdf file is a PDF, because nothing opens it during discovery."""
    file, source = _describe(path, depth=depth)
    _detect(file, file.name)
    return source


def _relative(file: Path) -> str:
    try:
        return file.relative_to(Path(os.environ[ROOT_ENV_VAR]).resolve()).as_posix()
    except (KeyError, OSError, ValueError):
        return file.name


def _matches(name: str, patterns: list[str]) -> bool:
    """Whether a relative path fits a pattern. "*/reports/*" also finds a folder at the top."""
    name = unicodedata.normalize("NFC", name)  # macOS may store accents apart from their letters
    normalized = [unicodedata.normalize("NFC", pattern) for pattern in patterns]
    return any(
        fnmatch(name, pattern) or (pattern.startswith(("*/", "**/")) and fnmatch(f"/{name}", pattern))
        for pattern in normalized
    )


def _discover_local(
    path: str,
    max_depth: int,
    max_pages: int,
    include: list[str] | None,
    exclude: list[str] | None,
    formats: list[str] | None,
) -> tuple[list[Source], list[str]]:
    if isinstance(path, str) and _ID.fullmatch(path):
        return [_resolve_local(path, resolve_document)[1]], []
    top = resolve_path(path)
    if not top.is_dir():
        return [_inspect(path)], []

    found: list[Source] = []
    unsupported: Counter[str] = Counter()
    seen = unlisted = closed = unreadable = 0
    folders = [(top, 0)]
    while folders and seen < MAX_FOLDER_ENTRIES:
        folder, depth = folders.pop(0)
        try:
            entries = sorted(islice(folder.iterdir(), MAX_FOLDER_ENTRIES + 1))
        except OSError:
            unreadable += 1
            continue
        for entry in entries:
            seen += 1
            if seen > MAX_FOLDER_ENTRIES:
                break
            if entry.name.startswith((".", "~$")):
                continue
            try:
                is_folder, _ = entry.is_dir(), entry.lstat()
            except OSError:
                unreadable += 1
                continue
            if is_folder:
                if not entry.is_symlink():  # a link may leave the root, or form a loop
                    if depth < max_depth:
                        folders.append((entry, depth + 1))
                    else:
                        closed += 1
                continue
            name = _relative(entry)
            if include and not _matches(name, include):
                continue
            if exclude and _matches(name, exclude):
                continue
            try:
                file = resolve_path(str(entry))
            except DocumentError:
                continue  # a link that leaves the root
            if formats and _SUFFIXES.get(file.suffix.lower()) not in formats:
                continue
            if len(found) == max_pages:
                unlisted += 1
                continue
            try:
                found.append(_inspect(str(file), depth))
            except _Unsupported:
                unsupported[entry.suffix.lower() or "no suffix"] += 1
            except DocumentError as error:
                found.append(_remember(None, _failed(name, entry.name, "local_file", depth, str(error)), None))

    warnings = []
    if unsupported:
        kinds = ", ".join(f"{suffix}: {count}" for suffix, count in unsupported.most_common(10))
        warnings.append(f"Skipped {unsupported.total()} files of unsupported formats ({kinds}).")
    if unlisted:
        warnings.append(f"{unlisted} more files were not checked. Raise max_pages or name a smaller folder.")
    if unreadable:
        warnings.append(f"{unreadable} files or folders could not be opened.")
    if closed:
        warnings.append(f"{closed} subfolders were not searched. Raise max_depth to include them.")
    if seen > MAX_FOLDER_ENTRIES or folders:
        warnings.append(f"The search stopped after {MAX_FOLDER_ENTRIES:,} files and folders. Name a smaller folder.")
    return found, warnings


# --- the web ----------------------------------------------------------------


async def _crawl(url: str, **options: Any) -> tuple[list[Source], list[str]]:
    """Fetch a URL and what it leads to, and keep the files in the store."""
    from .crawler import crawl

    folder = Path(tempfile.mkdtemp(dir=_store_folder()))
    try:
        answer = await crawl(url.strip(), folder, **options)
        return await asyncio.to_thread(_keep, answer["items"], folder), answer["warnings"]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _store_folder() -> Path:
    global _store
    with _lock:
        # The system may remove old temporary folders while a server runs for days.
        if _store is None or not _store.is_dir():
            _store = Path(tempfile.mkdtemp(prefix="deepseek-vision-")).resolve()  # only this user can open it
            atexit.register(remove_store)
        return _store


def remove_store() -> None:
    if _store:
        shutil.rmtree(_store, ignore_errors=True)


def _keep(items: list[dict[str, Any]], folder: Path) -> list[Source]:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    found = []
    ids: dict[str, str] = {}  # by URL
    for item in items:
        url, final_url = item["url"], item.get("final_url")
        kind = "web_page" if item["kind"] == "page" else "web_document"
        name = _url_filename(item.get("filename") or final_url or url)
        parent = ids.get(item.get("parent_url") or "")
        file = None
        if item["status"] == "ready":
            file = folder / Path(item["file"]).name
            try:
                format = "html" if kind == "web_page" else _detect(file, name, item.get("mime_type"))
            except DocumentError as error:
                item = item | {"status": "failed", "error": str(error)}
        if item["status"] == "failed":
            source = _failed(url, name, kind, item["depth"], item.get("error") or "It could not be fetched.")
            source = source._replace(final_url=final_url, mime_type=item.get("mime_type"), parent_id=parent)
            source = _remember(None, source, None)
        else:
            digest = _digest(file) if file else None
            source = Source(
                id=_make_id(url, digest),
                type=kind,
                format=format if file else _SUFFIXES.get(Path(name).suffix.lower()),
                origin=url,
                final_url=final_url,
                filename=name,
                mime_type=item.get("mime_type"),
                size=file.stat().st_size if file else None,
                sha256=digest,
                retrieved_at=now if file else None,
                parent_id=parent,
                depth=item["depth"],
                status=item["status"],
                warnings=item.get("warnings") or None,
            )
            source = _remember(file, source, digest)
        ids.setdefault(url, source.id)
        ids.setdefault(final_url or url, source.id)
        found.append(source)
    _evict({source.id for source in found})
    return found


def _url_filename(url: str) -> str:
    """A name to show; files in the store have names of our own."""
    parts = urlsplit(url)
    name = unquote(parts.path.rstrip("/").rpartition("/")[2]) or parts.hostname or "page"
    return short_name(re.sub(r"[\x00-\x1f\x7f/\\]", "_", name)[-200:])


# --- shared -----------------------------------------------------------------


def _failed(origin: str, name: str, kind: str, depth: int, error: str) -> Source:
    return Source(
        id=_make_id(origin, "failed"),
        type=kind,
        format=None,
        origin=origin,
        final_url=None,
        filename=short_name(name),
        mime_type=None,
        size=None,
        sha256=None,
        retrieved_at=None,
        parent_id=None,
        depth=depth,
        status="failed",
        error=error,
    )


def _make_id(origin: str, content: str | None) -> str:
    return "src_" + hashlib.sha256(f"{origin}\n{content}".encode(errors="surrogatepass")).hexdigest()[:12]


def _digest(file: Path) -> str | None:
    try:
        with open(file, "rb") as data:
            if os.fstat(data.fileno()).st_size > MAX_HASH_BYTES:
                return None
            return hashlib.file_digest(data, "sha256").hexdigest()
    except OSError:
        return None


def _content_key(file: Path) -> str | None:
    """The digest, or size and time of a file too large for that; None if it cannot be read."""
    try:
        status = file.stat()
    except OSError:
        return None
    return _digest(file) if status.st_size <= MAX_HASH_BYTES else f"{status.st_size} {status.st_mtime_ns}"


def _remember(file: Path | None, source: Source, content: str | None) -> Source:
    """Make the ID usable, and move a download into the store. The caller calls ``_evict`` afterwards."""
    with _lock:
        while (known := _known.get(source.id)) and (known[1].origin, known[2]) != (source.origin, content):
            source = source._replace(id="src_" + secrets.token_hex(6))  # the ID of another source is never reused
        if file:
            file = file.rename(_store_folder() / source.id)
        _known.pop(source.id, None)
        _known[source.id] = file, source, content
        return source


def _evict(keep: set[str]) -> None:
    """Forget the oldest sources while there are too many, except those of the call that is running."""
    with _lock:
        stored = sum(entry.size or 0 for path, entry, _ in _known.values() if path)
        for id, (path, entry, _) in list(_known.items()):
            too_many = len(_known) > MAX_STORED_SOURCES
            if stored <= MAX_STORE_BYTES and not too_many:
                break
            if id in keep or (path is None and not too_many):
                continue
            del _known[id]
            if path:
                stored -= entry.size or 0
                path.unlink(missing_ok=True)


def _detect(file: Path, name: str, mime_type: str | None = None) -> str:
    """The format of a file, from its content first. A name or MIME type that says something else is an error."""
    suffix = Path(name).suffix.lower()
    named = _SUFFIXES.get(suffix)
    declared = _MIME_TYPES.get((mime_type or "").partition(";")[0].strip().lower())
    if suffix in _MACROS:
        raise DocumentError(f"{suffix} files may contain macros and are not read. Save it without macros first.")
    try:
        with open(file, "rb") as data:
            head = data.read(_PDF_MARK_WINDOW)
            data.seek(max(0, os.fstat(data.fileno()).st_size - 2**20))
            tail = data.read(2**20)
    except OSError:
        raise DocumentError("Document file does not exist or is not accessible.") from None

    if b"%PDF" in head and "pdf" in (named, declared):
        return "pdf"
    if head.startswith(b"\xd0\xcf\x11\xe0") or suffix in _LEGACY:
        raise DocumentError(
            "This is a password-protected or old Office file (.doc, .xls, .ppt). "
            "Save it without a password as .docx, .xlsx or .pptx first."
        )
    found = None
    if head.lstrip().startswith(b"%PDF-"):
        found = "pdf"
    elif head.startswith(b"PK\x03\x04"):
        # The list of members is at the end, after any Office file that is embedded in this one.
        tail = _NUMBERED_MAIN_PART.sub(b"word/document.xml", tail)
        last = max(_ZIP_MAIN_PARTS, key=tail.rfind)
        found = _ZIP_MAIN_PARTS[last] if last in tail else None
    expected = named or declared
    if found:
        if expected not in (None, found):
            raise DocumentError(f"The document is labelled as {expected}, but its content is {found}.")
        return found

    if declared == "html":
        expected = "html"  # such as a page that shows a file
    binary = b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff"))
    if expected is None:
        raise _Unsupported(f"This format is not supported. {_SUPPORTED} Images are not read, and there is no OCR.")
    if binary or expected in ("pdf", "docx", "xlsx", "pptx"):
        raise DocumentError(f"The document is labelled as {expected}, but its content is something else.")
    return expected
