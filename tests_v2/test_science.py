"""Black-box behavioral tests for hvs_v2.science."""

from __future__ import annotations

import copy
import itertools
import json
import re
from pathlib import Path

import pytest
from _arch import assert_allowed_imports
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from hvs_v2.science import (
    ArtifactRef,
    AuditMetadata,
    EvidenceAudit,
    LiteratureContribution,
    LiteratureValue,
    QuoteMismatch,
    RulesError,
    audit_quotes,
    dump_contribution,
    load_rules,
    normalize_catalog_identifier,
    parse_contribution,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIPPED_SCIENCE_RULES_MD = REPO_ROOT / "docs" / "science-rules.md"
SAMPLE_CONTRIBUTION_FIXTURE = (
    REPO_ROOT / "tests" / "fixtures" / "literature_contribution.json"
)
TEXT_EVIDENCE = [{"location": "T:p3-b1", "quote": "A fictional reported measurement."}]
IMAGE_EVIDENCE = [{"location": "I:p4-b2"}]

EXPECTED_RULE_IDS = ("S01", "S02", "S03", "S04")
EXPECTED_QUANTITY_IDS = (
    "ra",
    "dec",
    "distance",
    "parallax",
    "proper_motion_ra",
    "proper_motion_dec",
    "radial_velocity",
    "galactocentric_radius",
    "galactic_rest_frame_velocity",
    "bound_probability",
    "unbound_probability",
)

MINIMAL_VALID_RULES_TOML = """
version = 1
title = "Test rules"

[[rules]]
id = "S01"
title = "First"
text = "Rule one."

[[rules]]
id = "S02"
title = "Second"
text = "Rule two."

[[rules]]
id = "S03"
title = "Third"
text = '''Before table.

{{quantity_table}}

After table.'''

[[rules]]
id = "S04"
title = "Fourth"
text = "Rule four."

[[quantities]]
ids = ["ra"]
definition = "Right ascension."
common_units = "`deg`"

[[quantities]]
ids = ["proper_motion_ra", "proper_motion_dec"]
definition = "Proper motion | components."
common_units = "`mas/yr`"
""".strip()


def test_shipped_rules_load_with_v1_and_expected_vocabulary():
    rules = load_rules()
    assert rules.fingerprint.version == 1
    assert re.fullmatch(r"[0-9a-f]{64}", rules.fingerprint.sha256)
    assert tuple(r.id for r in rules.rules) == EXPECTED_RULE_IDS
    assert rules.quantity_ids == EXPECTED_QUANTITY_IDS
    assert rules.rule("S03").id == "S03"
    with pytest.raises(KeyError):
        rules.rule("S99")


def test_shipped_rules_markdown_matches_docs_and_has_no_metadata_noise():
    rules = load_rules()
    rendered = rules.render_markdown()
    assert rendered == SHIPPED_SCIENCE_RULES_MD.read_text(encoding="utf-8")
    assert not re.search(r"[\u3400-\u9fff]", rendered)
    assert "{{quantity_table}}" not in rendered
    assert rendered.count("| Quantity | Definition | Common units |") == 1
    assert "| `proper_motion_ra`, `proper_motion_dec` |" in rendered
    assert "| `bound_probability`, `unbound_probability` |" in rendered


def test_markdown_table_escapes_pipes_and_newlines():
    rules = load_rules(MINIMAL_VALID_RULES_TOML)
    table = rules.render_quantity_table()
    assert r"Proper motion \| components." in table
    rendered = rules.render_markdown()
    assert rendered.startswith("<!-- Generated -->\n# Test rules\n")
    assert "## 3. Third" in rendered
    assert "{{quantity_table}}" not in rendered


def test_fingerprint_tracks_scientific_content_not_formatting():
    baseline = load_rules(MINIMAL_VALID_RULES_TOML)
    reformatted = (
        "# Comment line that does not affect science\n\n"
        + MINIMAL_VALID_RULES_TOML.replace("[[rules]]", "\n# rule block\n[[rules]]")
        .replace("[[quantities]]", "\n# quantity block\n[[quantities]]")
        .replace(" = ", "   =   ")
        + "\n# Trailing comment\n"
    )
    assert load_rules(reformatted).fingerprint == baseline.fingerprint

    changed_wording = MINIMAL_VALID_RULES_TOML.replace("Rule one.", "Rule 1.")
    assert load_rules(changed_wording).fingerprint.sha256 != baseline.fingerprint.sha256

    changed_unit = MINIMAL_VALID_RULES_TOML.replace("`deg`", "`rad`")
    assert load_rules(changed_unit).fingerprint.sha256 != baseline.fingerprint.sha256

    changed_version = MINIMAL_VALID_RULES_TOML.replace("version = 1", "version = 2", 1)
    bumped = load_rules(changed_version)
    assert bumped.fingerprint.version == 2
    assert bumped.fingerprint.sha256 != baseline.fingerprint.sha256


@pytest.mark.parametrize(
    ("find", "replace"),
    [
        ("version = 1", 'version = "1"'),
        ("version = 1", "version = 0"),
        ("version = 1", "version = true"),
        ("version = 1", ""),
        ('title = "Test rules"', 'title = "   "'),
        ('title = "Test rules"', ""),
        ('id = "S04"', 'id = "S03"'),
        ('id = "S02"', 'id = "S09"'),
        ("{{quantity_table}}", ""),
        ("{{quantity_table}}", "{{quantity_table}}\n{{quantity_table}}"),
        ("Rule one.", "Rule one.\n{{quantity_table}}"),
        ('ids = ["ra"]', "ids = []"),
        ('ids = ["ra"]', 'ids = ["proper_motion_ra"]'),
        ('definition = "Right ascension."', 'definition = ""'),
        ('common_units = "`deg`"', 'common_units = "  "'),
        ("version = 1", "version = 1\nformat_version = 4"),
        ("version = 1", 'version = 1\ninstruction_language = "en"'),
    ],
)
def test_invalid_rules_toml_is_rejected_with_english_error(find, replace):
    broken = MINIMAL_VALID_RULES_TOML.replace(find, replace, 1)
    with pytest.raises(RulesError) as exc_info:
        load_rules(broken)
    assert not re.search(r"[\u3400-\u9fff]", str(exc_info.value))


def _sample_contribution() -> dict:
    return json.loads(SAMPLE_CONTRIBUTION_FIXTURE.read_text(encoding="utf-8"))


def test_contribution_round_trip_preserves_unicode_and_omits_absent_fields():
    raw = _sample_contribution()
    parsed = parse_contribution(raw)
    assert parsed == parse_contribution(json.dumps(raw))
    assert parsed == parse_contribution(json.dumps(raw).encode("utf-8"))

    dumped = dump_contribution(parsed)
    assert json.loads(dumped) == raw
    assert list(json.loads(dumped)) == ["metadata", "stars", "notes"]
    assert "null" not in dumped
    assert "±" in dumped and "≤" in dumped and "7.0–9.0" in dumped
    assert dumped.endswith("\n")


@pytest.mark.parametrize(
    "value_fields",
    [
        {"value": "-0.000"},
        {"value": "12:03:04.500", "unit": "h:m:s"},
        {"value": "≈ 1.20 × 10³", "error": "± 0.10 × 10³"},
        {"value": "8.20", "lower_error": "-0.60", "upper_error": "+0.80"},
        {"value": "8.20", "lower_error": "-0.60"},
        {"value": "8.20", "upper_error": "+0.80"},
        {"lower_bound": "5.0"},
        {"lower_bound": "5.0", "lower_inclusive": False},
        {"upper_bound": "10.0", "upper_inclusive": True},
        {"lower_bound": "7.0", "upper_bound": "9.0"},
        {
            "lower_bound": "7.0",
            "upper_bound": "9.0",
            "lower_inclusive": True,
            "upper_inclusive": False,
        },
        {"lower_bound": "2 × R", "upper_bound": "R"},
    ],
)
def test_contribution_numeric_forms_preserve_raw_strings(value_fields):
    doc = _sample_contribution()
    entry = {**value_fields, "evidence": TEXT_EVIDENCE + IMAGE_EVIDENCE}
    doc["stars"][0]["quantities"][0]["values"] = [entry]
    parsed = parse_contribution(doc)
    dumped = dump_contribution(parsed)
    assert json.loads(dumped)["stars"][0]["quantities"][0]["values"][0] == entry
    assert "null" not in dumped


def test_all_256_numeric_component_combinations_match_rules_and_json_schema():
    schema_validator = Draft202012Validator(LiteratureValue.model_json_schema())
    components = (
        "value",
        "error",
        "lower_error",
        "upper_error",
        "lower_bound",
        "upper_bound",
        "lower_inclusive",
        "upper_inclusive",
    )
    for mask in itertools.product((False, True), repeat=len(components)):
        fields = {k for k, on in zip(components, mask, strict=True) if on}
        payload = {k: False if k.endswith("inclusive") else "1.0" for k in fields}
        payload["evidence"] = TEXT_EVIDENCE
        has_point = fields & {"value", "lower_bound", "upper_bound"} == {"value"}
        has_bound = bool(fields & {"lower_bound", "upper_bound"}) and not (
            fields & {"value", "error", "lower_error", "upper_error"}
        )
        mixed_err = "error" in fields and bool(fields & {"lower_error", "upper_error"})
        orphan_inc = any(
            f"{side}_inclusive" in fields and f"{side}_bound" not in fields
            for side in ("lower", "upper")
        )
        expected = (has_point or has_bound) and not mixed_err and not orphan_inc
        assert schema_validator.is_valid(payload) == expected, fields
        if expected:
            parsed = LiteratureValue.model_validate(payload)
            assert parsed.model_dump(mode="json") == payload
        else:
            with pytest.raises(ValidationError):
                LiteratureValue.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    [
        "value",
        "error",
        "lower_error",
        "upper_error",
        "lower_bound",
        "upper_bound",
        "lower_inclusive",
        "upper_inclusive",
        "unit",
        "condition",
    ],
)
def test_contribution_rejects_null_optional_fields(field):
    doc = _sample_contribution()
    doc["stars"][0]["quantities"][0]["values"][0][field] = None
    with pytest.raises(ValidationError):
        parse_contribution(doc)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d["stars"][0]["quantities"][0]["values"][0].update({"value": 12.3}),
        lambda d: d["stars"][0]["quantities"][0]["values"][0].update({"value": ""}),
        lambda d: d["stars"][0]["quantities"][0]["values"][0].update(
            {"extra_field": "x"}
        ),
        lambda d: d["stars"][0]["quantities"][0].update({"quantity": "rv"}),
        lambda d: d["stars"][0]["contribution_type"].update({"value": "discovery"}),
        lambda d: d["metadata"].update({"arxiv_id": "2601.99999v1"}),
        lambda d: d["metadata"].update({"version": "v0"}),
        lambda d: d["stars"][0]["identifiers"][0].update({"evidence": []}),
        lambda d: d["stars"][0]["identifiers"][0].update(
            {"evidence": [{"location": "p3-b1", "quote": "missing prefix"}]}
        ),
        lambda d: d["stars"][0]["identifiers"][0].update(
            {"evidence": [{"location": "I:p3-b1", "quote": "image cannot have quote"}]}
        ),
        lambda d: d.update({"notes": [""]}),
        lambda d: d.update({"notes": "not-a-list"}),
        lambda d: d.pop("notes"),
    ],
)
def test_contribution_rejects_malformed_inputs(mutator):
    doc = _sample_contribution()
    mutator(doc)
    with pytest.raises(ValidationError):
        parse_contribution(doc)


@pytest.mark.parametrize("raw", ["{", "[]", "null", "1", '"text"'])
def test_contribution_rejects_invalid_json_roots(raw):
    with pytest.raises(ValidationError):
        parse_contribution(raw)


def test_contribution_accepts_all_canonical_quantities_and_empty_collections():
    doc = _sample_contribution()
    template = copy.deepcopy(doc["stars"][0]["quantities"][0])
    doc["stars"][0]["quantities"] = [
        {**copy.deepcopy(template), "quantity": qid}
        for qid in load_rules().quantity_ids
    ]
    parsed = parse_contribution(doc)
    assert (
        tuple(q.quantity for q in parsed.stars[0].quantities) == EXPECTED_QUANTITY_IDS
    )

    doc["stars"] = []
    doc["notes"] = []
    assert parse_contribution(doc).stars == []


def test_dump_revalidates_mutated_lists_and_assignment_rejects_null():
    parsed = parse_contribution(_sample_contribution())
    parsed.stars[0].identifiers.clear()
    with pytest.raises(ValidationError):
        dump_contribution(parsed)

    val = LiteratureValue(value="1.0", evidence=TEXT_EVIDENCE)
    val.unit = "kpc"
    with pytest.raises(ValidationError):
        val.unit = None
    assert isinstance(
        parse_contribution(_sample_contribution()), LiteratureContribution
    )


@pytest.mark.parametrize(
    ("quote", "expected_reason"),
    [
        ("A and B", "whitespace_difference"),
        ("Other block", "exact_match_elsewhere"),
        ("Changed 530", "unknown"),
        ("AandB", "unknown"),
        ("a and B", "unknown"),
        (" ", "unknown"),
    ],
)
def test_audit_quotes_classifies_literally_without_mutating_inputs(
    quote, expected_reason
):
    blocks = {
        "T:p1-b0": "A\nand\tB" if quote == " " else "A\nand\tB; Changed 520",
        "T:p1-b1": "OtherBlock" if quote == " " else "Other block",
        "I:p1-b1": quote,
    }
    payload = {"evidence": [{"location": "T:p1-b0", "quote": quote}]}
    snapshot = copy.deepcopy((payload, blocks))

    mismatches = audit_quotes(payload, blocks)
    assert mismatches == [
        QuoteMismatch(
            result_path="/evidence/0",
            location="T:p1-b0",
            quote=quote,
            reason=expected_reason,
        )
    ]
    assert (payload, blocks) == snapshot


def test_audit_quotes_accepts_contribution_skips_exact_and_images_and_escapes_pointers():
    doc = _sample_contribution()
    doc["stars"][0]["identifiers"][0]["evidence"] = [
        {"location": "T:p1-b0", "quote": "Exact verbatim quote."},
        {"location": "I:p1-b1"},
    ]
    doc["stars"][0]["quantities"][0]["values"][0]["evidence"] = [
        {"location": "T:p1-b0", "quote": "Exact  verbatim\nquote."},
    ]
    parsed = parse_contribution(doc)
    blocks = {"T:p1-b0": "Exact verbatim quote.", "T:p2-b0": "Elsewhere."}

    mismatches = audit_quotes(parsed, blocks)
    assert mismatches == [
        QuoteMismatch(
            result_path="/stars/0/quantities/0/values/0/evidence/0",
            location="T:p1-b0",
            quote="Exact  verbatim\nquote.",
            reason="whitespace_difference",
        )
    ]

    # RFC 6901 pointer escaping for keys containing '~' and '/'.
    special = {"a/b~c": {"location": "T:p1-b0", "quote": "Missing"}}
    assert audit_quotes(special, blocks)[0].result_path == "/a~1b~0c"


def test_evidence_audit_model_validates_strictly():
    audit = EvidenceAudit(
        metadata=AuditMetadata(
            arxiv_id="2601.12345",
            arxiv_version="v1",
            result_ref=ArtifactRef(
                path="literature_contribution.json",
                sha256="a" * 64,
            ),
        ),
        quote_mismatches=[],
    )
    assert audit.metadata.result_ref.path == "literature_contribution.json"
    with pytest.raises(ValidationError):
        EvidenceAudit.model_validate(
            {
                "metadata": {
                    "arxiv_id": "2601.12345",
                    "arxiv_version": "v1",
                    "result_ref": {
                        "path": "literature_contribution.json",
                        "sha256": "not-a-sha256",
                    },
                },
                "quote_mismatches": [],
            }
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Gaia source ID 0123456789012345678", "Gaia 0123456789012345678"),
        (
            " Gaia\tDR2  designation 0123456789012345678 ",
            "Gaia DR2 0123456789012345678",
        ),
        ("Gaia EDR3 source_id 5912901375001820288", "Gaia EDR3 5912901375001820288"),
        ("APOGEE DR17 ID 2M01234567+1234567", "APOGEE DR17 2M01234567+1234567"),
        ("SDSS DR10 name J012345.00-123456.0", "SDSS DR10 J012345.00-123456.0"),
        ("LAMOST designation J012345.00+123456.0", "LAMOST J012345.00+123456.0"),
    ],
)
def test_normalize_catalog_identifier_cleans_only_explicit_standard_forms(
    raw, expected
):
    assert normalize_catalog_identifier(raw) == expected
    assert normalize_catalog_identifier(expected) == expected


@pytest.mark.parametrize(
    "verbatim",
    [
        "0123456789012345678",
        "ID 0123456789012345678",
        "Gaia ID 123",
        "Gaia DR2 ID ABC",
        "gaia ID 0123456789012345678",
        "Gaia-DR2-0123456789012345678",
        "LAMOST-HVS5",
        "LAMOST HVS-5",
        "HVS1",
        "US 708",
        "ID Star",
        "Star name",
        "APOGEE ID variable",
        "Other Survey ID 0123456789012345678",
        "SDSS ID j012345.00+123456.0",
        "SDSS ID J012345.00+123456.0-A",
        "J012345.00−123456.0",
    ],
)
def test_normalize_catalog_identifier_leaves_unknown_and_author_names_untouched(
    verbatim,
):
    assert normalize_catalog_identifier(verbatim) == verbatim


def test_science_module_has_zero_upstream_hvs_dependencies():
    assert_allowed_imports(REPO_ROOT / "src" / "hvs_v2" / "science")
