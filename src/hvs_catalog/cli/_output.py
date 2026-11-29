"""Present command results and single-line diagnostics."""

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_SECRET_ENV_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_MAX_DIAGNOSTIC_LENGTH = 240
_REDACT_PATTERNS = (
    (
        re.compile(r"(Authorization\s*:\s*)\S+(?:\s+\S+)?", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(\bBearer\s+)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (
        re.compile(
            r"(\b(?:api[_-]?key|token|secret|password|passwd|access[_-]?token|auth)\s*[=:]\s*)(['\"]?)[^\s'\",;&)}\]]+\2",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9._-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@"),
        r"\1[REDACTED]@",
    ),
)


@dataclass(frozen=True)
class Unsuccessful:
    payload: object
    code: int
    message: str


def json_text(payload):
    return json.dumps(payload, indent=2, ensure_ascii=False, default=_encode) + "\n"


def _encode(value):
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def sanitize_diagnostic(text):
    line = next((part.strip() for part in str(text).splitlines() if part.strip()), "")
    if not line:
        return ""
    for key, value in os.environ.items():
        if key.endswith(_SECRET_ENV_SUFFIXES) and len(value) >= 6 and value in line:
            line = line.replace(value, "[REDACTED]")
    for pattern, replacement in _REDACT_PATTERNS:
        line = pattern.sub(replacement, line)
    line = " ".join(line.split())
    if len(line) > _MAX_DIAGNOSTIC_LENGTH:
        return line[: _MAX_DIAGNOSTIC_LENGTH - 3] + "..."
    return line


def _validation_detail(exc):
    if type(exc).__name__ == "ValidationError" and callable(
        getattr(exc, "errors", None)
    ):
        errors = exc.errors()
        if errors:
            first = errors[0]
            loc = ".".join(str(part) for part in first.get("loc", ()))
            msg = str(first.get("msg", "")).strip()
            return sanitize_diagnostic(f"{loc}: {msg}" if loc else msg)
    return ""


def format_exception(group, action, exc):
    detail = _validation_detail(exc)
    if not detail and exc.__cause__ is not None:
        detail = _validation_detail(exc.__cause__)
    if not detail:
        detail = sanitize_diagnostic(str(exc))
    prefix = f"{group} {action} failed ({type(exc).__name__})"
    return f"{prefix}: {detail}" if detail else f"{prefix}."


def report_error(message):
    print(f"Error: {message}", file=sys.stderr)
