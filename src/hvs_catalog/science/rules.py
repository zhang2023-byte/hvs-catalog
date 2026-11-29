"""Load, validate, fingerprint, and render the canonical scientific rules."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_QUANTITY_TABLE_PLACEHOLDER = "{{quantity_table}}"
_ALLOWED_TOP_KEYS = frozenset({"version", "title", "rules", "quantities"})
_ALLOWED_RULE_KEYS = frozenset({"id", "title", "text"})
_ALLOWED_QUANTITY_KEYS = frozenset({"ids", "definition", "common_units"})
_EXPECTED_RULE_ORDER = ("S01", "S02", "S03", "S04")
_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class RulesError(ValueError):
    """Raised when scientific rules violate structural invariants."""


class RulesFingerprint(BaseModel):
    """Version and canonical scientific-content digest of a rule set."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: int = Field(ge=1)
    sha256: str = Field(pattern=_SHA256_PATTERN)


@dataclass(frozen=True)
class ScientificRule:
    """One numbered scientific rule clause."""

    id: str
    title: str
    text: str


@dataclass(frozen=True)
class _QuantityRow:
    ids: tuple[str, ...]
    definition: str
    common_units: str


@dataclass(frozen=True)
class ScienceRules:
    """Validated scientific rules, quantity vocabulary, and Markdown rendering."""

    fingerprint: RulesFingerprint
    rules: tuple[ScientificRule, ...]
    quantity_ids: tuple[str, ...]
    _title: str
    _quantity_rows: tuple[_QuantityRow, ...]

    def rule(self, rule_id: str) -> ScientificRule:
        """Look up one rule clause by its identifier (e.g. 'S03')."""
        for item in self.rules:
            if item.id == rule_id:
                return item
        raise KeyError(f"Unknown scientific rule identifier: {rule_id}")

    def render_quantity_table(self) -> str:
        """Render the Markdown table of target quantities and common units."""
        lines = [
            "| Quantity | Definition | Common units |",
            "|---|---|---|",
        ]
        for row in self._quantity_rows:
            ids = ", ".join(f"`{_escape_cell(qid)}`" for qid in row.ids)
            lines.append(
                f"| {ids} | {_escape_cell(row.definition)} | {_escape_cell(row.common_units)} |"
            )
        return "\n".join(lines)

    def render_markdown(self) -> str:
        """Render the human-readable English rules document."""
        table = self.render_quantity_table()
        lines = ["<!-- Generated -->", f"# {self._title}", ""]
        for index, rule in enumerate(self.rules, start=1):
            body = rule.text.strip().replace(_QUANTITY_TABLE_PLACEHOLDER, table)
            lines.extend([f"## {index}. {rule.title}", "", body, ""])
        return "\n".join(lines)


def _escape_cell(value: str) -> str:
    return value.replace("|", r"\|").replace("\n", "<br>")


def _require_nonempty_str(mapping: dict[str, Any], field: str, context: str) -> str:
    value = mapping.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RulesError(f"{context}.{field} must be a non-empty string.")
    return value


def _check_keys(mapping: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    extra = sorted(set(mapping) - allowed)
    if extra:
        raise RulesError(f"Unexpected fields in {context}: {', '.join(extra)}.")


def _canonical_sha256(
    version: int,
    rules: tuple[ScientificRule, ...],
    quantity_rows: tuple[_QuantityRow, ...],
) -> str:
    payload = {
        "version": version,
        "rules": [{"id": r.id, "title": r.title, "text": r.text} for r in rules],
        "quantities": [
            {
                "ids": list(row.ids),
                "definition": row.definition,
                "common_units": row.common_units,
            }
            for row in quantity_rows
        ],
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_rules(text: str) -> ScienceRules:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RulesError(f"Invalid TOML syntax in scientific rules: {exc}") from exc

    if not isinstance(data, dict):
        raise RulesError("Scientific rules document must be a TOML table.")
    _check_keys(data, _ALLOWED_TOP_KEYS, "rules document")

    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise RulesError("rules.version must be a positive integer.")
    title = _require_nonempty_str(data, "title", "rules document")

    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise RulesError("rules must be a non-empty list.")
    parsed_rules: list[ScientificRule] = []
    for idx, row in enumerate(raw_rules):
        if not isinstance(row, dict):
            raise RulesError(f"rules[{idx}] must be a table.")
        _check_keys(row, _ALLOWED_RULE_KEYS, f"rules[{idx}]")
        parsed_rules.append(
            ScientificRule(
                id=_require_nonempty_str(row, "id", f"rules[{idx}]"),
                title=_require_nonempty_str(row, "title", f"rules[{idx}]"),
                text=_require_nonempty_str(row, "text", f"rules[{idx}]"),
            )
        )

    rule_ids = tuple(r.id for r in parsed_rules)
    if rule_ids != _EXPECTED_RULE_ORDER:
        raise RulesError("rules must contain S01 through S04 in exact order.")

    for rule in parsed_rules:
        expected_count = 1 if rule.id == "S03" else 0
        if rule.text.count(_QUANTITY_TABLE_PLACEHOLDER) != expected_count:
            raise RulesError(
                "Quantity table placeholder must appear exactly once in S03 and nowhere else."
            )

    raw_quantities = data.get("quantities")
    if not isinstance(raw_quantities, list) or not raw_quantities:
        raise RulesError("quantities must be a non-empty list.")
    quantity_rows: list[_QuantityRow] = []
    flat_ids: list[str] = []
    for idx, row in enumerate(raw_quantities):
        if not isinstance(row, dict):
            raise RulesError(f"quantities[{idx}] must be a table.")
        _check_keys(row, _ALLOWED_QUANTITY_KEYS, f"quantities[{idx}]")
        ids = row.get("ids")
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(qid, str) or not qid.strip() for qid in ids)
        ):
            raise RulesError(
                f"quantities[{idx}].ids must be a non-empty list of non-empty strings."
            )
        definition = _require_nonempty_str(row, "definition", f"quantities[{idx}]")
        common_units = _require_nonempty_str(row, "common_units", f"quantities[{idx}]")
        quantity_rows.append(_QuantityRow(tuple(ids), definition, common_units))
        flat_ids.extend(ids)

    if len(set(flat_ids)) != len(flat_ids):
        raise RulesError("Quantity identifiers must be unique.")

    rules_tuple = tuple(parsed_rules)
    rows_tuple = tuple(quantity_rows)
    fingerprint = RulesFingerprint(
        version=version,
        sha256=_canonical_sha256(version, rules_tuple, rows_tuple),
    )
    return ScienceRules(
        fingerprint=fingerprint,
        rules=rules_tuple,
        quantity_ids=tuple(flat_ids),
        _title=title,
        _quantity_rows=rows_tuple,
    )


@lru_cache(maxsize=1)
def _load_bundled_rules() -> ScienceRules:
    text = (resources.files("hvs_catalog.science") / "rules.toml").read_text(
        encoding="utf-8"
    )
    return _parse_rules(text)


def load_rules(source: str | None = None) -> ScienceRules:
    """Load and validate the bundled rules or a caller-supplied TOML string."""
    if source is None:
        return _load_bundled_rules()
    return _parse_rules(source)
