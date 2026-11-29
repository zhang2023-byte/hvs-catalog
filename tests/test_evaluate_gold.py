import hashlib
import json
import os
import subprocess
import sys

import pytest
from _evaluate import make_gold, star
from pypdf import PdfWriter

from hvs_catalog.evaluate import (
    check_gold,
    compare_gold,
    inspect_save,
    read_gold,
    save_gold,
)


def test_checked_pdf(tmp_path):
    folder = tmp_path / "candidate"
    make_gold(folder)
    assert check_gold(folder).ready


def test_publish_checked_bytes(tmp_path):
    source = tmp_path / "draft"
    make_gold(source)
    data = tmp_path / "repo/data"
    data.mkdir(parents=True)
    target = data / "2401.00001"
    sha = inspect_save(source, target, expected_old=None)["annotation_sha256"]
    save_gold(source, target, expected_old=None, expected_new=sha)
    assert read_gold(target)["annotation_sha256"] == sha
    assert (target / "annotation.json").read_bytes() == (
        source / "annotation.json"
    ).read_bytes()


@pytest.mark.parametrize(
    "bad",
    [
        "rules",
        "old-rules",
        "digest",
        "header",
        "truncated",
        "encrypted",
        "missing",
        "zero-pages",
        "malformed",
        "annotation-link",
        "pdf-link",
        "ancestor-link",
        "duplicate-key",
        "NaN",
        "Infinity",
        "-Infinity",
        "identifier-page",
        "type-page",
        "value-page",
        "unknown",
        "null",
        "format",
        "quantity",
    ],
)
def test_gold_check_rejects_invalid_bytes(tmp_path, bad):
    folder = tmp_path / "draft"
    doc = make_gold(folder, stars=[star(["A"], [{"value": "8"}])])
    source = folder / "annotation.json"
    pdf = folder / "paper.pdf"
    meta = doc["metadata"]
    obj = doc["stars"][0]
    if bad == "rules":
        meta["rules"]["sha256"] = "0" * 64
    elif bad == "old-rules":
        meta["rules"]["version"] = "0.6.1"
    elif bad == "digest":
        meta["material"]["sha256"] = "0" * 64
    elif bad == "unknown":
        meta["flag"] = True
    elif bad == "null":
        obj["quantities"][0]["values"][0]["unit"] = None
    elif bad == "format":
        del meta["format"]
    elif bad == "quantity":
        obj["quantities"] *= 2
    elif bad.endswith("-page"):
        item = {
            "identifier-page": obj["identifiers"][0],
            "type-page": obj["contribution_type"],
            "value-page": obj["quantities"][0]["values"][0],
        }[bad]
        item["evidence"] = [{"location": "Table", "page": 2}]
    elif bad in {"header", "truncated", "encrypted", "zero-pages", "malformed"}:
        if bad in {"encrypted", "zero-pages"}:
            writer = PdfWriter()
            if bad == "encrypted":
                writer.add_blank_page(40, 40)
                writer.encrypt("secret")
            writer.write(pdf)
        else:
            pdf.write_bytes(
                {
                    "truncated": pdf.read_bytes()[:-8],
                    "header": b"bad\n%%EOF",
                    "malformed": b"%PDF-1.7\n%%EOF",
                }[bad]
            )
        meta["material"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    elif bad == "missing":
        pdf.unlink()
    source.write_text(json.dumps(doc))
    if bad in {"duplicate-key", "NaN", "Infinity", "-Infinity"}:
        source.write_text(
            '{"notes":'
            + ("[]" if bad == "duplicate-key" else bad)
            + ","
            + source.read_text()[1:]
        )
    if bad.endswith("-link"):
        linked = {"annotation-link": source, "pdf-link": pdf, "ancestor-link": folder}[
            bad
        ]
        dest = linked.with_name("original")
        linked.rename(dest)
        linked.symlink_to(dest)
    report = check_gold(folder)
    assert not report.ready and report.errors


def test_compare_ambiguous_and_all_scientific_content(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    make_gold(
        a,
        stars=[
            star(["A"]),
            star(["B"]),
            star(["C"]),
            star(["D"], [{"value": "1", "condition": "old"}]),
        ],
    )
    doc = make_gold(
        b,
        stars=[
            star(["A", "B"]),
            star(["Z"]),
            star(["D"], [{"value": "1", "condition": "new"}], location="Table 2"),
        ],
    )
    doc["notes"] = ["changed"]
    (b / "annotation.json").write_text(json.dumps(doc))
    result = compare_gold(a, b)
    assert result["matches"] == [{"before": 3, "after": 2}]
    assert result["unmatched_before"] == [0, 1, 2] and result["unmatched_after"] == [
        0,
        1,
    ]
    value = next(c for c in result["changes"] if c["path"].endswith(".distance"))
    assert value["after"][0]["condition"] == "new"
    assert value["after"][0]["evidence"] == [{"location": "Table 2", "page": 1}]
    assert (
        result["after_annotation_sha256"]
        == hashlib.sha256((b / "annotation.json").read_bytes()).hexdigest()
    )
    doc["metadata"]["arxiv_id"] = "2401.99999"
    (b / "annotation.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        compare_gold(a, b)


@pytest.mark.integration
@pytest.mark.parametrize(
    "point", ["after_stage_annotation", "before_publish", "after_publish"]
)
def test_process_exit_and_retry(tmp_path, point):
    folder = tmp_path / "draft"
    doc = make_gold(folder, arxiv_id="astro-ph/0501234")
    target = tmp_path / "repo" / "data" / "astro-ph_0501234"
    target.parent.mkdir(parents=True)
    old = inspect_save(folder, target)["annotation_sha256"]
    save_gold(folder, target, expected_new=old)
    doc["notes"] = ["revised"]
    (folder / "annotation.json").write_text(json.dumps(doc))
    new = inspect_save(folder, target, expected_old=old)["annotation_sha256"]
    code = """import os, sys
from hvs_catalog.evaluate import save_gold
source,target,old,new,point=sys.argv[1:]
save_gold(source,target,expected_old=old,expected_new=new,fault_hooks={point:lambda:os._exit(43)})
"""
    child = subprocess.run(
        [sys.executable, "-c", code, str(folder), str(target), old, new, point],
        check=False,
        env={**os.environ, "PYTHONPATH": "src"},
    )
    assert child.returncode == 43
    current = read_gold(target)["annotation_sha256"]
    assert current == (new if point == "after_publish" else old)
    save_gold(folder, target, expected_new=new, expected_old=current)
    assert not list((tmp_path / "repo/.work/gold-save").iterdir())
    assert check_gold(target).ready


def test_lock_guards_and_fixed_pdf(tmp_path):
    import fcntl

    folder = tmp_path / "draft"
    doc = make_gold(folder)
    target = tmp_path / "repo/data/2401.00001"
    target.parent.mkdir(parents=True)
    sha = inspect_save(folder, target)["annotation_sha256"]
    fd = os.open(target.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for call in (
            lambda: read_gold(target),
            lambda: inspect_save(folder, target),
            lambda: save_gold(folder, target, expected_new=sha),
        ):
            with pytest.raises(BlockingIOError):
                call()
    finally:
        os.close(fd)
    with pytest.raises(ValueError, match="expected_new"):
        save_gold(folder, target, expected_new="0" * 64)
    save_gold(folder, target, expected_new=sha)
    with pytest.raises(ValueError, match="expected_old"):
        inspect_save(folder, target, expected_old="0" * 64)
    pdf = folder / "paper.pdf"
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    doc["metadata"]["material"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    (folder / "annotation.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="fixed PDF"):
        inspect_save(folder, target, expected_old=sha)


@pytest.mark.integration
@pytest.mark.parametrize(
    "point", ["after_stage_annotation", "before_publish", "after_publish"]
)
def test_initial_publish_crash_keeps_directory_atomic(tmp_path, point):
    source = tmp_path / "draft"
    make_gold(source)
    target = tmp_path / "repo/data/2401.00001"
    target.parent.mkdir(parents=True)
    sha = inspect_save(source, target)["annotation_sha256"]
    script = """import os,sys
from hvs_catalog.evaluate import save_gold
save_gold(sys.argv[1],sys.argv[2],expected_new=sys.argv[3],fault_hooks={sys.argv[4]:lambda:os._exit(47)})
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(source), str(target), sha, point],
        check=False,
        env={**os.environ, "PYTHONPATH": "src"},
    )
    assert result.returncode == 47
    assert target.exists() == (point == "after_publish")
    if target.exists():
        assert {p.name for p in target.iterdir()} == {"paper.pdf", "annotation.json"}
        assert check_gold(target).ready
    unknown = tmp_path / "repo/.work/gold-save/stage-user"
    unknown.mkdir()
    (unknown / "notes").write_text("keep")
    save_gold(
        source,
        target,
        expected_old=read_gold(target)["annotation_sha256"],
        expected_new=sha,
    )
    assert list(unknown.parent.iterdir()) == [unknown]


@pytest.mark.integration
def test_competing_process_cannot_publish_same_old_revision(tmp_path):
    from threading import Event, Thread

    folder = tmp_path / "draft"
    doc = make_gold(folder)
    target = tmp_path / "repo/data/2401.00001"
    target.parent.mkdir(parents=True)
    old = inspect_save(folder, target)["annotation_sha256"]
    save_gold(folder, target, expected_new=old)
    doc["notes"] = ["first revision"]
    (folder / "annotation.json").write_text(json.dumps(doc))
    new = inspect_save(folder, target, expected_old=old)["annotation_sha256"]
    entered, release = Event(), Event()

    def hold_lock():
        entered.set()
        assert release.wait(15)

    writer = Thread(
        target=save_gold,
        args=(folder, target),
        kwargs={
            "expected_old": old,
            "expected_new": new,
            "fault_hooks": {"before_publish": hold_lock},
        },
    )
    writer.start()
    try:
        assert entered.wait(15)
        script = """import sys
from hvs_catalog.evaluate import save_gold
try:
    save_gold(sys.argv[1],sys.argv[2],expected_old=sys.argv[3],expected_new=sys.argv[4])
except BlockingIOError:
    sys.exit(46)
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(folder), str(target), old, new],
            check=False,
            env={**os.environ, "PYTHONPATH": "src"},
        )
        assert child.returncode == 46
    finally:
        release.set()
        writer.join(15)
    assert read_gold(target)["annotation_sha256"] == new
    with pytest.raises(ValueError, match="expected_old"):
        save_gold(folder, target, expected_old=old, expected_new=new)


def test_staging_exception_immediately_cleans_up(tmp_path):
    source = tmp_path / "draft"
    make_gold(source)
    target = tmp_path / "repo/data/2401.00001"
    target.parent.mkdir(parents=True)
    sha = inspect_save(source, target)["annotation_sha256"]

    def fail():
        raise OSError("Synthetic staging failure")

    with pytest.raises(OSError, match="staging failure"):
        save_gold(
            source,
            target,
            expected_new=sha,
            fault_hooks={"after_stage_annotation": fail},
        )
    assert not target.exists()
    assert not list((tmp_path / "repo/.work/gold-save").iterdir())


def test_published_directory_has_exact_name_and_layout(tmp_path):
    target = tmp_path / "data/2401.00001"
    make_gold(target)
    (target / "backup").write_text("unrecognized")
    assert not check_gold(target).ready
    (target / "backup").unlink()
    renamed = target.with_name("another-paper")
    target.rename(renamed)
    assert not check_gold(renamed).ready


def test_published_layout_checked_through_aliases(tmp_path):
    target = tmp_path / "data/astro-ph_0501234"
    make_gold(target, arxiv_id="astro-ph/0501234")
    (target / "backup").write_text("unexpected")
    assert not check_gold(target / ".." / target.name).ready
    alias = tmp_path / "DATA" / target.name
    if alias.exists():
        assert not check_gold(alias).ready
    (target / "backup").unlink()
    wrong = target.with_name("ASTRO-PH_0501234")
    target.rename(wrong)
    assert not check_gold(wrong).ready
    if target.exists():
        assert not check_gold(target).ready
