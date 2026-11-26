"""Private filesystem safety, hashing, and atomic staging helpers for storage."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any


class StorageError(ValueError):
    """Raised when a cross-seam paper folder fails integrity or safety checks."""


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def json_bytes(payload: Any) -> bytes:
    """Serialize a JSON-compatible object deterministically as UTF-8 bytes."""
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def safe_paper_dirname(arxiv_id: str) -> str:
    """Convert a bare arXiv ID into a single-segment safe directory name."""
    if not arxiv_id or ".." in arxiv_id or "\\" in arxiv_id:
        raise StorageError(f"Unsafe arXiv identifier for directory name: {arxiv_id!r}")
    name = arxiv_id.replace("/", "_")
    if name in {".", ".."} or "/" in name:
        raise StorageError(f"Unsafe arXiv identifier for directory name: {arxiv_id!r}")
    return name


def check_safe_relative_posix(
    rel: str, *, required_prefix: str | None = None
) -> PurePosixPath:
    """Validate a relative POSIX path with no traversal segments."""
    if not rel or "\\" in rel or rel.startswith("/"):
        raise StorageError(f"Unsafe relative path: {rel!r}")
    pure = PurePosixPath(rel)
    if pure.is_absolute() or not pure.parts:
        raise StorageError(f"Unsafe relative path: {rel!r}")
    if any(part in {"", ".", ".."} for part in pure.parts):
        raise StorageError(f"Path traversal is forbidden: {rel!r}")
    if required_prefix is not None and (
        len(pure.parts) < 2 or pure.parts[0] != required_prefix
    ):
        raise StorageError(f"Relative path {rel!r} must live under {required_prefix}/.")
    return pure


def reject_tree_symlinks(folder: Path) -> None:
    """Reject a symlinked folder or any symlink inside the folder tree."""
    if folder.is_symlink():
        raise StorageError(f"Symbolic link is forbidden: {folder}")
    if not folder.is_dir():
        raise StorageError(f"Expected a directory: {folder}")
    for root, dirs, files in os.walk(folder, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            entry = root_path / name
            if entry.is_symlink():
                raise StorageError(f"Symbolic link is forbidden: {entry}")


def read_checked_bytes(path: Path, expected_sha256: str, label: str) -> bytes:
    """Read a regular non-symlink file and verify its SHA-256 digest."""
    if path.is_symlink():
        raise StorageError(f"Symbolic link is forbidden: {path}")
    if not path.is_file():
        raise StorageError(f"Missing required file ({label}): {path.name}")
    data = path.read_bytes()
    if sha256_hex(data) != expected_sha256:
        raise StorageError(f"File digest mismatch ({label}): {path.name}")
    return data


def atomic_publish_dir(folder: Path, populate: Callable[[Path], None]) -> None:
    """Populate a sibling staging directory and atomically rename it into place."""
    if folder.is_symlink():
        raise StorageError(f"Target path is a symbolic link: {folder}")
    if folder.exists():
        raise StorageError(
            f"Delivery directory already exists; move it aside to replace: {folder}"
        )
    parent = folder.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise StorageError(f"Parent directory is a symbolic link: {parent}")

    staging = parent / f"{folder.name}.staging"
    if staging.exists() or staging.is_symlink():
        raise StorageError(f"Staging directory already exists: {staging}")
    staging.mkdir(parents=False, exist_ok=False)
    try:
        populate(staging)
        os.replace(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
