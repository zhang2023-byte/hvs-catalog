"""Tests for 4-file catalog-review inputs, corrections, bind-review, staleness, and queue."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_catalog_inputs_units_identity import _qty, _star, _write_paper

from hvs_catalog.catalog import (
    CatalogError,
    bind_review,
    load_papers,
    select_papers,
)
from hvs_catalog.catalog.review import ReviewEngine, load_review_dir
from hvs_catalog.catalog.units import standardize_paper


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def test_review_dir_rejects_unexpected_json_and_handles_missing_dir(
    tmp_path: Path,
) -> None:
    # Missing review_dir -> empty review
    parts = load_review_dir(None)
    assert parts.bindings is None
    assert parts.attributions is None
    assert parts.identity is None
    assert parts.corrections is None

    bad_dir = tmp_path / "review"
    _write_json(bad_dir / "papers.json", {"format_version": 1})
    with pytest.raises(CatalogError, match="Unexpected review file"):
        load_review_dir(bad_dir)


def test_bind_review_fills_missing_without_overwriting_and_supports_explicit_refresh(
    tmp_path: Path,
) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [_star(["HVS1"], [_qty("radial_velocity", value="500", unit="km/s")])],
    )
    _write_paper(
        results,
        "2601.00002",
        "v1",
        [_star(["HVS1"], [_qty("radial_velocity", value="510", unit="km/s")])],
    )
    sel_path = tmp_path / "selection.json"
    sel = select_papers(results, sel_path)

    review_dir = tmp_path / "review"
    _write_json(
        review_dir / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [{"paper": "2601.00001v1"}],
        },
    )
    _write_json(
        review_dir / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "merge-001",
                    "type": "merge",
                    "label": "HVS1",
                    "groups": [["2601.00001v1#/stars/0"], ["2601.00002v1#/stars/0"]],
                    "reason": "Same star.",
                    "evidence": [
                        {
                            "paper": "2601.00001v1",
                            "location": "T:p1-b0",
                            "quote": "HVS1",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )

    filled = bind_review(review_dir, sel)
    assert filled["papers"] == 2
    assert filled["science"] == 2
    assert filled["pdf"] == 2

    bindings = json.loads((review_dir / "bindings.json").read_text(encoding="utf-8"))
    assert len(bindings["papers"]) == 2
    assert all("science_sha256" in p and "pdf_sha256" in p for p in bindings["papers"])

    # Corrupt existing hash -> default bind_review MUST NOT overwrite it
    old_sha = bindings["papers"][0]["science_sha256"]
    bindings["papers"][0]["science_sha256"] = "0" * 64
    _write_json(review_dir / "bindings.json", bindings)

    filled2 = bind_review(review_dir, sel)
    assert filled2["science"] == 0
    bindings_after = json.loads(
        (review_dir / "bindings.json").read_text(encoding="utf-8")
    )
    assert bindings_after["papers"][0]["science_sha256"] == "0" * 64

    # Explicit refresh_papers updates ONLY the named paper
    filled3 = bind_review(review_dir, sel, refresh_papers=["2601.00001v1"])
    assert filled3["refreshed_papers"] == 1
    bindings_refreshed = json.loads(
        (review_dir / "bindings.json").read_text(encoding="utf-8")
    )
    assert bindings_refreshed["papers"][0]["science_sha256"] == old_sha


def test_corrections_edit_and_withdraw_preserve_original_attribution_indices(
    tmp_path: Path,
) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["SG-HVS3"],
                [
                    _qty("distance", value="999", unit="kpc"),  # will be withdrawn
                    _qty("radial_velocity", value="123", unit="km/s"),  # will be edited
                    _qty(
                        "galactocentric_radius", value="50", unit="kpc"
                    ),  # exception index 2
                ],
            )
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    review_dir = tmp_path / "review"
    _write_json(
        review_dir / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [
                {
                    "paper": "2601.00001v1",
                    "exceptions": [
                        {
                            "path": "/stars/0/quantities/2/values/0",
                            "attribution": "cited",
                            "reason": "Adopted from earlier work.",
                        }
                    ],
                }
            ],
        },
    )
    _write_json(
        review_dir / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "corr-withdraw",
                    "path": "2601.00001v1#/stars/0/quantities/0/values/0",
                    "action": "withdraw",
                    "evidence": [
                        {"page": 2, "location": "Table 1", "quote": "no distance"}
                    ],
                    "reason": "Hallucinated value absent from fixed PDF.",
                    "approved": "2026-11-28 Maintainer",
                },
                {
                    "id": "corr-edit",
                    "path": "2601.00001v1#/stars/0/quantities/1/values/0",
                    "action": "edit",
                    "change": {"value": ["123", "456"]},
                    "evidence": [
                        {"page": 2, "location": "Table 1", "quote": "456 km/s"}
                    ],
                    "reason": "Digit transcription fix.",
                    "approved": "2026-11-28 Maintainer",
                },
            ],
        },
    )
    bind_review(review_dir, sel)
    papers = {p.key: p for p in load_papers(sel)}
    engine = ReviewEngine(review_dir, papers)
    assert not engine.invalid

    # Effective view dropped quantity 0 (distance) and updated radial_velocity to 456
    eff_star = engine.effective["2601.00001v1"].stars[0]
    assert [q.quantity for q in eff_star.quantities] == [
        "radial_velocity",
        "galactocentric_radius",
    ]
    assert eff_star.quantities[0].values[0].value == "456"

    # Original index attribution exception at /quantities/2/values/0 still maps to galactocentric_radius
    standardized = {k: standardize_paper(k, c) for k, c in engine.effective.items()}
    items = list(engine.star_items("2601.00001v1", 0, standardized["2601.00001v1"]))
    by_qty = {qty: item for kind, qty, item in items if kind == "value"}
    assert "distance" not in by_qty
    assert by_qty["radial_velocity"]["value"] == "456"
    assert by_qty["radial_velocity"]["correction"]["decision"] == "corr-edit"
    assert by_qty["radial_velocity"]["attribution"] == "own"
    assert by_qty["galactocentric_radius"]["attribution"] == "cited"
    assert (
        by_qty["galactocentric_radius"]["attribution_reason"]
        == "Adopted from earlier work."
    )


def test_review_validation_errors_and_staleness(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [_star(["HVS1"], [_qty("radial_velocity", value="500", unit="km/s")])],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    papers = {p.key: p for p in load_papers(sel)}

    # Mismatched extracted value in correction raises CatalogError
    bad_rev = tmp_path / "bad_rev"
    _write_json(
        bad_rev / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "bad-edit",
                    "path": "2601.00001v1#/stars/0/quantities/0/values/0",
                    "action": "edit",
                    "change": {"value": ["999", "500"]},
                    "evidence": [{"page": 1, "location": "T1", "quote": "500"}],
                    "reason": "Wrong extracted value.",
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    bind_review(bad_rev, sel)
    with pytest.raises(CatalogError, match="differs from the fixed extraction"):
        ReviewEngine(bad_rev, papers)

    # Stale PDF hash invalidates correction instead of applying it
    stale_rev = tmp_path / "stale_rev"
    _write_json(
        stale_rev / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "stale-edit",
                    "path": "2601.00001v1#/stars/0/quantities/0/values/0",
                    "action": "edit",
                    "change": {"value": ["500", "505"]},
                    "evidence": [{"page": 1, "location": "T1", "quote": "505"}],
                    "reason": "Digit fix.",
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    bind_review(stale_rev, sel)
    b = json.loads((stale_rev / "bindings.json").read_text(encoding="utf-8"))
    b["papers"][0]["pdf_sha256"] = "f" * 64
    _write_json(stale_rev / "bindings.json", b)
    engine = ReviewEngine(stale_rev, papers)
    assert len(engine.invalid) == 1
    assert engine.invalid[0]["kind"] == "stale_decision"
    assert (
        engine.effective["2601.00001v1"].stars[0].quantities[0].values[0].value == "500"
    )


def test_review_cross_file_ids_conflicts_refresh_decision_and_stale_cases(
    tmp_path: Path,
) -> None:
    from hvs_catalog.catalog import (
        SimbadCandidate,
        SimbadQuery,
        SimbadResponse,
        SkyPosition,
        associate_papers,
    )
    from hvs_catalog.catalog.simbad import SimbadCache, resolve_simbad

    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [_star(["HD 10001"], [_qty("radial_velocity", value="500", unit="km/s")])],
    )
    _write_paper(
        results,
        "2601.00002",
        "v1",
        [_star(["HD 10002"], [_qty("radial_velocity", value="510", unit="km/s")])],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    papers = {p.key: p for p in load_papers(sel)}

    # 1. Cross-file duplicate decision id across identity.json and corrections.json fails
    dup_rev = tmp_path / "dup_rev"
    _write_json(
        dup_rev / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "shared-id",
                    "type": "name",
                    "groups": [["2601.00001v1#/stars/0"]],
                    "display_name": "Star One",
                    "reason": "Label.",
                    "evidence": [
                        {"paper": "2601.00001v1", "location": "T1", "quote": "HD 10001"}
                    ],
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    _write_json(
        dup_rev / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "shared-id",
                    "path": "2601.00001v1#/stars/0/quantities/0/values/0",
                    "action": "edit",
                    "change": {"value": ["500", "501"]},
                    "evidence": [{"page": 1, "location": "T1", "quote": "501"}],
                    "reason": "Digit fix.",
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    with pytest.raises(CatalogError, match="Duplicate review decision id across"):
        load_review_dir(dup_rev)

    # 2. Withdraw targeting /identifiers/ is rejected
    bad_withdraw = tmp_path / "bad_withdraw"
    _write_json(
        bad_withdraw / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "w-id",
                    "path": "2601.00001v1#/stars/0/identifiers/0",
                    "action": "withdraw",
                    "evidence": [{"page": 1, "location": "T1", "quote": "HD 10001"}],
                    "reason": "Cannot withdraw identifiers.",
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    with pytest.raises(CatalogError, match="Only a quantity value can be withdrawn"):
        load_review_dir(bad_withdraw)

    # 3. Merge conflicting with separate fails cleanly
    conflict_rev = tmp_path / "conflict_rev"
    _write_json(
        conflict_rev / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "sep-12",
                    "type": "separate",
                    "groups": [["2601.00001v1#/stars/0"], ["2601.00002v1#/stars/0"]],
                    "reason": "Distinct.",
                    "evidence": [
                        {"paper": "2601.00001v1", "location": "T1", "quote": "HD 10001"}
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
                {
                    "id": "merge-12",
                    "type": "merge",
                    "groups": [["2601.00001v1#/stars/0"], ["2601.00002v1#/stars/0"]],
                    "reason": "Same.",
                    "evidence": [
                        {"paper": "2601.00001v1", "location": "T1", "quote": "HD 10001"}
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
            ],
        },
    )
    bind_review(conflict_rev, sel)
    eng = ReviewEngine(conflict_rev, papers)
    standardized = {k: standardize_paper(k, c) for k, c in eng.effective.items()}
    groups = associate_papers(
        papers,
        standardized,
        effective_contributions=eng.effective,
        separations=eng.separation_pairs(),
    )
    with pytest.raises(CatalogError, match="conflicts with separation"):
        eng.apply_merges(groups)

    # 4. --refresh-decision refreshes only the named SIMBAD decision; stale hash & invalid approve main_id caught
    cache_dir = tmp_path / "simbad-cache"
    cache = SimbadCache(cache_dir)
    q1 = SimbadQuery(method="identifier", identifier="HD 10001")
    cand1 = SimbadCandidate(
        main_id="HD 10001",
        aliases=["HD 10001"],
        position=SkyPosition(ra_deg=10.0, dec_deg=10.0, frame="icrs"),
        fields={"main_id": {"value": "HD 10001"}},
    )
    cache.write(
        SimbadResponse(
            query=q1,
            queried_at="2026-11-28T10:00:00+00:00",
            client_version="0.4.11",
            candidates=[cand1],
            raw_response=[],
        )
    )
    sim_rev = tmp_path / "sim_rev"
    _write_json(
        sim_rev / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "sim-approve-1",
                    "type": "simbad",
                    "action": "approve",
                    "main_id": "WRONG-OBJECT",
                    "groups": [["2601.00001v1#/stars/0"]],
                    "reason": "Test invalid main_id.",
                    "evidence": [
                        {"paper": "2601.00001v1", "location": "T1", "quote": "HD 10001"}
                    ],
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    bind_review(sim_rev, sel, simbad_cache=cache_dir)
    sim_eng = ReviewEngine(sim_rev, papers, cache)
    res1 = resolve_simbad(
        [("2601.00001v1#/stars/0", papers["2601.00001v1"].contribution.stars[0])],
        {},
        cache,
    )
    with pytest.raises(CatalogError, match="one unique cached candidate"):
        sim_eng.apply_simbad_decision(
            ["2601.00001v1#/stars/0"],
            [("2601.00001v1#/stars/0", papers["2601.00001v1"].contribution.stars[0])],
            res1,
        )

    # Update cached response -> existing decision becomes stale until explicitly refreshed
    cache.write(
        SimbadResponse(
            query=q1,
            queried_at="2026-11-28T11:00:00+00:00",
            client_version="0.4.11",
            candidates=[cand1],
            raw_response=[],
        )
    )
    stale_eng = ReviewEngine(sim_rev, papers, cache)
    assert any(
        item["kind"] == "stale_decision" and item["id"] == "sim-approve-1"
        for item in stale_eng.invalid
    )

    refreshed = bind_review(
        sim_rev, sel, simbad_cache=cache_dir, refresh_decisions=["sim-approve-1"]
    )
    assert refreshed["refreshed_decisions"] == 1
    fresh_eng = ReviewEngine(sim_rev, papers, cache)
    assert fresh_eng.invalid == []

    # 5. Stale attribution path produces stale_attribution in engine.invalid
    attr_rev = tmp_path / "attr_rev"
    _write_json(
        attr_rev / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [
                {
                    "paper": "2601.00001v1",
                    "exceptions": [
                        {
                            "path": "/stars/0/quantities/99/values/0",
                            "attribution": "cited",
                            "reason": "Nonexistent path.",
                        }
                    ],
                }
            ],
        },
    )
    bind_review(attr_rev, sel)
    attr_eng = ReviewEngine(attr_rev, papers)
    assert any(item["kind"] == "stale_attribution" for item in attr_eng.invalid)
