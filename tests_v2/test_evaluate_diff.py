"""Run both evaluators on the same synthetic science and pin every intentional delta."""

import copy
import json
from pathlib import Path

import pytest
from _evaluate import make_gold, manifest, paper, star

from hvs_catalog.evaluation.gold_compare import compare_annotations
from hvs_catalog.evaluation.scoring import score_batch
from hvs_catalog.evaluation.scoring.models import GoldReference, Prediction, ScoringPlan
from hvs_catalog.records.rules import current_rules_ref
from hvs_v2.evaluate import compare_gold, score_manifest

CASES = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "tests/fixtures/scoring/numeric_cases.json"
    ).read_text()
)
DROPPED = {
    "exponent-typesetting",
    "empty-unit-absent",
    "unit-escaped-power",
    "degree-symbol",
    "error-unit-roles",
    "inline-error-unit",
    "literal-upper-inclusion",
    "literal-lower-strict",
    "explicit-condition-inclusion",
    "literal-condition-inequality",
    "explicit-condition-approximate",
    "literal-condition-approximate",
    "spaced-integer",
    "fraction-unit",
    "percent-unit",
    "colon-ra-format-label",
    "colon-dec-format-label",
}


def old_score(entry):
    gold = json.loads((Path(entry["gold"]) / "annotation.json").read_text())
    gold["metadata"]["rules"] = current_rules_ref()
    pdf = gold["metadata"]["material"]["sha256"]
    pred = json.loads(
        (Path(entry["result"]) / "literature_contribution.json").read_text()
    )
    plan = ScoringPlan(
        papers=[entry["arxiv_id"]], program={"version": "test", "sha256": "0" * 64}
    )
    prediction = Prediction(
        content=pred,
        rules=current_rules_ref(),
        materials={"files": [{"role": "pdf", "sha256": pdf}], "material_sha256": pdf},
        scope="full",
        delivered=True,
        format_valid=True,
        completion="complete",
        execution_state="complete",
    )
    return (
        score_batch(plan, [GoldReference.model_validate(gold)], [prediction])
        .papers[0]
        .model_dump()
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_all_numeric_cases(tmp_path, case):
    q = case["quantity"]
    entry = paper(
        tmp_path,
        [star(["A"], [case["gold"]], quantity=q)],
        [star(["A"], [case["prediction"]], quantity=q, prediction=True)],
    )
    old = old_score(entry)
    new = score_manifest(manifest(tmp_path, [entry]), tmp_path / "out")["papers"][0]
    assert (
        new["l0"] == old["l0"]
        and new["l1"] == old["l1"]
        and new["roster_details"] == old["roster_details"]
    )
    assert old["l2"]["correct"] == case["correct"]
    if case["id"] in DROPPED:
        assert old["l2"]["correct"] == 1
        assert new["l2"] == {
            "correct": 0,
            "predicted": 1,
            "gold": 1,
            "precision": 0,
            "recall": 0,
            "f1": 0,
        }
    else:
        assert new["l2"] == old["l2"]


@pytest.mark.parametrize(
    "gold,pred,loc,quote,old_tp,new_tp",
    [
        ("e\u0301−x  y", "é–x y", None, None, 1, 1),
        ("A", "a", None, None, 0, 0),
        ("33", "HVS 33", "HVS column", None, 1, 0),
        (
            "123456789012345",
            "Gaia DR3 123456789012345",
            "Gaia DR3 Source ID column",
            None,
            1,
            0,
        ),
        (
            "Gaia DR3 123456789012345",
            "123456789012345",
            None,
            "Gaia DR3 123456789012345",
            1,
            0,
        ),
        ("Obj (a.k.a. Other)", "Other", None, None, 1, 0),
        (
            "Gaia DR3 Source ID 123456789012345",
            "Gaia DR3 123456789012345",
            None,
            None,
            1,
            0,
        ),
    ],
)
def test_identity_changes(tmp_path, gold, pred, loc, quote, old_tp, new_tp):
    e = paper(
        tmp_path,
        [star([gold], location=loc)],
        [star([pred], prediction=True, quote=quote)],
    )
    assert old_score(e)["l1"]["tp"] == old_tp
    assert (
        score_manifest(manifest(tmp_path, [e]), tmp_path / "out")["micro"]["l1"]["tp"]
        == new_tp
    )


@pytest.mark.parametrize(
    "q,left,right,old_correct,new_correct",
    [
        (
            "distance",
            {"value": "8", "condition": "Approximate measurement"},
            {"value": "8"},
            0,
            1,
        ),
        (
            "distance",
            {"upper_bound": "<= 8"},
            {"upper_bound": "8", "upper_inclusive": True},
            1,
            0,
        ),
        ("ra", {"value": "04 : 38 : 12.8"}, {"value": "04:38:12.8"}, 1, 1),
        (
            "ra",
            {"value": "8", "unit": "deg ± mas"},
            {"value": "8", "unit": "deg±mas"},
            1,
            1,
        ),
        (
            "ra",
            {"value": "8", "unit": "deg ± deg"},
            {"value": "8", "unit": "deg"},
            1,
            1,
        ),
        (
            "ra",
            {"value": "8", "unit": "deg ± mas"},
            {"value": "8", "unit": "deg"},
            0,
            0,
        ),
        (
            "distance",
            {"value": "8", "error": "±-0.04"},
            {"value": "8", "error": "0.04"},
            0,
            0,
        ),
        (
            "bound_probability",
            {"value": "0.5", "unit": "dimensionless"},
            {"value": "0.5"},
            1,
            1,
        ),
        (
            "unbound_probability",
            {"value": "0.5", "unit": "DIMENSIONLESS"},
            {"value": "0.5"},
            0,
            1,
        ),
        ("distance", {"value": "8", "unit": "dimensionless"}, {"value": "8"}, 0, 0),
        ("distance", {"upper_bound": "about 8"}, {"upper_bound": "≈8"}, 1, 1),
        ("distance", {"lower_bound": "approximately 8"}, {"lower_bound": "~8"}, 1, 1),
        *(
            (
                "distance",
                {"value": "1", "unit": slash},
                {"value": "1", "unit": power + suffix},
                1,
                1,
            )
            for slash, power in (("km/s", "km s"), ("mas/yr", "mas yr"))
            for suffix in ("^-1", "-1", "^{-1}", "⁻¹")
        ),
        *(
            ("bound_probability", {"value": "1"}, {"value": "1", "unit": unit}, 1, 0)
            for unit in (
                "dimensionless (probability)",
                "dimensionless (fraction)",
                "(dimensionless)",
                "probability",
                "probability (fraction)",
                "probability (dimensionless)",
                "fraction",
                "1",
                "—",
                "-",
            )
        ),
        (
            "bound_probability",
            {"value": "50", "unit": "percent"},
            {"value": "50", "unit": "%"},
            1,
            0,
        ),
        (
            "bound_probability",
            {"value": "50%", "unit": "%"},
            {"value": "50", "unit": "%"},
            1,
            0,
        ),
        (
            "radial_velocity",
            {"value": "1", "unit": r"\mathrm{km\,s^{-1}}"},
            {"value": "1", "unit": "km/s"},
            1,
            0,
        ),
    ],
)
def test_approved_formats_and_retired_exceptions(
    tmp_path, q, left, right, old_correct, new_correct
):
    e = paper(
        tmp_path,
        [star(["A"], [left], quantity=q)],
        [star(["A"], [right], quantity=q, prediction=True)],
    )
    assert old_score(e)["l2"]["correct"] == old_correct
    assert (
        score_manifest(manifest(tmp_path, [e]), tmp_path / "out")["micro"]["l2"][
            "correct"
        ]
        == new_correct
    )


def test_compare_change_structure_matches_legacy(tmp_path):
    refs = []
    old = []
    for i, names in enumerate((["A", "Old"], ["A", "New"])):
        folder = tmp_path / str(i)
        doc = make_gold(
            folder,
            stars=[
                star(
                    [name],
                    [{"value": "8", "condition": f"model {i}"}],
                    location=f"Table {i}",
                )
                for name in names
            ],
        )
        doc["notes"] = [str(i)]
        (folder / "annotation.json").write_text(json.dumps(doc))
        refs.append(folder)
        legacy = copy.deepcopy(doc)
        legacy["metadata"]["rules"] = current_rules_ref()
        path = tmp_path / f"old-{i}.json"
        path.write_text(json.dumps(legacy))
        old.append(path)
    before = compare_annotations(*old)
    after = compare_gold(*refs)
    for key in ("matches", "unmatched_before", "unmatched_after", "changes"):
        assert after[key] == before[key]
