"""Build wheel/sdist and verify out-of-repository installation for hvs-catalog."""

from __future__ import annotations

import argparse
import os
import subprocess
import tarfile
import tempfile
import textwrap
import tomllib
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_SEGMENTS = frozenset(
    {
        ".dev",
        ".git",
        ".github",
        ".venv",
        ".work",
        "__pycache__",
        "build",
        "catalog-review",
        "contracts",
        "dist",
        "docs",
        "hvs_v2",
        "tests",
        "tests_v2",
        "tools",
    }
)

REQUIRED_WHEEL_RESOURCES = frozenset(
    {
        "hvs_catalog/science/rules.toml",
        "hvs_catalog/extract/prompts.toml",
        "hvs_catalog/extract/models.toml",
        "hvs_catalog/site/assets/index.html",
        "hvs_catalog/site/assets/app.js",
        "hvs_catalog/site/assets/style.css",
    }
)

SDIST_ALLOWED_ROOTS = frozenset(
    {".gitignore", "PKG-INFO", "pyproject.toml", "README.md", "src"}
)


def project_version() -> str:
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    return str(pyproject["project"]["version"])


def find_forbidden_paths(names: Iterable[str]) -> list[str]:
    return [
        name
        for name in names
        if any(segment in FORBIDDEN_SEGMENTS for segment in name.split("/"))
    ]


def check_wheel(names: Sequence[str]) -> list[str]:
    """Wheel top level allows only hvs_catalog/ and its dist-info metadata."""
    violations = find_forbidden_paths(names)
    name_set = set(names)
    for resource in sorted(REQUIRED_WHEEL_RESOURCES):
        if resource not in name_set:
            violations.append(
                f"Missing required packaged resource in wheel: {resource}"
            )
    for top in sorted({name.split("/", maxsplit=1)[0] for name in names}):
        if top in FORBIDDEN_SEGMENTS:
            continue
        is_package = top == "hvs_catalog"
        is_dist_info = top.startswith("hvs_catalog-") and top.endswith(".dist-info")
        if not is_package and not is_dist_info:
            violations.append(f"Unexpected wheel top-level entry: {top}")
    return violations


def check_sdist(names: Sequence[str], version: str) -> list[str]:
    """Source archive allows only hvs_catalog-<version>/ with build/install files."""
    violations = find_forbidden_paths(names)
    root = f"hvs_catalog-{version}"
    for name in names:
        if not name.startswith(f"{root}/"):
            violations.append(f"Unexpected sdist top-level entry: {name}")
            continue
        member = name.removeprefix(f"{root}/").split("/", maxsplit=1)[0]
        if member and member not in SDIST_ALLOWED_ROOTS:
            violations.append(f"Unexpected sdist member: {name}")
    return violations


def run(
    command: Sequence[object], cwd: Path, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    print(f"$ {' '.join(str(part) for part in command)}")
    return subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def fail(result: subprocess.CompletedProcess[str], step: str) -> int:
    print(f"[FAIL] {step} (exit {result.returncode})")
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)
    return 1


SMOKE_SCRIPT = textwrap.dedent("""\
    import hashlib
    import json
    import subprocess
    import sys
    from importlib.metadata import version
    from pathlib import Path
    from pypdf import PdfWriter

    from hvs_catalog.science import EvidenceAudit, LiteratureContribution, dump_contribution, load_rules
    from hvs_catalog.storage import PdfProvenance, RosterDiagnostics, StarDiagnostics, write_final_result

    work = Path(sys.argv[1])
    script = Path(sys.argv[2])
    expected_version = sys.argv[3]
    assert version("hvs-catalog") == expected_version

    def cli(*args, code=0, as_json=True):
        proc = subprocess.run(
            [str(script), *(str(a) for a in args)],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == code, (
            f"{args}: exit={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}"
        )
        return (json.loads(proc.stdout) if as_json else proc.stdout), proc.stderr

    ver, err = cli("--version", as_json=False)
    assert ver == f"hvs-catalog {expected_version}\\n" and err == ""
    help_text, _ = cli("--help", as_json=False)
    for group in ("prepare", "extract", "catalog", "site", "gold", "score"):
        assert group in help_text
    cli("models", "list", "--help", code=2, as_json=False)

    mod = subprocess.run(
        [sys.executable, "-m", "hvs_catalog", "--version"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert mod.returncode == 0 and mod.stdout == f"hvs-catalog {expected_version}\\n"

    # 1. prepare
    ws = work / "workspace"
    pdf_path = work / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(pdf_path)
    pdf_bytes = pdf_path.read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    init_out, _ = cli(
        "prepare", "init",
        "--root", ws, "--batch", "smoke",
        "--from", "2026-01-01", "--to", "2026-01-31", "--term", "hypervelocity star",
    )
    assert init_out["batch_id"] == "smoke"
    imp_out, _ = cli(
        "prepare", "import",
        "--root", ws, "--file", pdf_path, "--id", "2601.00001", "--version", "1",
        "--title", "Smoke Paper", "--author", "A. Author", "--provenance", "Wheel smoke",
    )
    assert imp_out["pdf_sha256"] == pdf_sha
    status_out, _ = cli("prepare", "status", "--root", ws, "--batch", "smoke")
    assert status_out["batch_id"] == "smoke"

    # 2. extract
    models, _ = cli("extract", "models")
    assert len(models) >= 2
    cfg, _ = cli("extract", "config")
    cfg_path = work / "extract.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    checked, _ = cli("extract", "check", "--config", cfg_path)
    assert [s["step"] for s in checked["steps"]] == ["roster", "quantities"]
    assert cli("extract", "status", "--root", ws)[0] == []

    # 3. catalog & site
    results_dir = work / "results"
    contribution = LiteratureContribution.model_validate({
        "metadata": {
            "arxiv_id": "2601.00001",
            "version": "v1",
            "title": "Smoke Paper",
            "authors": ["A. Author"],
        },
        "stars": [{
            "identifiers": [{"value": "HVS Smoke", "evidence": [{"location": "T:p1-b0", "quote": "HVS Smoke"}]}],
            "contribution_type": {"value": "candidates_found", "evidence": [{"location": "T:p1-b0", "quote": "unbound"}]},
            "quantities": [],
        }],
        "notes": [],
    })
    contrib_bytes = dump_contribution(contribution).encode("utf-8")
    audit = EvidenceAudit.model_validate({
        "metadata": {
            "arxiv_id": "2601.00001",
            "arxiv_version": "v1",
            "result_ref": {
                "path": "literature_contribution.json",
                "sha256": hashlib.sha256(contrib_bytes).hexdigest(),
            },
        },
        "quote_mismatches": [],
    })
    write_final_result(
        results_dir / "2601.00001",
        arxiv_id="2601.00001",
        arxiv_version="v1",
        completion="complete",
        software_version=expected_version,
        rules=load_rules().fingerprint,
        pdf=PdfProvenance(
            sha256=pdf_sha,
            origin={"kind": "arxiv", "url": "https://arxiv.org/pdf/2601.00001v1"},
        ),
        roster=RosterDiagnostics(status="complete", issues=[], rejected={}),
        stars=[
            StarDiagnostics(
                roster_index=0, result_index=0, status="complete", issues=[], rejected={}
            )
        ],
        contribution=contribution,
        audit=audit,
    )
    chk, _ = cli("catalog", "check-inputs", "--results", results_dir)
    assert chk["stars"] == 1
    sel_path = work / "selection.json"
    cli("catalog", "select", "--results", results_dir, "--output", sel_path)
    cat_dir = work / "catalog"
    cli("catalog", "build", "--selection", sel_path, "--output", cat_dir, "--data-version", "smoke-1")
    ver_cat, _ = cli("catalog", "verify", cat_dir)
    assert ver_cat["counts"]["stars"] == 1
    cmp_cat, _ = cli("catalog", "compare", cat_dir, cat_dir)
    assert cmp_cat["unchanged_groups"] == 1

    site_dir = work / "site"
    site_out, _ = cli(
        "site", "build",
        "--catalog", cat_dir, "--output", site_dir,
        "--repository", "https://github.com/example/hvs-catalog",
    )
    assert site_out["stars"] == 1
    for rel in ("index.html", "app.js", "style.css", "index.json", "about.json", "downloads/stars.csv", "downloads/catalog.zip"):
        assert (site_dir / rel).is_file(), f"Missing {rel}"

    # 4. gold & score
    gold_draft = work / "gold-draft"
    gold_draft.mkdir()
    (gold_draft / "paper.pdf").write_bytes(pdf_bytes)
    gold_doc = {
        "metadata": {
            "arxiv_id": "2601.00001",
            "version": "v1",
            "title": "Smoke Paper",
            "authors": ["A. Author"],
            "format": "hvs.gold-annotation",
            "format_version": 1,
            "material": {"path": "paper.pdf", "sha256": pdf_sha},
            "rules": load_rules().fingerprint.model_dump(),
        },
        "stars": [],
        "notes": [],
    }
    (gold_draft / "annotation.json").write_text(json.dumps(gold_doc), encoding="utf-8")
    gold_target = work / "gold-repo" / "data" / "2601.00001"
    gold_target.parent.mkdir(parents=True)
    assert cli("gold", "check", "--annotation", gold_draft)[0]["ready"] is True
    insp, _ = cli("gold", "inspect-save", "--annotation", gold_draft, "--target", gold_target)
    cli("gold", "save", "--annotation", gold_draft, "--target", gold_target, "--expected-new", insp["annotation_sha256"])
    assert cli("gold", "read", "--target", gold_target)[0]["annotation_sha256"] == insp["annotation_sha256"]

    manifest_path = work / "score-manifest.json"
    manifest_path.write_text(json.dumps({
        "format": "hvs.scoring-manifest",
        "format_version": 1,
        "papers": [{"arxiv_id": "2601.00001", "gold": str(gold_target), "result": str(results_dir / "2601.00001")}],
    }), encoding="utf-8")
    score_dir = work / "score-out"
    s_run, _ = cli("score", "run", "--manifest", manifest_path, "--output", score_dir)
    s_replay, _ = cli("score", "replay", "--inputs", score_dir / "scoring-inputs.json")
    assert s_replay["input_sha256"] == s_run["input_sha256"]
    cmp_dir = work / "score-cmp"
    rep = score_dir / "scoring-report.json"
    cli("score", "compare", "--report", f"a={rep}", "--report", f"b={rep}", "--output", cmp_dir)
    assert (cmp_dir / "comparison.md").is_file()
    print("INSTALLED-WHEEL-SMOKE-OK")
""")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_distribution",
        description="Build wheel/sdist and verify an isolated out-of-repository install.",
    )
    parser.add_argument(
        "python",
        nargs="?",
        default=None,
        help="Python version for uv venv (e.g. 3.11 or 3.12).",
    )
    args = parser.parse_args(argv)

    version = project_version()
    with tempfile.TemporaryDirectory(prefix="hvs-catalog-dist-") as tmp_name:
        tmp = Path(tmp_name).resolve()
        dist_dir = tmp / "dist"
        built = run(["uv", "build", "--out-dir", dist_dir], REPO_ROOT)
        if built.returncode != 0:
            return fail(built, "uv build")
        wheels = sorted(dist_dir.glob("*.whl"))
        sdists = sorted(dist_dir.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sdists) != 1:
            print(f"[FAIL] Expected 1 wheel and 1 sdist, got {wheels} and {sdists}")
            return 1

        with zipfile.ZipFile(wheels[0]) as archive:
            wheel_names = archive.namelist()
        with tarfile.open(sdists[0]) as archive:
            sdist_names = archive.getnames()
        violations = [*check_wheel(wheel_names), *check_sdist(sdist_names, version)]
        if violations:
            print("[FAIL] Distribution hygiene check failed:")
            for item in violations:
                print(f"  - {item}")
            return 1
        print(f"[OK] Distribution hygiene passed: {wheels[0].name}, {sdists[0].name}")

        venv_dir = tmp / "venv"
        venv_cmd = ["uv", "venv", venv_dir]
        if args.python:
            venv_cmd += ["--python", args.python]
        created = run(venv_cmd, tmp)
        if created.returncode != 0:
            return fail(created, "uv venv")

        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        bin_python = bin_dir / "python"
        script = bin_dir / "hvs-catalog"
        installed = run(
            ["uv", "pip", "install", "--python", bin_python, wheels[0]], tmp
        )
        if installed.returncode != 0:
            return fail(installed, "uv pip install")

        work_dir = tmp / "work"
        work_dir.mkdir()
        driver = tmp / "smoke.py"
        driver.write_text(SMOKE_SCRIPT, encoding="utf-8")
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        smoke = run([bin_python, driver, work_dir, script, version], work_dir, env=env)
        if smoke.returncode != 0 or "INSTALLED-WHEEL-SMOKE-OK" not in smoke.stdout:
            return fail(smoke, "installed wheel CLI smoke")

    label = args.python or "default"
    print(f"[OK] Python {label}: wheel/sdist hygiene and all 6 CLI groups verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
