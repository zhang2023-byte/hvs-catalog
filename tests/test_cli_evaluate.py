"""Exercise Gold and score commands only with synthetic evaluation inputs."""

import json
from hashlib import sha256

from _evaluate import make_gold, manifest, paper, star

from hvs_catalog.cli import main


def test_gold_cli_checks_compares_inspects_saves_and_reads(tmp_path, capsys):
    before, after = tmp_path / "before", tmp_path / "after"
    make_gold(before)
    make_gold(after, stars=[star(["HVS Test"])])
    annotation = after / "annotation.json"
    target = tmp_path / "data" / "2401.00001"
    target.parent.mkdir()
    expected_new = sha256(annotation.read_bytes()).hexdigest()

    def run(*arguments, code=0):
        assert main(list(map(str, arguments))) == code
        out, err = capsys.readouterr()
        assert err.startswith("Error: ") if code else not err
        return json.loads(out) if out else None

    assert run("gold", "check", "--annotation", after) == {"ready": True, "errors": []}
    changes = run("gold", "compare", "--before", before, "--after", annotation)
    assert changes["unmatched_after"] == [0]
    call = ("--annotation", annotation, "--target", target)
    preview = run("gold", "inspect-save", *call)
    assert preview == {"annotation_sha256": expected_new, "expected_old": None}
    assert not target.exists()
    assert run("gold", "save", *call, "--expected-new", "a" * 64, code=1) is None
    assert not target.exists()
    assert run("gold", "save", *call, "--expected-new", expected_new) == preview
    assert run("gold", "read", "--target", target) == {
        "annotation_sha256": expected_new
    }
    assert (
        run("gold", "inspect-save", *call, "--expected-old", expected_new)[
            "expected_old"
        ]
        == expected_new
    )
    assert (
        run(
            "gold",
            "save",
            *call,
            "--expected-old",
            expected_new,
            "--expected-new",
            expected_new,
        )["expected_old"]
        == expected_new
    )

    (after / "paper.pdf").write_bytes(b"Different PDF")
    rejected = run("gold", "check", "--annotation", annotation, code=1)
    assert not rejected["ready"] and rejected["errors"]


def test_score_run_replay_and_compare(tmp_path, capsys):
    plan = manifest(tmp_path, [paper(tmp_path, [], [])])
    output = tmp_path / "scored"

    def run(*arguments):
        assert main(list(map(str, arguments))) == 0
        out, err = capsys.readouterr()
        assert err == ""
        return json.loads(out)

    summary = run("score", "run", "--manifest", plan, "--output", output)
    assert set(summary) == {"output", "input_sha256", "papers", "micro"}
    assert summary["output"] == str(output) and summary["papers"] == 1
    assert summary["micro"]["l0"]["completion_counts"] == {"complete": 1}
    replay = run("score", "replay", "--inputs", output / "scoring-inputs.json")
    assert replay == json.loads((output / "scoring-report.json").read_text())
    assert replay["input_sha256"] == summary["input_sha256"]

    report = output / "scoring-report.json"
    comparison_dir = tmp_path / "comparison"
    comparison = run(
        "score",
        "compare",
        "--report",
        f"baseline={report}",
        "--report",
        f"candidate={report}",
        "--output",
        comparison_dir,
    )
    assert [entry["label"] for entry in comparison["totals"]] == [
        "baseline",
        "candidate",
    ]
    assert json.loads((comparison_dir / "comparison.json").read_text()) == comparison
    assert (comparison_dir / "comparison.md").is_file()
