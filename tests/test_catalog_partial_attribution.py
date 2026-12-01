"""Per-value decisions remain bound to original extraction paths until sign-off."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_catalog_inputs_units_identity import _qty, _star, _write_paper

from hvs_catalog.catalog import CatalogError, bind_review, build_catalog, select_papers
from hvs_catalog.catalog.models import AttributionPaper
from hvs_catalog.catalog.review import load_review_dir, review_fingerprint

PAPER = "2601.00001v1"
OWN = "/stars/0/quantities/0/values/0"
EXCEPTION = "/stars/0/quantities/1/values/0"
REMAINING = "/stars/0/quantities/2/values/0"
WITHDRAWN = "/stars/0/quantities/3/values/0"


def test_partial_review_preserves_decisions_and_blocks_release(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["Demo"],
                [
                    _qty("ra", value="1", unit="deg"),
                    _qty("distance", value="2", unit="kpc"),
                    _qty("radial_velocity", value="3", unit="km/s"),
                    _qty("proper_motion_ra", value="4", unit="mas/yr"),
                ],
            )
        ],
    )
    selection = select_papers(results, tmp_path / "selection.json")
    directory = tmp_path / "review"
    directory.mkdir()
    entry = {
        "paper": PAPER,
        "complete": False,
        "reviewed_own": {OWN: "Observed directly."},
        "exceptions": [
            {
                "path": EXCEPTION,
                "attribution": "mismatch",
                "reason": "Different definition.",
            }
        ],
    }
    approved = "2026-12-01 Maintainer"
    attributions = {
        "method": "Check fixed PDF.",
        "approved": approved,
        "papers": [entry],
    }
    path = directory / "attributions.json"
    path.write_text(json.dumps(attributions))
    (directory / "corrections.json").write_text(
        json.dumps(
            {
                "corrections": [
                    {
                        "id": "withdraw-example",
                        "path": PAPER + "#" + WITHDRAWN,
                        "action": "withdraw",
                        "evidence": [
                            {
                                "page": 1,
                                "location": "Table 1",
                                "quote": "No measurement",
                            }
                        ],
                        "reason": "Absent from source table.",
                        "approved": approved,
                    }
                ]
            }
        )
    )
    bind_review(directory, selection)
    catalog = tmp_path / "draft"
    _, queue = build_catalog(
        selection, catalog, data_version="v1", review_dir=directory
    )
    (item,) = queue.items
    assert item["kind"] == "unreviewed_paper"
    assert item["review_state"] == "partial"
    assert item["reviewed_values"] == 2
    assert item["remaining_values"] == 1
    assert item["remaining_paths"] == [REMAINING]
    science = json.loads((catalog / "stars/demo.json").read_text())
    values = {q["quantity"]: q["values"][0] for q in science["quantities"]}
    assert values["ra"]["attribution_reason"] == "Observed directly."
    assert values["distance"]["attribution"] == "mismatch"
    assert "attribution_reason" not in values["radial_velocity"]
    assert "proper_motion_ra" not in values
    release = tmp_path / "release"
    with pytest.raises(CatalogError, match="Release blocked"):
        build_catalog(
            selection, release, data_version="v1", review_dir=directory, release=True
        )
    assert not release.exists()

    # Even if the last path is approved, whole-paper sign-off remains explicit.
    catalog = tmp_path / "partial"
    entry["reviewed_own"][REMAINING] = "The authors measured this velocity."
    path.write_text(json.dumps(attributions))
    _, queue = build_catalog(
        selection, catalog, data_version="v1", review_dir=directory
    )
    assert queue.items[0]["remaining_paths"] == []
    assert queue.counts.pending == 1

    entry["complete"] = True
    path.write_text(json.dumps(attributions))
    fingerprint = review_fingerprint(load_review_dir(directory))
    bind_review(directory, selection)
    assert "complete" not in json.loads(path.read_text())["papers"][0]
    assert review_fingerprint(load_review_dir(directory)) == fingerprint
    _, queue = build_catalog(
        selection, release, data_version="v1", review_dir=directory, release=True
    )
    assert queue.counts.pending == 0

    catalog = tmp_path / "stale"
    entry["reviewed_own"]["/stars/0/quantities/20/values/0"] = "Missing row."
    path.write_text(json.dumps(attributions))
    _, queue = build_catalog(
        selection, catalog, data_version="v1", review_dir=directory
    )
    assert {item["kind"] for item in queue.items} == {
        "stale_attribution",
        "unreviewed_paper",
    }
    science = json.loads((catalog / "stars/demo.json").read_text())
    assert all(
        v["attribution"] == "own" for q in science["quantities"] for v in q["values"]
    )


def test_legacy_review_and_partial_path_validation():
    original = {"paper": PAPER, "exceptions": []}
    assert (
        AttributionPaper.model_validate(original).model_dump(exclude_none=True)
        == original
    )
    with pytest.raises(ValidationError, match="cannot also have an exception"):
        AttributionPaper(
            paper=PAPER,
            complete=False,
            reviewed_own={OWN: "Own."},
            exceptions=[{"path": OWN, "attribution": "cited", "reason": "Cited."}],
        )
    with pytest.raises(ValidationError, match="pattern"):
        AttributionPaper(paper=PAPER, complete=False, reviewed_own={"/bad": "Own."})
