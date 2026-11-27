"""PreparedPaper (prepare -> extract) folder contract and safe I/O."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError

from ..science import (
    ARXIV_ID_PATTERN,
    ARXIV_VERSION_PATTERN,
    SHA256_PATTERN,
    NonEmptyText,
    ScientificModel,
)
from ._fs import (
    StorageError,
    atomic_publish_dir,
    check_safe_relative_posix,
    json_bytes,
    read_checked_bytes,
    reject_tree_symlinks,
    safe_paper_dirname,
    sha256_hex,
)

PREPARED_FORMAT_VERSION = 1

_PDF_FILE = "paper.pdf"
_METADATA_FILE = "metadata.json"
_PREPARED_FILE = "prepared.json"
_MINERU_FILE = "mineru.zip"
_IMAGES_DIR = "images"
_ALLOWED_TOP_ENTRIES = frozenset(
    {_PDF_FILE, _METADATA_FILE, _PREPARED_FILE, _MINERU_FILE, _IMAGES_DIR}
)
_BLOCK_ID_PATTERN = r"^p[1-9][0-9]*-b[0-9]+$"


class PreparedMetadata(ScientificModel):
    """Identity and provenance of the fixed PDF in a PreparedPaper folder."""

    arxiv_id: str = Field(pattern=ARXIV_ID_PATTERN)
    arxiv_version: str = Field(pattern=ARXIV_VERSION_PATTERN)
    title: NonEmptyText
    authors: list[NonEmptyText]
    pdf_sha256: str = Field(pattern=SHA256_PATTERN)
    origin: dict[str, Any]


class PreparedImage(ScientificModel):
    """One extracted image or table figure belonging to a source block."""

    path: NonEmptyText
    sha256: str = Field(pattern=SHA256_PATTERN)
    media_type: NonEmptyText


class PreparedBlock(ScientificModel):
    """One indexed block on a PDF page with optional text and associated images."""

    page: int = Field(ge=1)
    block_id: str = Field(pattern=_BLOCK_ID_PATTERN)
    block_type: NonEmptyText
    text: str = ""
    images: list[PreparedImage] = Field(default_factory=list)


class PreparedDocument(ScientificModel):
    """Mapped text and image index (`prepared.json`, format version 1)."""

    format_version: Literal[1] = PREPARED_FORMAT_VERSION
    arxiv_id: str = Field(pattern=ARXIV_ID_PATTERN)
    arxiv_version: str = Field(pattern=ARXIV_VERSION_PATTERN)
    pdf_sha256: str = Field(pattern=SHA256_PATTERN)
    parser: dict[str, Any] = Field(default_factory=dict)
    preparation_issues: list[NonEmptyText] = Field(default_factory=list)
    blocks: list[PreparedBlock]


@dataclass(frozen=True)
class LoadedPreparedPaper:
    """Verified PreparedPaper handle with pure data accessors."""

    folder: Path
    metadata: PreparedMetadata
    document: PreparedDocument
    has_mineru_zip: bool

    def text_blocks(self) -> dict[str, str]:
        """Return the {T:pX-bY: text} map for quote auditing."""
        return {
            f"T:{block.block_id}": block.text
            for block in self.document.blocks
            if block.text
        }

    def read_image(self, image: PreparedImage) -> bytes:
        """Safely read and verify one image file from this prepared paper."""
        rel = check_safe_relative_posix(image.path, required_prefix=_IMAGES_DIR)
        return read_checked_bytes(
            self.folder / rel, image.sha256, f"image {image.path}"
        )


def prepared_paper_dir(root: Path, arxiv_id: str) -> Path:
    """Compute the per-paper folder path under a prepared-papers root."""
    return Path(root) / safe_paper_dirname(arxiv_id)


def _validate_prepared_invariants(
    metadata: PreparedMetadata, document: PreparedDocument
) -> list[PreparedImage]:
    if (
        metadata.arxiv_id != document.arxiv_id
        or metadata.arxiv_version != document.arxiv_version
        or metadata.pdf_sha256 != document.pdf_sha256
    ):
        raise StorageError(
            "PreparedPaper metadata.json and prepared.json disagree on paper identity or PDF digest."
        )

    seen_blocks: set[str] = set()
    has_text = False
    images: list[PreparedImage] = []
    seen_image_paths: set[str] = set()
    for block in document.blocks:
        if block.block_id in seen_blocks:
            raise StorageError(f"Duplicate block_id in prepared.json: {block.block_id}")
        seen_blocks.add(block.block_id)
        if block.text:
            has_text = True
        for img in block.images:
            check_safe_relative_posix(img.path, required_prefix=_IMAGES_DIR)
            if img.path in seen_image_paths:
                raise StorageError(f"Duplicate image path in prepared.json: {img.path}")
            seen_image_paths.add(img.path)
            images.append(img)

    if not has_text and not images:
        raise StorageError(
            "PreparedPaper must contain at least one readable text block or image."
        )
    return images


def write_prepared_paper(
    folder: Path,
    *,
    pdf_bytes: bytes,
    metadata: PreparedMetadata,
    document: PreparedDocument,
    images: Mapping[str, bytes],
    mineru_zip: bytes | None = None,
) -> LoadedPreparedPaper:
    """Validate and atomically write a self-contained PreparedPaper folder."""
    if not pdf_bytes:
        raise StorageError("paper.pdf cannot be empty.")
    if sha256_hex(pdf_bytes) != metadata.pdf_sha256:
        raise StorageError("paper.pdf digest does not match metadata.pdf_sha256.")

    expected_images = _validate_prepared_invariants(metadata, document)
    expected_paths = {img.path for img in expected_images}
    provided_paths = set(images.keys())
    if provided_paths != expected_paths:
        raise StorageError(
            "Provided image bytes do not match the image paths listed in prepared.json."
        )
    for img in expected_images:
        if sha256_hex(images[img.path]) != img.sha256:
            raise StorageError(f"Image bytes digest mismatch for {img.path}.")

    meta_bytes = json_bytes(metadata.model_dump(mode="json"))
    doc_bytes = json_bytes(document.model_dump(mode="json"))
    target = Path(folder)

    def _populate(staging: Path) -> None:
        (staging / _PDF_FILE).write_bytes(pdf_bytes)
        (staging / _METADATA_FILE).write_bytes(meta_bytes)
        (staging / _PREPARED_FILE).write_bytes(doc_bytes)
        if mineru_zip is not None:
            (staging / _MINERU_FILE).write_bytes(mineru_zip)
        for img in expected_images:
            dest = staging / check_safe_relative_posix(
                img.path, required_prefix=_IMAGES_DIR
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(images[img.path])

    atomic_publish_dir(target, _populate)
    return LoadedPreparedPaper(
        folder=target,
        metadata=metadata,
        document=document,
        has_mineru_zip=mineru_zip is not None,
    )


def read_prepared_paper(folder: Path) -> LoadedPreparedPaper:
    """Read and fully verify a PreparedPaper folder from disk."""
    target = Path(folder)
    reject_tree_symlinks(target)

    entries = {entry.name for entry in target.iterdir()}
    unexpected = sorted(entries - _ALLOWED_TOP_ENTRIES)
    if unexpected:
        raise StorageError(
            f"Unexpected entries in PreparedPaper directory: {', '.join(unexpected)}"
        )

    for required in (_PDF_FILE, _METADATA_FILE, _PREPARED_FILE):
        if required not in entries:
            raise StorageError(f"Missing required file in PreparedPaper: {required}")
        if not (target / required).is_file():
            raise StorageError(f"Expected a regular file in PreparedPaper: {required}")

    if _MINERU_FILE in entries and not (target / _MINERU_FILE).is_file():
        raise StorageError(f"Expected a regular file for {_MINERU_FILE}.")
    if _IMAGES_DIR in entries and not (target / _IMAGES_DIR).is_dir():
        raise StorageError(f"Expected a directory for {_IMAGES_DIR}.")

    try:
        metadata = PreparedMetadata.model_validate_json(
            (target / _METADATA_FILE).read_bytes()
        )
        document = PreparedDocument.model_validate_json(
            (target / _PREPARED_FILE).read_bytes()
        )
    except ValidationError as exc:
        raise StorageError(f"Invalid PreparedPaper JSON: {exc}") from exc

    expected_images = _validate_prepared_invariants(metadata, document)
    read_checked_bytes(target / _PDF_FILE, metadata.pdf_sha256, _PDF_FILE)

    for img in expected_images:
        rel = check_safe_relative_posix(img.path, required_prefix=_IMAGES_DIR)
        read_checked_bytes(target / rel, img.sha256, f"image {img.path}")

    return LoadedPreparedPaper(
        folder=target,
        metadata=metadata,
        document=document,
        has_mineru_zip=(target / _MINERU_FILE).is_file(),
    )
