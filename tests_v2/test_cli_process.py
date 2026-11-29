"""Exercise the v2 module entry point in a separate Python process."""

import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest


def invoke(tmp_path, *arguments, package="hvs_v2"):
    src = Path(__file__).resolve().parents[1] / "src"
    return subprocess.run(
        [sys.executable, "-m", package, *map(str, arguments)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )


@pytest.mark.integration
def test_module_help_version_usage_and_json(tmp_path):
    for arguments in ((), ("--help",)):
        result = invoke(tmp_path, *arguments)
        assert result.returncode == 0
        assert result.stderr == ""
        for group in ("prepare", "extract", "catalog", "site", "gold", "score"):
            assert group in result.stdout

    result = invoke(tmp_path, "--version")
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        f"hvs-catalog {version('hvs-catalog')}\n",
        "",
    )

    result = invoke(tmp_path, "extract", "config", "--json")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Unrecognized arguments" in result.stderr

    result = invoke(tmp_path, "extract", "config")
    assert (result.returncode, result.stderr) == (0, "")
    assert {"roster", "quantities", "runtime"} <= json.loads(result.stdout).keys()


@pytest.mark.integration
def test_offline_workspace_across_processes(tmp_path):
    root = tmp_path / "workspace"
    common = ("--root", root, "--batch", "example")
    configured = invoke(
        tmp_path,
        "prepare",
        "init",
        *common,
        "--from",
        "2024-04-01",
        "--to",
        "2024-04-30",
        "--term",
        "hypervelocity star",
    )
    assert (configured.returncode, configured.stderr) == (0, "")
    assert json.loads(configured.stdout)["batch_id"] == "example"

    status = invoke(tmp_path, "prepare", "status", *common)
    assert (status.returncode, status.stderr) == (0, "")
    assert json.loads(status.stdout)["rounds"][0]["state"] == "pending"

    extracted = invoke(tmp_path, "extract", "status", "--root", root)
    assert (extracted.returncode, extracted.stderr, json.loads(extracted.stdout)) == (
        0,
        "",
        [],
    )

    incomplete = invoke(tmp_path, "prepare", "download", *common)
    assert incomplete.returncode == 3
    assert not json.loads(incomplete.stdout)["discovery_complete"]
    assert (
        incomplete.stderr == "Error: Finish batch discovery before preparing papers.\n"
    )


@pytest.mark.integration
def test_sigint_releases_prepare_lock_in_a_real_process(tmp_path):
    from signal import SIGINT
    from time import monotonic, sleep

    from hvs_v2.prepare import PrepareWorkspace

    root = tmp_path / "workspace"
    ready = tmp_path / "ready"
    common = ("--root", root, "--batch", "example")
    configured = invoke(
        tmp_path,
        "prepare",
        "init",
        *common,
        "--from",
        "2024-04-01",
        "--to",
        "2024-04-30",
        "--term",
        "hypervelocity star",
    )
    assert configured.returncode == 0, configured.stderr

    fake_discovery = """
import runpy
import sys
from pathlib import Path
from signal import pause
import hvs_v2.prepare as prepare

ready = Path(sys.argv.pop(1))

class FakeArxiv:
    def search(self, request):
        ready.touch()
        pause()

workspace = prepare.PrepareWorkspace
prepare.PrepareWorkspace = lambda root: workspace(root, arxiv=FakeArxiv())
sys.argv[1:1] = ["prepare", "discover"]
runpy.run_module("hvs_v2", run_name="__main__")
"""
    src = Path(__file__).resolve().parents[1] / "src"
    with subprocess.Popen(
        [sys.executable, "-c", fake_discovery, str(ready), *map(str, common)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(src)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = monotonic() + 10
            while (
                not ready.exists() and process.poll() is None and monotonic() < deadline
            ):
                sleep(0.02)
            assert ready.exists(), "The fake arXiv search did not start."
            process.send_signal(SIGINT)
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 130
            assert stdout == ""
            assert stderr.splitlines()[-1] == "Error: Interrupted."
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    with PrepareWorkspace(root).write_lock():
        manifest = PrepareWorkspace(root).get_manifest("example")
    assert not manifest["discovery_complete"]
    assert manifest["rounds"][0]["state"] == "in_progress"


@pytest.mark.integration
def test_differential_preserves_version_and_moves_model_listing(tmp_path):
    old = invoke(tmp_path, "--version", package="hvs_catalog")
    new = invoke(tmp_path, "--version")
    assert (old.returncode, old.stdout, old.stderr) == (
        new.returncode,
        new.stdout,
        new.stderr,
    )
    assert new.returncode == 0 and new.stdout.startswith("hvs-catalog ")

    legacy_args = ("models", "list", "--help")
    new_args = ("extract", "models", "--help")
    assert invoke(tmp_path, *legacy_args, package="hvs_catalog").returncode == 0
    assert invoke(tmp_path, *legacy_args).returncode == 2
    assert invoke(tmp_path, *new_args, package="hvs_catalog").returncode == 2
    assert invoke(tmp_path, *new_args).returncode == 0
