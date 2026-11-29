"""Unified PDF admission checks and image signature verification."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

MAX_PDF_BYTES = 200 * 1024 * 1024
MAX_PDF_PAGES = 600


class PdfValidationError(ValueError):
    """Raised when a PDF violates format, size, encryption, or page-count limits."""


def validate_pdf_bytes(payload: bytes) -> int:
    """Validate PDF bytes against unified limits and return the physical page count."""
    if not payload or not payload.startswith(b"%PDF-"):
        raise PdfValidationError("Expected a valid PDF header (%PDF-).")
    if len(payload) > MAX_PDF_BYTES:
        raise PdfValidationError(
            f"PDF size {len(payload)} exceeds the {MAX_PDF_BYTES}-byte limit."
        )
    try:
        reader = PdfReader(BytesIO(payload), strict=True)
        if reader.is_encrypted:
            raise PdfValidationError("Encrypted PDFs are not supported.")
        count = len(reader.pages)
    except PdfValidationError:
        raise
    except Exception as exc:
        raise PdfValidationError(f"Unreadable PDF: {exc}") from exc
    if not 1 <= count <= MAX_PDF_PAGES:
        raise PdfValidationError(
            f"PDF page count {count} is outside the supported range 1..{MAX_PDF_PAGES}."
        )
    return count


def read_validated_pdf_file(path: Path) -> tuple[bytes, int]:
    """Bounded-read a local regular PDF file and validate it without modifying it."""
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise PdfValidationError(
            f"PDF path does not exist or is not a regular file: {target}"
        )
    with target.open("rb") as stream:
        payload = stream.read(MAX_PDF_BYTES + 1)
    if len(payload) > MAX_PDF_BYTES:
        raise PdfValidationError(
            f"PDF file exceeds the {MAX_PDF_BYTES}-byte size limit: {target}"
        )
    return payload, validate_pdf_bytes(payload)


def image_media_type(content: bytes) -> str:
    """Identify supported image formats from raw magic bytes."""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Unsupported image format; expected PNG, JPEG, GIF, or WebP.")
