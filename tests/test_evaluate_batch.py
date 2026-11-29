import csv
import hashlib
import json
from pathlib import Path

import pytest
from _evaluate import make_gold, manifest, paper, star

from hvs_catalog.evaluate import compare_reports, replay, score_manifest


def test_missing_paper_replays_without_sources(tmp_path):
    data = make_gold(tmp_path / "gold")
    manifest = {
        "format": "hvs.scoring-manifest",
        "format_version": 1,
        "papers": [{"arxiv_id": data["metadata"]["arxiv_id"], "gold": "gold"}],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    output = tmp_path / "scores"
    report = score_manifest(path, output)
    assert report["micro"]["l0"]["completion_counts"] == {"missing": 1}
    assert report["micro"]["l2"]["f1"] is None
    assert not report["papers"][0]["correct_empty"]
    assert len(report["plan"]["quantities"]) == 11
    (tmp_path / "gold").rename(tmp_path / "removed")
    assert replay(output / "scoring-inputs.json") == report


def test_all_delivery_states_and_duplicate_pool(tmp_path):
    v = [{"value": "8"}]
    ref = [star(["A", "Alias"], v * 2), star(["B"], v)]
    pred = [
        star(names, v, prediction=True)
        for names in (["A"], ["A"], ["A"], ["A", "B"], ["C"])
    ]
    mismatch = {
        "result_path": "/stars/0/identifiers/0/evidence/0",
        "location": "T:p1-b0",
        "quote": "printed",
        "reason": "unknown",
    }
    pred[0] = star(["A"], v, prediction=True, quote="printed")
    entries = [paper(tmp_path, ref, pred, completion="partial", mismatches=[mismatch])]
    for i, completion in enumerate(("failed", "missing", "complete"), 2):
        entries.append(
            paper(
                tmp_path,
                [] if completion == "complete" else ref,
                [],
                completion=completion,
                arxiv_id=f"2401.0000{i}",
            )
        )
    output = tmp_path / "out"
    report = score_manifest(manifest(tmp_path, entries), output)
    micro = report["micro"]
    assert micro["l0"]["delivered_over_planned"] == 0.5
    assert micro["l0"]["valid_over_delivered"] == 1
    assert micro["l1"] == {
        "tp": 1,
        "fp": 4,
        "fn": 5,
        "precision": 1 / 5,
        "recall": 1 / 6,
        "f1": 2 / 11,
    }
    assert micro["l2"] == {
        "correct": 2,
        "predicted": 5,
        "gold": 9,
        "precision": 2 / 5,
        "recall": 2 / 9,
        "f1": 4 / 14,
    }
    row = report["papers"][0]
    assert row["evidence_checks"] == {"checked": 16, "quote_mismatches": 1}
    assert row["roster_details"] == {
        "matched_stars": 1,
        "contribution_correct": 1,
        "contribution_accuracy": 1,
        "missing_identifiers": 1,
        "extra_identifiers": 0,
    }
    assert [p["correct_empty"] for p in report["papers"]] == [False, False, False, True]
    assert [r["status"] for r in row["pairings"] if r["layer"] == "star"] == [
        "matched",
        "duplicate",
        "duplicate",
        "ambiguous_identity",
        "extra",
        "missing",
    ]
    assert {p.name for p in output.iterdir()} == {
        "papers.csv",
        "quantities.csv",
        "differences.csv",
        "scoring-inputs.json",
        "scoring-report.json",
    }
    with (output / "papers.csv").open() as stream:
        table = csv.DictReader(stream)
        assert "execution_state" not in table.fieldnames
        assert [r["completion"] for r in table] == [
            "partial",
            "failed",
            "missing",
            "complete",
        ]
    assert replay(output / "scoring-inputs.json") == report


@pytest.mark.parametrize(
    "bad",
    ["id", "version", "rules", "pdf", "duplicate", "file", "scope", "repeated-paper"],
)
def test_reject_incompatible_inputs(tmp_path, bad):
    pred = star(["A"], [{"value": "8"}], prediction=True)
    if bad == "duplicate":
        pred["quantities"] *= 2
    e = paper(
        tmp_path,
        [],
        [pred] if bad == "duplicate" else [],
        completion="complete" if bad == "duplicate" else "failed",
    )
    path = Path(e["result"]) / "run.json"
    run = json.loads(path.read_text())
    if bad == "id":
        run["arxiv_id"] = "2401.99999"
    if bad == "version":
        run["arxiv_version"] = "v2"
    if bad == "rules":
        run["rules"]["version"] = 2
    if bad == "pdf":
        run["pdf"]["sha256"] = "0" * 64
    if bad == "file":
        e["gold"] += "/annotation.json"
    path.write_text(json.dumps(run))
    with pytest.raises(ValueError):
        score_manifest(
            manifest(
                tmp_path,
                [e, e] if bad == "repeated-paper" else [e],
                quantities=[] if bad == "scope" else ["distance"],
            ),
            tmp_path / "out",
        )
    assert not (tmp_path / "out").exists()


def test_replay_guards_and_report_comparison(tmp_path):
    path = manifest(tmp_path, [paper(tmp_path, [], [])])
    output = tmp_path / "out"
    original = score_manifest(path, output)
    with pytest.raises(FileExistsError):
        score_manifest(path, output)
    inputs = output / "scoring-inputs.json"
    data = json.loads(inputs.read_text())

    def reseal():
        body = {k: v for k, v in data.items() if k != "input_sha256"}
        data["input_sha256"] = hashlib.sha256(
            json.dumps(
                body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        inputs.write_text(json.dumps(data))

    data["software_version"] = "unrelated-build"
    inputs.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="digest"):
        replay(inputs)
    reseal()
    assert replay(inputs)["papers"] == original["papers"]
    for key in ("rules", "scheme"):
        data[key]["version"] = 2
        reseal()
        with pytest.raises(ValueError):
            replay(inputs)
        data[key]["version"] = 1
    report = output / "scoring-report.json"
    second = tmp_path / "second.json"
    second.write_bytes(report.read_bytes())
    labels = [("first", report), ("second", second)]
    comparison = tmp_path / "comparison"
    result = compare_reports(labels, comparison)
    assert [r["label"] for r in result["totals"]] == ["first", "second"]
    assert {p.name for p in comparison.iterdir()} == {
        "comparison.json",
        "comparison.md",
    }
    assert "contribution_accuracy" in (comparison / "comparison.md").read_text()
    assert "| 1.0000 |" in (comparison / "comparison.md").read_text()
    with pytest.raises(FileExistsError):
        compare_reports(labels, comparison)
    for pairs in (labels[:1], [labels[0], labels[0]]):
        with pytest.raises(ValueError):
            compare_reports(pairs, tmp_path / "invalid")
    for key in ("papers", "quantities", "rules", "scheme"):
        r = json.loads(report.read_text())
        if key in ("rules", "scheme"):
            r[key]["sha256"] = "1" * 64
        else:
            r["plan"][key] = []
        second.write_text(json.dumps(r))
        with pytest.raises(ValueError):
            compare_reports(labels, tmp_path / "invalid")


def test_reject_output_symlink_before_writing(tmp_path):
    source = manifest(tmp_path, [paper(tmp_path, [], [])])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = tmp_path / "link"
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="Symbolic"):
        score_manifest(source, link / "scores")
    assert not list(elsewhere.iterdir())


@pytest.mark.parametrize("inside", ["gold", "result"])
def test_report_never_writes_into_input(tmp_path, inside):
    entry = paper(tmp_path, [], [])
    path = manifest(tmp_path, [entry])
    folder = Path(entry[inside])
    alternate = folder.with_name(folder.name.upper())
    if alternate.is_dir() and alternate.samefile(folder):
        folder = alternate
    output = folder / "nested/scores"
    with pytest.raises(ValueError, match="outside"):
        score_manifest(path, output)
    assert not output.parent.exists()


@pytest.mark.parametrize("name", ["rules", "scheme"])
@pytest.mark.parametrize("invalid", [True, 1.0])
def test_compare_strict_fingerprint_type(tmp_path, name, invalid):
    r = score_manifest(manifest(tmp_path, [paper(tmp_path, [], [])]), tmp_path / "out")
    r[name]["version"] = invalid
    edited = tmp_path / "edited.json"
    edited.write_text(json.dumps(r))
    with pytest.raises(ValueError):
        compare_reports(
            {"a": tmp_path / "out/scoring-report.json", "b": edited},
            tmp_path / "comparison",
        )


def test_probability_unit_rules_compose(tmp_path):
    left = star(["A"], [{"value": "0.5"}], quantity="bound_probability")
    right = star(
        ["A"],
        [{"value": "0.5", "unit": "dimensionless ± DIMENSIONLESS"}],
        quantity="bound_probability",
        prediction=True,
    )
    entry = paper(tmp_path, [left], [right])
    assert (
        score_manifest(manifest(tmp_path, [entry]), tmp_path / "out")["micro"]["l2"][
            "correct"
        ]
        == 1
    )


def test_frozen_science_and_local_git_observation(tmp_path):
    import subprocess

    entry = paper(tmp_path, [star(["A"], [{"value": "8.20"}])], [])
    gold = Path(entry["gold"])
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    output = tmp_path / "scores"
    score_manifest(manifest(tmp_path, [entry]), output)
    path = output / "scoring-inputs.json"
    data = json.loads(path.read_text())
    snapshot = data["snapshots"][0]
    assert (
        snapshot["annotation_sha256"]
        == hashlib.sha256((gold / "annotation.json").read_bytes()).hexdigest()
    )
    assert snapshot["git"]["commit"] is None
    assert "annotation.json" in snapshot["git"]["status"]
    snapshot["gold"]["stars"][0]["quantities"][0]["values"][0]["value"] = "8.2"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="digest"):
        replay(path)
