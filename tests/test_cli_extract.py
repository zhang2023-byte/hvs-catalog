"""Verify extraction CLI dispatch and status presentation offline."""

import json
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from hvs_catalog import extract
from hvs_catalog.cli import main

PAPER = "2401.00001"
LEGACY = "astro-ph/0501001"


def report(outcome):
    return extract.PaperExtractionReport(
        arxiv_id=PAPER,
        arxiv_version="v1",
        outcome=outcome,
        closed=False,
        extraction_dir=Path("extraction") / PAPER,
        result_dir=None,
        roster_status=None,
        stars_total=0,
        stars_complete=0,
    )


def workspace(monkeypatch):
    factory = create_autospec(extract.ExtractionWorkspace)
    monkeypatch.setattr(extract, "ExtractionWorkspace", factory)
    return factory, factory.return_value


@pytest.mark.parametrize(
    ("action", "method", "outcomes", "status"),
    [
        ("run", "extract", ["complete"], 0),
        ("run", "extract", ["roster_only"], 0),
        ("resume", "resume", ["completion_unknown"], 3),
        ("retry-network", "retry_network_failures", ["partial"], 3),
        ("retry-failed", "retry_failed", ["complete"], 0),
        ("retry-failed", "retry_failed", ["partial"], 3),
        ("run", "extract", ["partial", "failed"], 1),
        ("resume", "resume", ["stopped_auth", "completion_unknown"], 1),
        ("retry-network", "retry_network_failures", ["skipped_existing"], 0),
    ],
)
def test_extraction_reports_and_exit_codes(
    tmp_path, monkeypatch, capsys, action, method, outcomes, status
):
    factory, ws = workspace(monkeypatch)
    handler = getattr(ws, method)
    handler.return_value = [report(outcome) for outcome in outcomes]
    prepared, staging, results, env_file = (
        tmp_path / name for name in ("p", "e", "r", "creds")
    )
    arguments = [
        "extract",
        action,
        "--root",
        str(tmp_path),
        "--prepared-dir",
        str(prepared),
        "--extraction-dir",
        str(staging),
        "--results-dir",
        str(results),
        "--id",
        PAPER,
        "--id",
        LEGACY,
        "--env-file",
        str(env_file),
    ]
    expected = {"arxiv_ids": [PAPER, LEGACY], "env_file": env_file}
    if action in {"run", "resume"}:
        arguments += ["--scope", "roster"]
        expected["scope"] = "roster"
    if action == "run":
        config = tmp_path / "config.json"
        config.write_text(extract.ExtractionConfig().model_dump_json())
        arguments += ["--config", str(config)]
        expected["config"] = extract.ExtractionConfig()

    assert main(arguments) == status
    factory.assert_called_once_with(
        tmp_path,
        prepared_root=prepared,
        extraction_root=staging,
        results_root=results,
    )
    handler.assert_called_once_with(**expected)
    out, err = capsys.readouterr()
    reports = json.loads(out)
    assert [item["outcome"] for item in reports] == outcomes
    assert reports[0]["extraction_dir"] == f"extraction/{PAPER}"
    assert (
        (err.startswith("Error: ") and len(err.splitlines()) == 1)
        if status
        else err == ""
    )


def test_status_lists_both_roots_and_recovers_legacy_id(tmp_path, capsys):
    staging = tmp_path / "work"
    child = staging / LEGACY.replace("/", "_")
    child.mkdir(parents=True)
    (child / "state.json").write_text(
        json.dumps({"arxiv_id": LEGACY, "scope": "roster"})
    )
    result = tmp_path / "delivered"
    result.mkdir()
    from _evaluate import paper

    entry = paper(tmp_path, [], [], arxiv_id=PAPER)
    Path(entry["result"]).rename(result / PAPER)
    (result / "unrelated").mkdir()
    (staging / "symlink").symlink_to(child, target_is_directory=True)
    arguments = [
        "extract",
        "status",
        "--root",
        str(tmp_path),
        "--extraction-dir",
        str(staging),
        "--results-dir",
        str(result),
    ]
    assert main(arguments) == 0
    out, err = capsys.readouterr()
    assert err == ""
    reports = json.loads(out)
    assert [
        (item["arxiv_id"], item["has_extraction"], item["result_completion"])
        for item in reports
    ] == [
        (PAPER, False, "complete"),
        (LEGACY, True, None),
    ]
    assert main([*arguments, "--id", LEGACY]) == 0
    assert json.loads(capsys.readouterr().out) == reports[1]
    assert not (staging / ".lock").exists()


def test_status_rejects_record_under_the_wrong_paper(tmp_path, capsys):
    child = tmp_path / "extraction" / PAPER
    child.mkdir(parents=True)
    (child / "state.json").write_text(json.dumps({"arxiv_id": LEGACY}))
    assert main(["extract", "status", "--root", str(tmp_path)]) == 1
    assert capsys.readouterr().err.startswith("Error: ")


def test_models_config_check_and_prompt_preview_offline(tmp_path, capsys):
    from test_extract_workspace import _write_paper

    sample = _write_paper(tmp_path, PAPER, "Synthetic manuscript about HVS1.")

    def run(*arguments):
        assert main(list(map(str, arguments))) == 0
        out, err = capsys.readouterr()
        assert not err
        return json.loads(out)

    models = run("extract", "models")
    assert {"tokendance", "deepseek"} <= {model["channel"] for model in models}
    config = run("extract", "config")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    checked = run("extract", "check", "--config", config_path)
    assert [step["step"] for step in checked["steps"]] == ["roster", "quantities"]
    assert checked["configuration"] == config
    preview = run(
        "extract",
        "preview",
        "--paper",
        sample,
        "--config",
        config_path,
        "--step",
        "quantities",
        "--identifier",
        "HVS1",
        "--identifier",
        "HVS2",
    )
    assert preview["step"] == "quantities"
    assert preview["system_prompt"] and "T:p1-b0" in preview["allowed_locations"]
    messages = json.dumps(preview["wire_payload"]["messages"])
    assert "Synthetic manuscript about HVS1" in messages and "HVS2" in messages


def test_finalize_reports_existing_delivery_offline(tmp_path, capsys):
    from _evaluate import paper

    results = tmp_path / "delivered"
    results.mkdir()
    entry = paper(tmp_path, [], [], arxiv_id=PAPER)
    Path(entry["result"]).rename(results / PAPER)
    checkpoint = tmp_path / "checkpoints"
    assert (
        main(
            [
                "extract",
                "finalize",
                "--root",
                str(tmp_path),
                "--prepared-dir",
                str(tmp_path / "p"),
                "--results-dir",
                str(results),
                "--extraction-dir",
                str(checkpoint),
                "--id",
                PAPER,
            ]
        )
        == 0
    )
    out, err = capsys.readouterr()
    assert not err
    payload = json.loads(out)
    assert payload["output"] == str(results / PAPER)
    assert payload["run"]["completion"] == "complete"


@pytest.mark.parametrize("outcome", ["roster_only", "skipped_existing"])
def test_failed_roster_cannot_report_success(tmp_path, monkeypatch, capsys, outcome):
    from dataclasses import replace

    _, ws = workspace(monkeypatch)
    ws.extract.return_value = [replace(report(outcome), roster_status="failed")]
    assert main(["extract", "run", "--root", str(tmp_path), "--scope", "roster"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)[0]["roster_status"] == "failed"
    assert err.startswith("Error: ")


def test_retry_failed_roster_remains_open_with_exit_three(
    tmp_path, monkeypatch, capsys
):
    from dataclasses import replace

    _, ws = workspace(monkeypatch)
    ws.retry_failed.return_value = [replace(report("partial"), roster_status="failed")]
    assert (
        main(["extract", "retry-failed", "--root", str(tmp_path), "--id", PAPER]) == 3
    )
    out, err = capsys.readouterr()
    assert json.loads(out)[0]["closed"] is False
    assert err.startswith("Error: ")
