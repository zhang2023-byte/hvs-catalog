"""Enforce acyclic module layering and import redlines across hvs_catalog."""

from __future__ import annotations

import ast
import sys
from importlib import import_module
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "hvs_catalog"

ALLOWED_GRAPH: dict[str, frozenset[str]] = {
    "science": frozenset(),
    "storage": frozenset({"science"}),
    "prepare": frozenset({"science", "storage"}),
    "extract": frozenset({"science", "storage"}),
    "catalog": frozenset({"science", "storage"}),
    "site": frozenset({"science", "catalog"}),
    "evaluate": frozenset({"science", "storage"}),
    "cli": frozenset(
        {"science", "storage", "prepare", "extract", "catalog", "site", "evaluate"}
    ),
}

FORBIDDEN_TOP_LEVEL = frozenset(
    {"hvs_v2", "sqlite3", "_sqlite3", "langgraph", "bs4", "yaml", "reportlab"}
)


def _assert_allowed_imports(
    module_dir: Path,
    *,
    allowed_modules: frozenset[str] = frozenset(),
) -> None:
    py_files = sorted(module_dir.rglob("*.py"))
    assert py_files, f"No Python files found under {module_dir}"
    own_module = module_dir.name
    allowed_prefixes = {
        f"hvs_catalog.{name}" for name in (*allowed_modules, own_module)
    }

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in FORBIDDEN_TOP_LEVEL, (
                        f"{path} imports forbidden {alias.name}"
                    )
                    if alias.name.startswith("hvs_catalog"):
                        assert any(
                            alias.name == prefix or alias.name.startswith(prefix + ".")
                            for prefix in allowed_prefixes
                        ), f"{path} imports disallowed {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    assert node.module.split(".")[0] not in FORBIDDEN_TOP_LEVEL, (
                        f"{path} imports forbidden {node.module}"
                    )
                    if node.module.startswith("hvs_catalog"):
                        assert any(
                            node.module == prefix
                            or node.module.startswith(prefix + ".")
                            for prefix in allowed_prefixes
                        ), f"{path} imports disallowed {node.module}"
                elif node.level == 2:
                    top = (node.module or "").split(".", 1)[0]
                    assert top in allowed_modules, (
                        f"{path} imports disallowed relative sibling ..{node.module}"
                    )
                elif node.level > 2:
                    raise AssertionError(
                        f"{path} imports outside hvs_catalog (level={node.level})"
                    )


@pytest.mark.parametrize(("module", "allowed"), sorted(ALLOWED_GRAPH.items()))
def test_module_obeys_acyclic_dependency_graph(
    module: str, allowed: frozenset[str]
) -> None:
    _assert_allowed_imports(SRC_ROOT / module, allowed_modules=allowed)


def test_site_stays_stdlib_only_and_offline() -> None:
    """Keep site build strictly stdlib-only and offline; only _cutouts.py may fetch."""
    for path in (SRC_ROOT / "site").rglob("*.py"):
        if path.name == "_cutouts.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module != "_cutouts", f"{path} must not import _cutouts"
                continue
            else:
                continue
            for name in names:
                assert name.split(".")[0] in sys.stdlib_module_names | {"hvs_catalog"}
                assert name.split(".")[0] not in {"sqlite3", "socket"}
                assert not any(
                    name == prefix or name.startswith(prefix + ".")
                    for prefix in ("urllib.request", "http.client")
                )


def test_evaluate_stays_strictly_offline() -> None:
    offline_stdlib = sys.stdlib_module_names - {
        "sqlite3",
        "_sqlite3",
        "http",
        "urllib",
        "socket",
        "ssl",
        "ftplib",
        "smtplib",
        "xmlrpc",
        "imaplib",
        "poplib",
        "telnetlib",
        "socketserver",
        "_socket",
    }
    for path in (SRC_ROOT / "evaluate").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            assert all(
                n.split(".")[0] in offline_stdlib | {"pydantic", "pypdf"}
                or n in {"hvs_catalog.science", "hvs_catalog.storage"}
                for n in names
            ), (path, names)


def test_cli_imports_only_public_domain_packages() -> None:
    allowed_packages = {f"hvs_catalog.{name}" for name in ALLOWED_GRAPH["cli"]}
    public_names = {name: set(import_module(name).__all__) for name in allowed_packages}
    stdlib = sys.stdlib_module_names - {"sqlite3", "_sqlite3"}

    for path in (SRC_ROOT / "cli").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    continue
                assert not node.level and node.module, (path, node.module)
                names = [node.module]
                if node.module in allowed_packages:
                    assert {alias.name for alias in node.names} <= public_names[
                        node.module
                    ], path
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            assert all(
                name in allowed_packages or name.split(".")[0] in stdlib
                for name in names
            ), (path, names)


def test_module_entry_uses_public_cli() -> None:
    entry = SRC_ROOT / "__main__.py"
    stdlib = sys.stdlib_module_names - {"sqlite3", "_sqlite3"}
    for node in ast.walk(ast.parse(entry.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module in {
            "cli",
            "hvs_catalog.cli",
        }:
            assert node.level == (1 if node.module == "cli" else 0)
            assert [alias.name for alias in node.names] == ["main"]
        elif isinstance(node, ast.ImportFrom):
            assert (
                node.level == 0 and node.module and node.module.split(".")[0] in stdlib
            )
        elif isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] in stdlib for alias in node.names)
