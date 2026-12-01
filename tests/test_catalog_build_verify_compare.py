"""Tests for fetch_simbad, build_catalog, atomic publishing, verify_catalog, and compare_catalogs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_catalog_inputs_units_identity import _qty, _star, _write_paper

from hvs_catalog.catalog import (
    CatalogError,
    SimbadCandidate,
    SimbadQuery,
    SimbadResponse,
    SkyPosition,
    bind_review,
    build_catalog,
    compare_catalogs,
    fetch_simbad,
    select_papers,
    verify_catalog,
)


class _FakeSimbadClient:
    def __init__(
        self, responses: dict[str, tuple[list[SimbadCandidate], str | None]]
    ) -> None:
        self.responses = responses
        self.calls: list[SimbadQuery] = []

    def query(self, query: SimbadQuery) -> SimbadResponse:
        self.calls.append(query)
        key = (
            f"id:{query.identifier}"
            if query.method == "identifier"
            else f"pos:{query.position.ra_deg:.4f},{query.position.dec_deg:.4f}"  # type: ignore[union-attr]
        )
        cands, err = self.responses.get(key, ([], None))
        return SimbadResponse(
            query=query,
            queried_at="2026-11-28T14:00:00+00:00",
            client_version="0.4.11-fake",
            candidates=cands,
            raw_response=["<VOTABLE/>"],
            error=err,
        )


def _cand(
    main_id: str, ra: float, dec: float, aliases: list[str] | None = None
) -> SimbadCandidate:
    return SimbadCandidate(
        main_id=main_id,
        aliases=aliases or [main_id],
        position=SkyPosition(ra_deg=ra, dec_deg=dec, frame="icrs"),
        fields={
            "main_id": {"value": main_id},
            "otype": {"value": "HV*"},
            "ra": {"value": ra, "unit": "deg"},
            "dec": {"value": dec, "unit": "deg"},
        },
        photometry=[],
    )


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def test_fetch_simbad_dry_run_on_demand_coordinate_skip_and_retry_failed(
    tmp_path: Path,
) -> None:
    results = tmp_path / "results"
    # Star 0 has both Gaia DR3 ID AND coordinates -> identifier matches -> coordinate query MUST BE SKIPPED!
    # Star 1 has only local name + coordinates -> falls back to coordinate query (initially fails, then retries!)
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["Gaia DR3 577294697514301440"],
                [
                    _qty("ra", value="136.9375", unit="deg", condition="ICRS"),
                    _qty("dec", value="2.7519", unit="deg", condition="ICRS"),
                ],
            ),
            _star(
                ["LocalStar1"],
                [
                    _qty("ra", value="200.0000", unit="deg", condition="ICRS"),
                    _qty("dec", value="-10.0000", unit="deg", condition="ICRS"),
                ],
            ),
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    cache_dir = tmp_path / "simbad-cache"

    # Dry-run makes zero network calls
    plan = fetch_simbad(sel, cache_dir, dry_run=True)
    assert plan["dry_run"] is True
    assert plan["groups"] == 2
    assert plan["identifier_queries"] == 1
    assert plan["potential_coordinate_queries"] == 2
    assert not cache_dir.exists()

    # Live fetch with fake client: identifier matches, coord fails on first try
    fake = _FakeSimbadClient(
        {
            "id:Gaia DR3 577294697514301440": (
                [
                    _cand(
                        "[BGK2006] HV 1",
                        136.9375,
                        2.7519,
                        ["Gaia DR3 577294697514301440"],
                    )
                ],
                None,
            ),
            "pos:200.0000,-10.0000": ([], "RemoteServiceError: temporary 503"),
        }
    )
    summary = fetch_simbad(sel, cache_dir, client=fake)
    assert summary["fetched"] == 2  # 1 identifier + 1 fallback coordinate (NOT 3!)
    assert summary["skipped_coordinate_queries"] == 1
    assert summary["failed"] == 1
    assert [c.method for c in fake.calls] == ["identifier", "coordinates"]

    # Second run without --retry-failed reuses both (including failure), 0 network calls
    fake.calls.clear()
    summary2 = fetch_simbad(sel, cache_dir, client=fake)
    assert summary2["reused"] == 2
    assert summary2["fetched"] == 0
    assert fake.calls == []

    # Now fix server and run with retry_failed=True -> retries ONLY the failed query, NOT uncached ones
    fake.responses["pos:200.0000,-10.0000"] = (
        [_cand("G 107-23", 200.0001, -10.0000)],
        None,
    )
    # Add a third paper whose query is NOT in cache yet; retry_failed=True MUST NOT fetch it!
    _write_paper(results, "2601.00009", "v1", [_star(["HD 888888"])])
    sel_with_new = select_papers(results, tmp_path / "selection_with_new.json")
    dry_retry = fetch_simbad(sel_with_new, cache_dir, dry_run=True, retry_failed=True)
    assert dry_retry["to_fetch_max"] == 1
    summary3 = fetch_simbad(sel_with_new, cache_dir, client=fake, retry_failed=True)
    assert summary3["retried"] == 1
    assert summary3["fetched"] == 0
    assert summary3["failed"] == 0
    assert len(fake.calls) == 1
    assert fake.calls[0].method == "coordinates"


def test_build_release_gate_verify_tamper_and_compare_e2e(tmp_path: Path) -> None:
    results = tmp_path / "results"
    # Two distinct groups that share the SAME SIMBAD main_id (one-way linear: NOT auto-merged, queued!)
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["Gaia DR3 577294697514301440", "HVS-1"],
                [
                    _qty("galactic_rest_frame_velocity", value="1,200", unit="km/s"),
                    _qty(
                        "distance", value="16.2", unit="mag"
                    ),  # unstandardized diagnostic
                ],
            )
        ],
    )
    _write_paper(
        results,
        "2601.00002",
        "v1",
        [
            _star(
                ["SDSS J090744.99+024506.9"],
                [_qty("radial_velocity", value="831", unit="km/s")],
            )
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    cache_dir = tmp_path / "simbad-cache"
    hv1 = _cand(
        "[BGK2006] HV 1",
        136.9375,
        2.7519,
        ["Gaia DR3 577294697514301440", "SDSS J090744.99+024506.9"],
    )
    fake = _FakeSimbadClient(
        {
            "id:Gaia DR3 577294697514301440": ([hv1], None),
            "id:SDSS J090744.99+024506.9": ([hv1], None),
        }
    )
    fetch_simbad(sel, cache_dir, client=fake)

    # 1. Draft build without review -> produces 2 stars (no SIMBAD back-merge!), queue has pending items + 1 diagnostic
    draft_out = tmp_path / "builds" / "draft"
    manifest1, queue1 = build_catalog(
        sel,
        draft_out,
        data_version="2026-11-28-draft",
        simbad_cache=cache_dir,
    )
    assert manifest1.format_version == 1
    assert manifest1.counts.stars == 2
    assert queue1.counts.pending >= 3  # 2 unreviewed_paper + 1 same_simbad_object
    assert any(
        item["kind"] == "identity"
        and any(r["kind"] == "same_simbad_object" for r in item["reasons"])
        for item in queue1.items
    )
    assert len(queue1.diagnostics.unstandardized_values) == 1
    assert queue1.diagnostics.unstandardized_values[0].unit == "mag"

    # Model A display name: Gaia DR3 beats survey-local HVS-1 -> slug is gaia-dr3-577294697514301440
    star_index = json.loads(
        (draft_out / "stars" / "index.json").read_text(encoding="utf-8")
    )
    assert "next_id" not in star_index and "retired_ids" not in star_index
    slugs = [s["slug"] for s in star_index["stars"]]
    assert "gaia-dr3-577294697514301440" in slugs
    assert "sdss-j090744-99-024506-9" in slugs

    # --release MUST fail while pending > 0
    with pytest.raises(CatalogError, match="Release blocked"):
        build_catalog(
            sel,
            tmp_path / "builds" / "blocked-release",
            data_version="2026-11-28",
            simbad_cache=cache_dir,
            release=True,
        )
    assert not (tmp_path / "builds" / "blocked-release").exists()

    # 2. Write approved review merging them + naming HVS1 + reviewing attributions -> --release succeeds!
    review_dir = tmp_path / "review"
    _write_json(
        review_dir / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [{"paper": "2601.00001v1"}, {"paper": "2601.00002v1"}],
        },
    )
    _write_json(
        review_dir / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "merge-hvs1",
                    "type": "merge",
                    "label": "HVS1",
                    "groups": [["2601.00001v1#/stars/0"], ["2601.00002v1#/stars/0"]],
                    "reason": "Confirmed same object via SIMBAD and literature.",
                    "evidence": [
                        {
                            "paper": "2601.00001v1",
                            "location": "T:p1-b0",
                            "quote": "HVS-1",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
                {
                    "id": "name-hvs1",
                    "type": "name",
                    "groups": [["2601.00001v1#/stars/0", "2601.00002v1#/stars/0"]],
                    "display_name": "HVS1",
                    "aliases": ["HVS-1 (2601.00001)"],
                    "reason": "Canonical HVS1 name.",
                    "evidence": [
                        {
                            "paper": "2601.00001v1",
                            "location": "T:p1-b0",
                            "quote": "HVS-1",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
            ],
        },
    )
    bind_review(review_dir, sel, simbad_cache=cache_dir)

    release_out = tmp_path / "builds" / "release"
    manifest2, queue2 = build_catalog(
        sel,
        release_out,
        data_version="2026-11-28",
        simbad_cache=cache_dir,
        review_dir=review_dir,
        release=True,
    )
    assert queue2.counts.pending == 0
    assert manifest2.counts.stars == 1
    assert (release_out / "stars" / "hvs1.json").is_file()
    assert (release_out / "provenance" / "hvs1_provenance.json").is_file()
    assert verify_catalog(release_out) == manifest2

    # 3. Compare draft vs release cleanly reports the merge independent of slug
    diff = compare_catalogs(draft_out, release_out)
    assert diff["counts"]["old"]["stars"] == 2
    assert diff["counts"]["new"]["stars"] == 1
    assert len(diff["regrouped"]) == 1
    assert diff["regrouped"][0]["new"] == ["hvs1", "HVS1"]

    # 4. Tampering released star JSON is caught by verify_catalog
    tampered = release_out / "stars" / "hvs1.json"
    tampered.write_text(tampered.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(CatalogError, match="SHA-256 mismatch"):
        verify_catalog(release_out)


def test_build_atomic_publish_rollback_on_hook_failure(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(results, "2601.00001", "v1", [_star(["HVS1"])])
    sel = select_papers(results, tmp_path / "selection.json")
    out = tmp_path / "builds" / "rolled-back"

    def crash(stage: str, staging_dir: Path) -> None:
        raise RuntimeError(f"simulated crash at {stage}")

    with pytest.raises(RuntimeError, match="simulated crash"):
        build_catalog(sel, out, data_version="2026-11-28", hook=crash)
    assert not out.exists()
    # Staging directory cleaned up
    assert not list(out.parent.glob(f".{out.name}-*"))


def test_simbad_distance_approve_reject_unresolved_and_coordinate_guards(
    tmp_path: Path,
) -> None:
    results = tmp_path / "results"
    # Paper 1 has two stars 2.5" apart (same_paper_close_coordinates -> NEVER auto-merge, queued!)
    # Paper 2 has a star 2.0" from Paper 1 star 0 (near_coordinates 1"-5" -> NEVER auto-merge, queued!)
    # Paper 1 star 0 has a SIMBAD candidate at 2.5" (> 1.0" -> simbad_distance pending in queue!)
    _write_paper(
        results,
        "2602.00001",
        "v1",
        [
            _star(
                ["Cand A"],
                [
                    _qty("ra", value="150.000000", unit="deg", condition="ICRS"),
                    _qty("dec", value="0.000000", unit="deg", condition="ICRS"),
                ],
            ),
            _star(
                ["Cand B"],
                [
                    _qty(
                        "ra", value="150.000700", unit="deg", condition="ICRS"
                    ),  # ~2.52" away
                    _qty("dec", value="0.000000", unit="deg", condition="ICRS"),
                ],
            ),
        ],
    )
    _write_paper(
        results,
        "2602.00002",
        "v1",
        [
            _star(
                ["Cand C"],
                [
                    _qty(
                        "ra", value="150.000550", unit="deg", condition="ICRS"
                    ),  # ~1.98" from A, 0.54" from B!
                    _qty("dec", value="0.000000", unit="deg", condition="ICRS"),
                ],
            )
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    cache_dir = tmp_path / "simbad-cache"
    fake = _FakeSimbadClient(
        {
            "pos:150.0000,0.0000": (
                [_cand("DISTANT-SIMBAD", 150.000700, 0.0)],
                None,
            ),  # ~2.52" away
            "pos:150.0007,0.0000": (
                [_cand("NEAR-SIMBAD", 150.000710, 0.0)],
                None,
            ),  # ~0.04" away
            "pos:150.0006,0.0000": ([_cand("NEAR-SIMBAD", 150.000710, 0.0)], None),
        }
    )
    fetch_simbad(sel, cache_dir, client=fake)

    draft = tmp_path / "draft"
    manifest, queue = build_catalog(
        sel, draft, data_version="2026-11-28-draft", simbad_cache=cache_dir
    )
    # Cand B + Cand C auto-merged (0.54" <= 1.0"), Cand A stayed separate (2.52" from B, 1.98" from C)
    assert manifest.counts.stars == 2
    id_reasons = {
        r["kind"]
        for item in queue.items
        if item["kind"] == "identity"
        for r in item["reasons"]
    }
    assert "same_paper_close_coordinates" in id_reasons
    assert "near_coordinates" in id_reasons
    assert any(
        item["kind"] == "simbad"
        and item["status"] == "pending"
        and item.get("main_id") == "DISTANT-SIMBAD"
        for item in queue.items
    )

    # Resolve with separate + SIMBAD reject + unresolved=True -> status='ambiguous' in star JSON,
    # 'unresolved' in queue, and --release is ALLOWED!
    review_dir = tmp_path / "review"
    _write_json(
        review_dir / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [{"paper": "2602.00001v1"}, {"paper": "2602.00002v1"}],
        },
    )
    _write_json(
        review_dir / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "sep-ab",
                    "type": "separate",
                    "groups": [
                        ["2602.00001v1#/stars/0"],
                        ["2602.00001v1#/stars/1", "2602.00002v1#/stars/0"],
                    ],
                    "reason": "Distinct stars in crowded field.",
                    "evidence": [
                        {
                            "paper": "2602.00001v1",
                            "location": "T:p1-b0",
                            "quote": "Cand A",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
                {
                    "id": "simbad-reject-unresolved",
                    "type": "simbad",
                    "action": "reject",
                    "unresolved": True,
                    "groups": [["2602.00001v1#/stars/0"]],
                    "reason": "Too crowded to confirm distant 2.52 arcsec SIMBAD counterpart.",
                    "evidence": [
                        {
                            "paper": "2602.00001v1",
                            "location": "T:p1-b0",
                            "quote": "Cand A",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                },
            ],
        },
    )
    bind_review(review_dir, sel, simbad_cache=cache_dir)

    rel_out = tmp_path / "release"
    manifest2, queue2 = build_catalog(
        sel,
        rel_out,
        data_version="2026-11-28",
        simbad_cache=cache_dir,
        review_dir=review_dir,
        release=True,
    )
    assert queue2.counts.pending == 0
    assert queue2.counts.unresolved == 1
    assert verify_catalog(rel_out) == manifest2
    cand_a_doc = json.loads(
        (rel_out / "stars" / "cand-a.json").read_text(encoding="utf-8")
    )
    assert cand_a_doc["simbad"]["status"] == "ambiguous"
    assert (
        "SIMBAD association is based on coordinates only; no epoch propagation."
        not in cand_a_doc["warnings"]
    )
    cand_a_prov = json.loads(
        (rel_out / "provenance" / "cand-a_provenance.json").read_text(encoding="utf-8")
    )
    assert all(b["accepted"] is False for b in cand_a_prov["simbad"]["bindings"])


def test_verify_catalog_tamper_paths_and_compare_rich_diffs(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2603.00001",
        "v1",
        [_star(["HD 271791"], [_qty("radial_velocity", value="441", unit="km/s")])],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    rev1 = tmp_path / "rev1"
    _write_json(
        rev1 / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [{"paper": "2603.00001v1"}],
        },
    )
    bind_review(rev1, sel)
    cat1 = tmp_path / "cat1"
    build_catalog(sel, cat1, data_version="2026-11-28-a", review_dir=rev1, release=True)

    # Second build changes attribution to cited + renames display_name -> compare_catalogs captures both
    rev2 = tmp_path / "rev2"
    _write_json(
        rev2 / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [
                {
                    "paper": "2603.00001v1",
                    "exceptions": [
                        {
                            "path": "/stars/0/quantities/0/values/0",
                            "attribution": "cited",
                            "reason": "Quoted from earlier survey.",
                        }
                    ],
                }
            ],
        },
    )
    _write_json(
        rev2 / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "rename-hd",
                    "type": "name",
                    "groups": [["2603.00001v1#/stars/0"]],
                    "display_name": "HD 271791 (HVS)",
                    "reason": "Explicit review label.",
                    "evidence": [
                        {
                            "paper": "2603.00001v1",
                            "location": "T:p1-b0",
                            "quote": "HD 271791",
                        }
                    ],
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    bind_review(rev2, sel)
    cat2 = tmp_path / "cat2"
    build_catalog(sel, cat2, data_version="2026-11-28-b", review_dir=rev2, release=True)

    diff = compare_catalogs(cat1, cat2)
    assert diff["attributions"]["changed"] == 1
    assert len(diff["display_names"]) == 1
    assert diff["regrouped"] == []

    # 1. Extra unexpected file inside catalog is rejected
    extra = cat1 / "stars" / "rogue.json"
    extra.write_text("{}\n", encoding="utf-8")
    with pytest.raises(CatalogError, match="file set mismatch"):
        verify_catalog(cat1)
    extra.unlink()

    # 2. Symlink inside catalog is rejected
    sym = cat1 / "evil-link"
    sym.symlink_to(cat1 / "manifest.json")
    with pytest.raises(CatalogError, match="Symbolic link"):
        verify_catalog(cat1)
    sym.unlink()

    # 3. Tampered provenance file is rejected
    prov = cat1 / "provenance" / "hd-271791_provenance.json"
    orig_prov = prov.read_bytes()
    prov.write_bytes(orig_prov + b" ")
    with pytest.raises(CatalogError, match="SHA-256 mismatch"):
        verify_catalog(cat1)
    prov.write_bytes(orig_prov)

    # Restored catalog verifies cleanly again
    verify_catalog(cat1)

    # 4. Symlink catalog output path is rejected before .resolve()
    link_out = tmp_path / "link_cat"
    link_out.symlink_to(tmp_path / "nonexistent_target")
    with pytest.raises(CatalogError, match="Symbolic link"):
        build_catalog(sel, link_out, data_version="2026-11-28-sym", review_dir=rev1)

    # 5. IdentifierAssociation includes accepted=True and compare_catalogs counts withdraw corrections
    results_w = tmp_path / "results_w"
    _write_paper(
        results_w,
        "2604.00001",
        "v1",
        [
            _star(
                ["HD 271791"],
                [
                    _qty("radial_velocity", value="441", unit="km/s"),
                    _qty("distance", value="999", unit="kpc"),
                ],
            )
        ],
    )
    _write_paper(results_w, "2604.00002", "v1", [_star(["HD 271791"])])
    sel_w = select_papers(results_w, tmp_path / "sel_w.json")
    rev_w = tmp_path / "rev_w"
    _write_json(
        rev_w / "attributions.json",
        {
            "format_version": 1,
            "method": "Unlisted values are own.",
            "approved": "2026-11-28 Maintainer",
            "papers": [{"paper": "2604.00001v1"}, {"paper": "2604.00002v1"}],
        },
    )
    _write_json(
        rev_w / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "withdraw-dist",
                    "path": "2604.00001v1#/stars/0/quantities/1/values/0",
                    "action": "withdraw",
                    "evidence": [{"page": 1, "location": "T1", "quote": "999"}],
                    "reason": "Hallucinated distance.",
                    "approved": "2026-11-28 Maintainer",
                }
            ],
        },
    )
    bind_review(rev_w, sel_w)
    cat_w = tmp_path / "cat_w"
    build_catalog(
        sel_w, cat_w, data_version="2026-11-28-w", review_dir=rev_w, release=True
    )
    prov_w = json.loads(
        (cat_w / "provenance" / "hd-271791_provenance.json").read_text(encoding="utf-8")
    )
    assert any(
        a["method"] == "identifier" and a["accepted"] is True
        for a in prov_w["associations"]
    )
    assert compare_catalogs(cat_w, cat_w)["corrections"] == 1


def test_disputed_position_skips_association_and_simbad_binding(tmp_path: Path) -> None:
    results = tmp_path / "results"
    for paper, name in [("2602.00001", "HD 10001"), ("2602.00002", "HD 10002")]:
        _write_paper(
            results,
            paper,
            "v1",
            [
                _star(
                    [name],
                    [
                        _qty("ra", value="150", unit="deg", condition="ICRS"),
                        _qty("dec", value="0", unit="deg", condition="ICRS"),
                    ],
                )
            ],
        )
    sel = select_papers(results, tmp_path / "selection.json")
    cache = tmp_path / "cache"
    fetch_simbad(sel, cache, client=_FakeSimbadClient({}))
    review = tmp_path / "review"
    paper = "2602.00001v1"
    node = f"{paper}#/stars/0"
    approval = "2026-12-01 Maintainer"
    _write_json(
        review / "corrections.json",
        {
            "corrections": [
                {
                    "id": "disputed-ra",
                    "path": f"{node}/quantities/0/values/0",
                    "action": "edit",
                    "allow_coordinate_matching": False,
                    "change": {"condition": ["ICRS", "ICRS. 论文坐标有争议。"]},
                    "evidence": [{"page": 1, "location": "Table 1", "quote": "150"}],
                    "reason": "Published position is disputed.",
                    "approved": approval,
                }
            ]
        },
    )
    _write_json(
        review / "identity.json",
        {
            "decisions": [
                {
                    "id": "reject",
                    "type": "simbad",
                    "action": "reject",
                    "groups": [[node]],
                    "evidence": [
                        {"paper": paper, "location": "T:p1-b0", "quote": "HD 10001"}
                    ],
                    "reason": "No secure counterpart.",
                    "approved": approval,
                }
            ]
        },
    )
    bind_review(review, sel, simbad_cache=cache)
    decision = json.loads((review / "identity.json").read_bytes())["decisions"][0]
    responses = [
        json.loads((cache / f"{key}.json").read_bytes())
        for key in decision["responses"]
    ]
    assert [r["response"]["query"]["identifier"] for r in responses] == ["HD 10001"]
    manifest, _ = build_catalog(
        sel,
        tmp_path / "catalog",
        data_version="test",
        review_dir=review,
        simbad_cache=cache,
    )
    assert manifest.counts.stars == 2
    assert manifest.counts.values == 4

    # Removing the review annotation leaves the original condition and the veto.
    corrections = json.loads((review / "corrections.json").read_bytes())
    del corrections["corrections"][0]["change"]
    _write_json(review / "corrections.json", corrections)

    # An older approval may still bind the now-disabled position.
    snapshot = json.loads((review / "identity.json").read_bytes())
    for path in cache.glob("*.json"):
        cached = json.loads(path.read_bytes())
        if cached["response"]["query"]["method"] == "coordinates":
            snapshot["decisions"][0]["responses"][path.stem] = cached["sha256"]
    _write_json(review / "identity.json", snapshot)
    _, queue = build_catalog(
        sel,
        tmp_path / "stale",
        data_version="test",
        review_dir=review,
        simbad_cache=cache,
    )
    assert any(
        item["kind"] == "stale_decision" and item["id"] == "reject"
        for item in queue.items
    )

    invalid = json.loads((review / "corrections.json").read_bytes())
    invalid["corrections"][0]["path"] = f"{node}/identifiers/0"
    _write_json(review / "corrections.json", invalid)
    with pytest.raises(CatalogError, match="RA or Dec"):
        build_catalog(
            sel,
            tmp_path / "invalid",
            data_version="test",
            review_dir=review,
            simbad_cache=cache,
        )
