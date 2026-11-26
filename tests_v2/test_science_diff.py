"""Differential tests comparing hvs_v2.science against legacy hvs_catalog."""

from __future__ import annotations

from hvs_catalog.records import rules as legacy_rules
from hvs_v2 import science as new_science


def test_rules_scientific_wording_matches_legacy_verbatim():
    import tomllib
    from importlib import resources

    old = legacy_rules.load_rules()
    new = new_science.load_rules()

    assert [(r.id, r.title, r.text) for r in new.rules] == [
        (r.id, r.title, r.text) for r in old.rules
    ]
    assert new.quantity_ids == tuple(q.id for q in old.quantities)

    new_raw = tomllib.loads(
        (resources.files("hvs_v2.science") / "rules.toml").read_text(encoding="utf-8")
    )
    new_quantities = [
        (qid, row["definition"], row["common_units"])
        for row in new_raw["quantities"]
        for qid in row["ids"]
    ]
    old_quantities = [(q.id, q.definition, q.common_units) for q in old.quantities]
    assert new_quantities == old_quantities

    # Intentional differences documented in ADR-0003:
    # - integer version 1 (was "0.6.1")
    # - canonical content sha256 (was raw TOML bytes sha256)
    assert old.version == "0.6.1"
    assert new.fingerprint.version == 1
    assert new.fingerprint.sha256 != old.sha256


def test_contribution_parsing_and_serialization_match_legacy():
    import json
    from pathlib import Path

    import pytest
    from pydantic import ValidationError

    from hvs_catalog.records import (
        literature_contribution_to_json as legacy_dump,
    )
    from hvs_catalog.records import (
        parse_literature_contribution as legacy_parse,
    )

    fixture = (
        Path(__file__).resolve().parents[1]
        / "tests"
        / "fixtures"
        / "literature_contribution.json"
    )
    raw = json.loads(fixture.read_text(encoding="utf-8"))

    old_doc = legacy_parse(raw)
    new_doc = new_science.parse_contribution(raw)
    assert new_science.dump_contribution(new_doc) == legacy_dump(old_doc)

    # Bad samples must fail identically in both implementations.
    bad_null = json.loads(fixture.read_text(encoding="utf-8"))
    bad_null["stars"][0]["quantities"][0]["values"][0]["unit"] = None
    bad_mix = json.loads(fixture.read_text(encoding="utf-8"))
    bad_mix["stars"][0]["quantities"][0]["values"][0]["lower_bound"] = "5.0"
    for bad in (bad_null, bad_mix):
        with pytest.raises(ValidationError):
            legacy_parse(bad)
        with pytest.raises(ValidationError):
            new_science.parse_contribution(bad)


def test_audit_quotes_matches_legacy():
    from hvs_catalog.records.evidence_audit import quote_mismatches as legacy_audit

    payload = {
        "stars": [
            {
                "identifiers": [
                    {
                        "value": "HVS1",
                        "evidence": [
                            {"location": "T:p1-b0", "quote": "Exact text"},
                            {"location": "T:p1-b0", "quote": "Exact   text"},
                            {"location": "T:p1-b0", "quote": "In block two"},
                            {"location": "T:p1-b0", "quote": "Nowhere"},
                            {"location": "I:p1-b0"},
                        ],
                    }
                ]
            }
        ]
    }
    text_blocks = {"T:p1-b0": "Exact\ntext", "T:p1-b1": "In block two"}
    legacy_locations = {k: {"text": v} for k, v in text_blocks.items()}

    old = [m.model_dump() for m in legacy_audit(payload, legacy_locations)]
    new = [m.model_dump() for m in new_science.audit_quotes(payload, text_blocks)]
    assert new == old


def test_normalize_catalog_identifier_matches_legacy():
    from hvs_catalog.records.identifiers import (
        normalize_catalog_identifier as legacy_normalize,
    )

    samples = [
        "Gaia source ID 0123456789012345678",
        " Gaia\tDR2  designation 0123456789012345678 ",
        "APOGEE DR17 ID 2M01234567+1234567",
        "SDSS DR10 name J012345.00-123456.0",
        "LAMOST designation J012345.00+123456.0",
        "0123456789012345678",
        "Gaia ID 123",
        "gaia ID 0123456789012345678",
        "LAMOST-HVS5",
        "HVS1",
        "US 708",
        "SDSS ID J012345.00+123456.0-A",
    ]
    for raw in samples:
        assert new_science.normalize_catalog_identifier(raw) == legacy_normalize(raw)
