"""Shared AST import-layering check for hvs_v2 modules."""

from __future__ import annotations

import ast
from pathlib import Path


def assert_allowed_imports(
    module_dir: Path,
    *,
    allowed_hvs_v2_modules: frozenset[str] = frozenset(),
) -> None:
    """Assert every .py file under module_dir obeys the acyclic hvs_v2 dependency graph."""
    py_files = sorted(module_dir.glob("*.py"))
    assert py_files, f"No Python files found under {module_dir}"
    own_module = module_dir.name
    allowed_prefixes = {
        f"hvs_v2.{name}" for name in (*allowed_hvs_v2_modules, own_module)
    }

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("hvs_catalog"), path
                    if alias.name.startswith("hvs_v2"):
                        assert any(
                            alias.name == prefix or alias.name.startswith(prefix + ".")
                            for prefix in allowed_prefixes
                        ), f"{path} imports disallowed {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    assert not node.module.startswith("hvs_catalog"), path
                    if node.module.startswith("hvs_v2"):
                        assert any(
                            node.module == prefix
                            or node.module.startswith(prefix + ".")
                            for prefix in allowed_prefixes
                        ), f"{path} imports disallowed {node.module}"
                elif node.level == 2:
                    top = (node.module or "").split(".", 1)[0]
                    assert top in allowed_hvs_v2_modules, (
                        f"{path} imports disallowed relative sibling ..{node.module}"
                    )
                elif node.level > 2:
                    raise AssertionError(
                        f"{path} imports outside hvs_v2 (level={node.level})"
                    )
