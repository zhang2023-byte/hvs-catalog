"""Publish verified Gold bytes under a nonblocking lock on the data directory."""

import fcntl
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from hvs_catalog.storage import safe_paper_dirname

from ._io import digest, has_disk_name, safe_path
from .gold import checked


@contextmanager
def _locked(target):
    path = safe_path(target)
    if (
        ".." in path.parts
        or path.parent.name != "data"
        or not path.parent.is_dir()
        or not has_disk_name(path.parent, "data")
    ):
        raise ValueError("Expected a direct child of an existing data directory.")
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield path
    finally:
        os.close(fd)


def _current(target):
    if not target.exists():
        return None
    if not target.is_dir():
        raise ValueError("Expected a published Gold directory.")
    doc, raw, _ = checked(target)
    return digest(raw), doc.metadata.material.sha256


def read_gold(target):
    """Read the verified published annotation digest, or None for an absent target."""
    with _locked(target) as path:
        current = _current(path)
        return {"annotation_sha256": current[0] if current else None}


def _inspect(source, target, expected_old):
    doc, raw, pdf = checked(source)
    if target.name != safe_paper_dirname(doc.metadata.arxiv_id):
        raise ValueError("Candidate identity differs from Gold directory.")
    current = _current(target)
    old = current[0] if current else None
    if old != expected_old:
        raise ValueError("Current annotation differs from expected_old.")
    if current and current[1] != doc.metadata.material.sha256:
        raise ValueError("A revision cannot replace the fixed PDF.")
    return {"annotation_sha256": digest(raw), "expected_old": old}, raw, pdf


def inspect_save(source, target, *, expected_old=None):
    """Validate a candidate and bind its exact bytes to the observed target version."""
    with _locked(target) as path:
        report, _, _ = _inspect(source, path, expected_old)
        return report


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _clean_stages(work):
    # An abrupt process exit releases the lock but can leave a private stage.
    for stale in work.glob("stage-*"):
        if stale.is_symlink() or not stale.is_dir():
            continue
        marker = stale / ".owner"
        if (
            marker.is_symlink()
            or not marker.is_file()
            or marker.read_bytes() != b"hvs.gold-save.v1"
        ):
            continue
        if {entry.name for entry in stale.iterdir()} <= {".owner", "paper"}:
            payload = stale / "paper"
            if payload.is_symlink() or (
                payload.exists()
                and (
                    not payload.is_dir()
                    or any(
                        item.is_symlink()
                        or not item.is_file()
                        or item.name not in {"annotation.json", "paper.pdf"}
                        for item in payload.iterdir()
                    )
                )
            ):
                continue
            shutil.rmtree(stale)


def save_gold(source, target, *, expected_new, expected_old=None, fault_hooks=None):
    """Publish only the inspected candidate against its expected predecessor."""
    hooks = fault_hooks or {}
    with _locked(target) as path:
        report, raw, pdf = _inspect(source, path, expected_old)
        if expected_new != report["annotation_sha256"]:
            raise ValueError("Candidate differs from expected_new.")
        work = safe_path(path.parent.parent / ".work" / "gold-save")
        work.mkdir(parents=True, exist_ok=True)
        _clean_stages(work)
        if expected_new == expected_old:
            return report
        with tempfile.TemporaryDirectory(prefix="stage-", dir=work) as temp:
            (Path(temp) / ".owner").write_bytes(b"hvs.gold-save.v1")
            stage = Path(temp) / "paper"
            stage.mkdir()
            for name, data in (("annotation.json", raw), ("paper.pdf", pdf)):
                with (stage / name).open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                if name == "annotation.json" and "after_stage_annotation" in hooks:
                    hooks["after_stage_annotation"]()
            staged, _, _ = _inspect(stage, path, expected_old)
            if staged != report:
                raise ValueError("Staged annotation differs from inspected bytes.")
            _sync_dir(stage)
            if "before_publish" in hooks:
                hooks["before_publish"]()
            if expected_old is None:
                os.rename(stage, path)
            else:
                os.replace(stage / "annotation.json", path / "annotation.json")
            _sync_dir(path)
            _sync_dir(path.parent)
            if "after_publish" in hooks:
                hooks["after_publish"]()
        return report
