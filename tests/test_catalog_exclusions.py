"""Object exclusion retains the source and its original indices throughout the build."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from test_catalog_inputs_units_identity import _qty, _star, _write_paper
from test_catalog_review import _write_json

from hvs_catalog.catalog import (
    CatalogError,
    bind_review,
    build_catalog,
    fetch_simbad,
    select_papers,
    verify_catalog,
)

PAPER = "2601.00001v1"


def _exclusion(index: int) -> dict:
    return {
        "id": f"galaxy-{index}",
        "node": f"{PAPER}#/stars/{index}",
        "evidence": [{"page": 1, "location": "Table 1", "quote": "Galaxy"}],
        "reason": "The row describes a galaxy.",
        "approved": "2026-12-01 Maintainer",
    }


def test_object_exclusion_keeps_original_indices_and_verifiable_paper(tmp_path: Path):
    results = tmp_path / "results"
    folder = _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(["HD 10001"], [_qty("distance", value="6", unit="unknown")]),
            _star(["HD 10002"], [_qty("distance", value="3", unit="kpc")]),
        ],
    )
    review = tmp_path / "review"
    _write_json(review / "corrections.json", {"excluded_objects": [_exclusion(0)]})
    selection = select_papers(results, tmp_path / "selection.json")
    assert bind_review(review, selection)["papers"] == 1
    out = tmp_path / "catalog"
    manifest, queue = build_catalog(
        selection, out, data_version="v1", review_dir=review
    )
    assert manifest.counts.model_dump() == {
        "papers": 1,
        "stars": 1,
        "source_records": 1,
        "values": 1,
    }
    assert queue.diagnostics.unstandardized_values == []
    assert [item["id"] for item in queue.items] == [PAPER]
    assert (
        fetch_simbad(selection, tmp_path / "cache", review_dir=review, dry_run=True)[
            "groups"
        ]
        == 1
    )
    index = json.loads((out / "papers/index.json").read_bytes())
    entry = index["papers"][PAPER]
    assert (out / entry["science"]["path"]).read_bytes() == (
        folder / "literature_contribution.json"
    ).read_bytes()
    assert entry["excluded_objects"] == [
        {
            **_exclusion(0),
            "science_sha256": hashlib.sha256(
                (folder / "literature_contribution.json").read_bytes()
            ).hexdigest(),
            "pdf_sha256": hashlib.sha256(PAPER.encode()).hexdigest(),
        }
    ]
    star_entry = json.loads((out / "stars/index.json").read_bytes())["stars"][0]
    star = json.loads((out / star_entry["file"]["path"]).read_bytes())
    assert star["sources"][PAPER]["records"] == ["/stars/1"]
    assert verify_catalog(out) == manifest

    # Re-hash tampered metadata so verification exercises coverage, beyond file hashes.
    entry["excluded_objects"][0]["node"] = f"{PAPER}#/stars/1"
    _write_json(out / "papers/index.json", index)
    mf = json.loads((out / "manifest.json").read_bytes())
    mf["papers"]["sha256"] = hashlib.sha256(
        (out / "papers/index.json").read_bytes()
    ).hexdigest()
    _write_json(out / "manifest.json", mf)
    with pytest.raises(CatalogError, match="source star records"):
        verify_catalog(out)


def test_all_objects_excluded_can_release_and_stale_exclusion_cannot(tmp_path: Path):
    results = tmp_path / "results"
    _write_paper(results, "2601.00001", "v1", [_star(["Galaxya"])])
    selection = select_papers(results, tmp_path / "selection.json")
    review = tmp_path / "review"
    _write_json(review / "corrections.json", {"excluded_objects": [_exclusion(0)]})
    bind_review(review, selection)
    out = tmp_path / "catalog"
    manifest, queue = build_catalog(
        selection, out, data_version="v1", review_dir=review, release=True
    )
    assert manifest.counts.papers == 1
    assert (
        manifest.counts.stars
        == manifest.counts.values
        == manifest.counts.source_records
        == 0
    )
    assert queue.counts.pending == 0
    bindings = json.loads((review / "bindings.json").read_bytes())
    bindings["papers"][0]["pdf_sha256"] = "f" * 64
    _write_json(review / "bindings.json", bindings)
    out2 = tmp_path / "new"
    with pytest.raises(CatalogError, match="Release blocked"):
        build_catalog(
            selection, out2, data_version="v2", review_dir=review, release=True
        )
    queue2 = json.loads((tmp_path / "new.queue.json").read_bytes())
    assert {(i["kind"], i["id"]) for i in queue2["items"]} == {
        ("stale_decision", "galaxy-0"),
        ("unreviewed_paper", PAPER),
    }


def test_simbad_decision_for_excluded_object_stays_pending_without_fetch(
    tmp_path: Path,
):
    results = tmp_path / "results"
    _write_paper(results, "2601.00001", "v1", [_star(["HD 10001"])])
    selection = select_papers(results, tmp_path / "selection.json")
    review = tmp_path / "review"
    _write_json(review / "corrections.json", {"excluded_objects": [_exclusion(0)]})
    _write_json(
        review / "identity.json",
        {
            "decisions": [
                {
                    "id": "old-match",
                    "type": "simbad",
                    "groups": [[f"{PAPER}#/stars/0"]],
                    "action": "approve",
                    "main_id": "HD 10001",
                    "evidence": [{"paper": PAPER, "location": "Table 1"}],
                    "reason": "Previous match.",
                    "approved": "2026-12-01 Maintainer",
                }
            ]
        },
    )
    assert bind_review(review, selection)["responses"] == 0
    plan = fetch_simbad(selection, tmp_path / "cache", review_dir=review, dry_run=True)
    assert plan["groups"] == plan["identifier_queries"] == 0
    _, queue = build_catalog(
        selection, tmp_path / "catalog", data_version="v1", review_dir=review
    )
    (item,) = queue.items
    assert (item["id"], item["kind"], item["status"]) == (
        "old-match",
        "stale_decision",
        "pending",
    )
