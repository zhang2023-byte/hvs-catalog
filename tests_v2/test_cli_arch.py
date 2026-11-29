"""Keep CLI dependencies limited to the standard library and public v2 packages."""

import ast
import sys
from importlib import import_module
from pathlib import Path

from _arch import assert_allowed_imports


def test_cli_imports_only_public_packages():
    folder = Path(__file__).resolve().parents[1] / "src/hvs_v2/cli"
    modules = frozenset(
        {"science", "storage", "prepare", "extract", "catalog", "site", "evaluate"}
    )
    assert_allowed_imports(folder, allowed_hvs_v2_modules=modules)
    allowed_packages = {f"hvs_v2.{name}" for name in modules}
    public_names = {name: set(import_module(name).__all__) for name in allowed_packages}
    stdlib = sys.stdlib_module_names - {"sqlite3", "_sqlite3"}

    for path in folder.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    continue
                assert not node.level, (path, node.module)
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


def test_module_entry_uses_public_cli():
    entry = Path(__file__).resolve().parents[1] / "src/hvs_v2/__main__.py"
    stdlib = sys.stdlib_module_names - {"sqlite3", "_sqlite3"}
    for node in ast.walk(ast.parse(entry.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module in {"cli", "hvs_v2.cli"}:
            assert node.level == (1 if node.module == "cli" else 0)
            assert [alias.name for alias in node.names] == ["main"]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module.split(".")[0] in stdlib
        elif isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] in stdlib for alias in node.names)
