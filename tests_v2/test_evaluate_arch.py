"""Check both the project dependency graph and evaluate's offline allowlist."""

import ast
import sys
from pathlib import Path

from _arch import assert_allowed_imports


def test_evaluate_dependencies():
    folder = Path(__file__).resolve().parents[1] / "src/hvs_v2/evaluate"
    assert_allowed_imports(
        folder, allowed_hvs_v2_modules=frozenset({"science", "storage"})
    )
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
    for path in folder.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module]
            else:
                continue
            assert all(
                n.split(".")[0] in offline_stdlib | {"pydantic", "pypdf"}
                or n in {"hvs_v2.science", "hvs_v2.storage"}
                for n in names
            ), (path, names)
