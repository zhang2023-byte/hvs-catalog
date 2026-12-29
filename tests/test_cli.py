"""Verify the public CLI command tree and error contract."""

from contextlib import redirect_stdout
from io import StringIO

import pytest

from hvs_catalog import extract
from hvs_catalog.cli import main


@pytest.mark.parametrize(
    ("group", "actions"),
    [
        ("prepare", "init discover download parse import status"),
        (
            "extract",
            "models config check preview run resume retry-network retry-failed finalize status",
        ),
        (
            "catalog",
            "check-inputs select fetch-simbad build bind-review verify compare",
        ),
        ("site", "fetch-cutouts build"),
        ("gold", "check compare inspect-save save read"),
        ("score", "run replay compare"),
    ],
)
def test_group_help_lists_only_public_actions(group, actions):
    output = StringIO()
    with redirect_stdout(output), pytest.raises(SystemExit) as exc:
        main([group, "--help"])
    assert exc.value.code == 0
    help_lines = output.getvalue().splitlines()
    start = help_lines.index("  ACTION")
    action_lines = [
        line.split()[0]
        for line in help_lines[start + 1 :]
        if line.startswith("    ") and not line.startswith("      ")
    ]
    assert action_lines == actions.split()


@pytest.mark.parametrize(
    ("arguments", "detail"),
    [
        (["prepare"], "required: ACTION"),
        (
            ["prepare", "download", "--root", "input"],
            "Provide --batch or at least one --id",
        ),
        (
            ["prepare", "parse", "--root", "input"],
            "Provide --batch or at least one --id",
        ),
        (
            [
                "prepare",
                "parse",
                "--root",
                "input",
                "--batch",
                "sample",
                "--env-file",
                "a",
                "--api-key-file",
                "b",
            ],
            "not allowed",
        ),
        (["prepare", "import", "--root", "input"], "required:"),
        (
            [
                "prepare",
                "discover",
                "--root",
                "input",
                "--batch",
                "sample",
                "--max-queries",
                "bad",
            ],
            "invalid int value",
        ),
        (
            ["extract", "run", "--root", "input", "--scope", "everything"],
            "invalid choice",
        ),
        (
            ["extract", "resume", "--root", "input", "--config", "file"],
            "Unrecognized arguments",
        ),
        (
            ["extract", "run", "--root", "input", "--concurrency", "4"],
            "Unrecognized arguments",
        ),
        (
            ["extract", "status", "--root", "input", "--prepared-dir", "dir"],
            "Unrecognized arguments",
        ),
        (["extract", "finalize", "--root", "input"], "required: --id"),
        (
            ["catalog", "verify", "--catalog", "input"],
            "Unrecognized arguments",
        ),
        (
            ["gold", "save", "--annotation", "a", "--target", "b"],
            "required: --expected-new",
        ),
        (
            ["score", "compare", "--output", "out", "--report", "a"],
            "expected a nonempty LABEL=PATH",
        ),
        (["score", "compare", "--output", "out", "--report", "a=x"], "at least two"),
        (
            [
                "score",
                "compare",
                "--output",
                "out",
                "--report",
                "a=x",
                "--report",
                "a=y",
            ],
            "unique",
        ),
    ],
)
def test_usage_errors_have_exit_two_and_single_line_stderr(arguments, detail, capsys):
    with pytest.raises(SystemExit) as exc:
        main(arguments)
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("Error: ") and detail in err and len(err.splitlines()) == 1


def test_operational_error_redacts_credentials_and_keeps_single_line_reason(
    monkeypatch, capsys
):
    credential = "synthetic-token-must-not-be-printed"
    env_secret = "synthetic-env-secret-value"
    monkeypatch.setenv("TOKENDANCE_API_KEY", env_secret)

    def reject(path):
        raise extract.ExtractionConfigError(
            f"Invalid auth Bearer {credential} with {env_secret}\nsecond line"
        )

    monkeypatch.setattr(extract, "load_extraction_config", reject)
    assert main(["extract", "check", "--config", "untrusted.json"]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert credential not in err and env_secret not in err and "second line" not in err
    assert (
        err
        == "Error: extract check failed (ExtractionConfigError): Invalid auth Bearer [REDACTED] with [REDACTED]\n"
    )


def test_validation_error_reports_field_without_raw_value(tmp_path, capsys):
    bad_config = tmp_path / "bad.json"
    bad_config.write_text('{"runtime": {"timeout_s": "secret-raw-input"}}')
    assert main(["extract", "check", "--config", str(bad_config)]) == 1
    out, err = capsys.readouterr()
    assert not out and len(err.splitlines()) == 1
    assert "ExtractionConfigError" in err and "runtime.timeout_s" in err
    assert "secret-raw-input" not in err

    bad_manifest = tmp_path / "manifest.json"
    bad_manifest.write_text('{"format_version": "secret-manifest-value", "papers": []}')
    assert (
        main(
            [
                "score",
                "run",
                "--manifest",
                str(bad_manifest),
                "--output",
                str(tmp_path / "out"),
            ]
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert not out and len(err.splitlines()) == 1
    assert "ValidationError" in err and "format" in err
    assert "secret-manifest-value" not in err


@pytest.mark.parametrize(
    "arguments",
    [
        ["extract", "config", "--api-key=synthetic-secret-marker"],
        ["extract", "config", "--api-key", "synthetic-secret-marker"],
        ["extract", "run", "--root", "root", "--scope", "synthetic-secret-marker"],
        [
            "catalog",
            "fetch-simbad",
            "--selection",
            "a",
            "--cache",
            "b",
            "--dry-run=synthetic-secret-marker",
        ],
    ],
)
def test_usage_diagnostics_do_not_echo_argument_values(arguments, capsys):
    with pytest.raises(SystemExit) as exc:
        main(arguments)
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert not out and err.startswith("Error: ")
    assert "synthetic-secret-marker" not in err


@pytest.mark.parametrize("value", ["20240401", "2024-W14-1"])
def test_date_arguments_require_calendar_iso_format(value, tmp_path, capsys):
    for arguments in (
        [
            "prepare",
            "init",
            "--root",
            str(tmp_path / "workspace"),
            "--batch",
            "b",
            "--term",
            "sample",
            "--to",
            "2024-04-30",
            "--from",
            value,
        ],
        [
            "site",
            "build",
            "--catalog",
            "catalog",
            "--output",
            str(tmp_path / "website"),
            "--repository",
            "https://github.com/example/example",
            "--simbad-date",
            value,
        ],
    ):
        with pytest.raises(SystemExit) as exc:
            main(arguments)
        assert exc.value.code == 2
        assert "YYYY-MM-DD" in capsys.readouterr().err
