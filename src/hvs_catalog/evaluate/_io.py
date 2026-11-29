"""Strict local JSON and content fingerprints."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator


def _integer(value):
    if type(value) is not int:
        raise ValueError("Expected an integer format version.")
    return value


FormatVersion = Annotated[Literal[1], BeforeValidator(_integer)]


def safe_path(path):
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError(f"Symbolic links are forbidden: {part}")
    return path


def has_disk_name(path, expected):
    """Check an actual directory entry even on a case-insensitive filesystem."""
    return any(
        entry.name == expected and not entry.is_symlink() and entry.samefile(path)
        for entry in path.parent.iterdir()
    )


def read_bytes(path):
    path = safe_path(path)
    if not path.is_file():
        raise ValueError(f"Expected a regular file: {path}")
    return path.read_bytes()


def parse(data):
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(token):
        raise ValueError(f"Invalid JSON number: {token}")

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid)


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def output_directory(output):
    """Publish complete reports together and serialize competing publishers."""
    target = safe_path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"Output directory already exists: {target}")
    with tempfile.TemporaryDirectory(prefix=".scoring-", dir=target.parent) as temp:
        stage = Path(temp)
        yield stage
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if safe_path(target).exists():
                raise FileExistsError(f"Output directory already exists: {target}")
            os.rename(stage, target)
        finally:
            os.close(fd)
