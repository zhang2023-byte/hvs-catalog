"""Private filesystem, hashing, locking, and image magic helpers for extract."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

LOCK_WAIT_POLL_SECONDS = 0.05

try:  # pragma: no cover - platform-specific import
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # pragma: no cover - platform-specific import
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return lowercase hex SHA-256 of UTF-8 encoded text."""
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(value: Any) -> str:
    """Serialize JSON deterministically without extraneous whitespace."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_json(value: Any) -> str:
    """Return SHA-256 of canonical JSON encoding."""
    return sha256_text(canonical_json(value))


def detect_image_media_type(data: bytes) -> str | None:
    """Detect supported raster image MIME type from file signature bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def lock_file(fd: int) -> None:
    """Block until an exclusive advisory lock is acquired on fd."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    elif msvcrt is not None:  # pragma: no cover - Windows
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(LOCK_WAIT_POLL_SECONDS)
    else:  # pragma: no cover - unreachable
        raise RuntimeError("No file-locking backend is available on this platform.")


def try_lock_file(fd: int) -> bool:
    """Attempt a non-blocking exclusive advisory lock on fd."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    if msvcrt is not None:  # pragma: no cover - Windows
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    raise RuntimeError(
        "No file-locking backend is available on this platform."
    )  # pragma: no cover


def unlock_file(fd: int) -> None:
    """Release an advisory lock held on fd."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write bytes to a unique sibling temp file, fsync, and atomically replace path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, indent: int | None = 2) -> None:
    """Serialize data deterministically as UTF-8 JSON and atomically replace path."""
    text = json.dumps(
        data, ensure_ascii=False, sort_keys=True, indent=indent, allow_nan=False
    )
    if indent is not None:
        text += "\n"
    atomic_write_bytes(path, text.encode("utf-8"))
