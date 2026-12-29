"""Programmatic document and hostile-input fixtures for parser tests (no binary files in repo)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

# Realistic multilingual Unicode text: Vietnamese (precomposed + combining accents) and emoji (incl. ZWJ).
UNICODE_VIETNAMESE = "Tổng doanh thu quý 1: 1.250.000 VNĐ — Công ty Cổ phần Ánh Dương"
UNICODE_COMBINING = "Cafe\u0301 & pho\u031b\u0309 (e\u0302\u0301 + a\u0306\u0300)"
UNICODE_EMOJI = "Status: ✅ 🚀 📊 Family: 👨‍👩‍👧‍👦 🇻🇳"
UNICODE_SAMPLE = f"{UNICODE_VIETNAMESE} | {UNICODE_COMBINING} | {UNICODE_EMOJI}"

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def make_txt(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_md(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_csv(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def make_html(path: Path, html_text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(html_text.encode(encoding))
    return path


def make_fake_pdf_bytes() -> bytes:
    return b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def make_ole2_legacy(path: Path, kind: str = "doc") -> Path:
    """Create a minimal OLE2-header binary blob mimicking legacy .doc/.xls/.ppt."""
    marker = {
        "doc": "WordDocument",
        "xls": "Workbook",
        "ppt": "PowerPoint Document",
    }.get(kind, "Workbook")
    data = OLE2_MAGIC + b"\x00" * 504 + marker.encode("utf-16-le") + b"\x00" * 256
    path.write_bytes(data)
    return path


def make_encrypted_ooxml(path: Path) -> Path:
    """Create a minimal OLE2-wrapped MS-OFFCRYPTO encrypted Office container."""
    data = (
        OLE2_MAGIC
        + b"\x00" * 504
        + "EncryptionInfo".encode("utf-16-le")
        + b"\x00" * 64
        + "EncryptedPackage".encode("utf-16-le")
        + b"\x00" * 256
    )
    path.write_bytes(data)
    return path


def make_zip_bomb(path: Path, uncompressed_mb: int = 320, inner_name: str = "word/document.xml") -> Path:
    """Create a small compressed zip whose inner member inflates past MAX_ZIP_UNCOMPRESSED_BYTES."""
    chunk = b"A" * (1024 * 1024)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        with zf.open(inner_name, "w") as out:
            for _ in range(uncompressed_mb):
                out.write(chunk)
    return path


def make_high_ratio_zip(path: Path, size_mb: int = 20, inner_name: str = "word/document.xml") -> Path:
    """Create a zip under the 300 MB uncompressed cap but with extreme compression ratio (>500:1)."""
    payload = b"0" * (size_mb * 1024 * 1024)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(inner_name, payload)
    return path


def make_too_many_members_zip(path: Path, count: int = 5005) -> Path:
    """Create a zip exceeding MAX_ZIP_MEMBERS."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for i in range(count):
            zf.writestr(f"m/{i}.xml", b"<a/>")
    return path


def inject_xml_in_zip(src: Path, dst: Path, member: str, replacement: bytes) -> Path:
    """Copy an OOXML zip to dst, replacing one member's bytes."""
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = replacement if item.filename == member else zin.read(item.filename)
            zout.writestr(item, data)
    return dst


def make_truncated_copy(src: Path, dst: Path, fraction: float = 0.4) -> Path:
    """Write only the first fraction of bytes of src to dst."""
    raw = src.read_bytes()
    dst.write_bytes(raw[: max(1, int(len(raw) * fraction))])
    return dst


def make_tiny_png_bytes() -> bytes:
    """Return a valid 1x1 PNG in memory without external files."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (1, 1), color=(255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()
