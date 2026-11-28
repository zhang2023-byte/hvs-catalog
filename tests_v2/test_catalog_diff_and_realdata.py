"""Differential compatibility tests against legacy hvs_catalog and offline 413-paper build check."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from test_catalog_inputs_units_identity import _star

from hvs_catalog.catalogue import identity as legacy_identity
from hvs_catalog.catalogue import simbad_publication as legacy_simbad_pub
from hvs_catalog.catalogue import units as legacy_units
from hvs_v2.catalog import (
    SimbadCandidate,
    SimbadQuery,
    SimbadResponse,
    SkyPosition,
    bind_review,
    build_catalog,
    check_inputs,
    choose_display_name,
    compare_catalogs,
    identifier_key,
    project_simbad_science,
    sdss_query_identifier,
    select_papers,
    standardize_value,
    verify_catalog,
)
from hvs_v2.catalog.identity import extract_coordinate
from hvs_v2.catalog.inputs import load_papers
from hvs_v2.catalog.simbad import SimbadCache
from hvs_v2.catalog.units import standardize_paper
from hvs_v2.science import load_rules

REPO_ROOT = Path(__file__).resolve().parents[1]
LEGACY_RESULTS = REPO_ROOT / ".work" / "literature" / "results"
LEGACY_SIMBAD = (
    REPO_ROOT / ".work" / "catalog-build" / "2026-10-25" / "r21-simbad-responses"
)
LEGACY_REVIEW = REPO_ROOT / "catalog-review"


# --- Differential tests vs legacy hvs_catalog.catalogue ---


@pytest.mark.parametrize(
    ("quantity", "payload"),
    [
        ("radial_velocity", {"value": "831.2", "error": "8.9", "unit": "km/s"}),
        (
            "galactic_rest_frame_velocity",
            {
                "value": "709",
                "lower_error": "-12",
                "upper_error": "+15",
                "unit": r"$\mathrm{km\,s^{-1}}$",
            },
        ),
        ("distance", {"value": "55000", "unit": "pc"}),
        (
            "galactocentric_radius",
            {"lower_bound": "50", "lower_inclusive": True, "unit": "kpc"},
        ),
        ("parallax", {"value": "0.19", "error": "0.05", "unit": "mas"}),
        ("proper_motion_ra", {"value": "-0.604", "unit": "mas yr-1"}),
        ("proper_motion_dec", {"value": "-0.000474", "unit": "arcsec/yr"}),
        ("ra", {"value": "136.9375", "error": "0.43", "unit": "deg ± mas"}),
        ("dec", {"value": "+02:45:07", "unit": "dms"}),
        ("bound_probability", {"value": "5", "unit": "%"}),
        ("distance", {"value": "16.276", "unit": "mag"}),
        (
            "proper_motion_ra",
            {"value": "0.53", "error": "0.25(stat) ± 0.33(sys)", "unit": "mas/yr"},
        ),
    ],
)
def test_diff_standardize_value_matches_legacy_on_keep_cases(
    quantity: str, payload: dict[str, object]
) -> None:
    old = legacy_units.standard_value(quantity, payload)
    new, _ = standardize_value(quantity, payload)
    if old is None:
        assert new is None
    else:
        assert new is not None
        assert new.model_dump(mode="json", exclude_none=True) == old.model_dump(
            mode="json", exclude_none=True
        )


def test_diff_standardize_value_intentional_changes() -> None:
    # 3 approved formatting fixes where legacy returned None and v2 succeeds cleanly
    for qty, payload, expected_val in [
        ("galactic_rest_frame_velocity", {"value": "1,200", "unit": "km/s"}, "1200"),
        (
            "ra",
            {"value": "9^h07^m45^s.0", "unit": "hourangle"},
            "136.9375000000000000000000000",
        ),
        (
            "ra",
            {"value": "09h33m20s.85", "unit": "hourangle"},
            "143.3368750000000000000000000",
        ),
        ("unbound_probability", {"value": "0.54"}, "0.54"),
    ]:
        assert legacy_units.standard_value(qty, payload) is None
        new, reason = standardize_value(qty, payload)
        assert reason is None and new is not None
        assert new.value == expected_val


def test_diff_identifier_key_and_sdss_truncation() -> None:
    keep_samples = [
        "Gaia DR3 577294697514301440",
        "Gaia DR2 Source ID 577294697514301440",
        "Gaia 577294697514301440",
        "SDSS J090744.99+024506.9",
        "HD 271791",
        "HE 0437-5439",
        "PSR J0437−4715",
        "[BGK2006] HV 1",
        "HVS1",
        "US 708",
        "J090745.0+024507",
        "Star 1",
    ]
    for sample in keep_samples:
        assert identifier_key(sample) == legacy_identity.identifier_key(sample)
        assert sdss_query_identifier(sample) == legacy_identity.sdss_query_identifier(
            sample
        )

    # Intentional expansion: newly added unambiguous classical/modern catalogs
    for expanded in (
        "DESI J123456.78+123456.7",
        "AllWISE J090744.99+024506.9",
        "GD 492",
        "PB 3877",
        "PG 1610+062",
        "LHS 292",
    ):
        assert legacy_identity.identifier_key(expanded) is None
        assert identifier_key(expanded) is not None


def test_diff_simbad_science_projection_matches_legacy() -> None:
    raw_cand = {
        "main_id": "[BGK2006] HV 1",
        "aliases": ["Gaia DR3 577294697514301440", "[BGK2006] HV 1"],
        "position": {
            "ra_deg": 136.93746761952,
            "dec_deg": 2.7519106185,
            "frame": "icrs",
        },
        "fields": {
            "main_id": {"value": "[BGK2006] HV 1"},
            "otype": {"value": "HV*"},
            "ra": {"value": 136.93746761952, "unit": "deg"},
            "ra_prec": {"value": 14},
            "dec": {"value": 2.7519106185, "unit": "deg"},
            "coo_err_maj": {"value": 0.429, "unit": "mas"},
            "coo_qual": {"value": "A"},
            "pmra": {"value": -0.604, "unit": "mas / yr"},
            "pmdec": {"value": -0.474, "unit": "mas / yr"},
            "plx_value": {"value": 0.1907, "unit": "mas"},
            "plx_err": {"value": 0.553, "unit": "mas"},
            "rvz_radvel": {"value": 831.2, "unit": "km / s"},
            "rvz_redshift": {"value": 0.002776},
            "rvz_type": {"value": "v"},
            "rvz_err": {"value": 8.9, "unit": "km / s"},
            "nbref": {"value": 10},
        },
        "photometry": [
            {
                "band": "G",
                "fields": {
                    "filter": {"value": "G"},
                    "flux": {"value": 19.9199},
                    "flux_err": {"value": 0.0055},
                    "system": {"value": "V"},
                    "qual": {"value": "C"},
                    "bibcode": {"value": "2020yCat.1350....0G"},
                    "oidref": {"value": 1},
                },
            }
        ],
    }
    old_proj = legacy_simbad_pub.scientific_data(raw_cand)
    new_proj = project_simbad_science(
        SimbadCandidate.model_validate(raw_cand)
    ).model_dump(mode="json", exclude_none=True)
    assert new_proj == old_proj


def test_diff_display_name_vote_category_delta() -> None:
    # Single-paper star with HVS-4 and Gaia DR3: legacy chose HVS-4; vote+category chooses Gaia DR3
    star = _star(["HVS-4", "Gaia DR3 3703665236962337152"])
    nodes = [("2608.05814v1#/stars/3", star)]
    assert legacy_identity.display_name(nodes, None, "hvs-catalog-000001") == "HVS-4"
    assert choose_display_name(nodes) == "Gaia DR3 3703665236962337152"


def test_diff_resolve_simbad_matches_legacy_on_frozen_responses(tmp_path: Path) -> None:
    from hvs_catalog.catalogue import simbad as legacy_simbad
    from hvs_catalog.records import catalog as legacy_models
    from hvs_v2.catalog.simbad import resolve_simbad

    sha256_of = legacy_simbad.sha256_of

    legacy_cache_dir = tmp_path / "legacy_simbad"
    legacy_cache_dir.mkdir()
    v2_cache = SimbadCache(tmp_path / "v2_simbad")

    def write_both(
        *,
        method: str,
        identifier: str | None = None,
        ra: float | None = None,
        dec: float | None = None,
        candidates: list[dict[str, object]] = (),
        error: str | None = None,
    ) -> None:
        if method == "identifier":
            assert identifier is not None
            old_q = legacy_models.SimbadQuery(
                method="identifier", identifier=identifier
            )
            new_q = SimbadQuery(method="identifier", identifier=identifier)
        else:
            assert ra is not None and dec is not None
            old_q = legacy_models.SimbadQuery(
                method="coordinates",
                position=legacy_models.SkyPosition(
                    ra_deg=ra, dec_deg=dec, frame="icrs"
                ),
            )
            new_q = SimbadQuery(
                method="coordinates",
                position=SkyPosition(ra_deg=ra, dec_deg=dec, frame="icrs"),
                radius_arcsec=5.0,
            )
        old_cands = [
            legacy_models.SimbadCandidate(
                main_id=str(c["main_id"]),
                aliases=list(c.get("aliases", [])),
                position=legacy_models.SkyPosition(
                    ra_deg=float(c["ra"]), dec_deg=float(c["dec"]), frame="icrs"
                ),
                fields={"main_id": {"value": c["main_id"]}},
                photometry=[],
            )
            for c in candidates
        ]
        old_resp = legacy_models.SimbadResponse(
            query=old_q,
            queried_at="2026-11-28T12:00:00+00:00",
            client_version="0.4.11",
            candidates=old_cands,
            raw_response="",
            error=error,
        )
        old_key = legacy_simbad.query_key(old_q)
        old_sha = sha256_of(old_resp.model_dump(mode="json"))
        (legacy_cache_dir / f"{old_key}.json").write_text(
            json.dumps(
                {"sha256": old_sha, "response": old_resp.model_dump(mode="json")}
            ),
            encoding="utf-8",
        )
        new_cands = [
            SimbadCandidate(
                main_id=str(c["main_id"]),
                aliases=list(c.get("aliases", [])),
                position=SkyPosition(
                    ra_deg=float(c["ra"]), dec_deg=float(c["dec"]), frame="icrs"
                ),
                fields={"main_id": {"value": c["main_id"]}},
            )
            for c in candidates
        ]
        v2_cache.write(
            SimbadResponse(
                query=new_q,
                queried_at="2026-11-28T12:00:00+00:00",
                client_version="0.4.11",
                candidates=new_cands,
                raw_response=[],
                error=error,
            )
        )

    write_both(
        method="identifier",
        identifier="Gaia DR3 577294697514301440",
        candidates=[
            {
                "main_id": "[BGK2006] HV 1",
                "aliases": ["Gaia DR3 577294697514301440"],
                "ra": 136.9375,
                "dec": 2.7519,
            }
        ],
    )
    write_both(
        method="identifier", identifier="HD 111111", candidates=[], error="timeout"
    )
    write_both(method="identifier", identifier="HD 222222", candidates=[])
    write_both(
        method="coordinates",
        ra=160.0,
        dec=0.0,
        candidates=[
            {"main_id": "TWIN-A", "ra": 160.0002, "dec": 0.0},
            {"main_id": "TWIN-B", "ra": 159.9998, "dec": 0.0},
        ],
    )

    frozen = legacy_simbad.FrozenSimbad(legacy_cache_dir)
    for node, star, expected_status in [
        ("2601.00001v1#/stars/0", _star(["Gaia DR3 577294697514301440"]), "matched"),
        ("2601.00002v1#/stars/0", _star(["HD 111111"]), "failed"),
        ("2601.00003v1#/stars/0", _star(["HD 222222"]), "not_found"),
    ]:
        old_snap = legacy_simbad.resolve_simbad([(node, star)], frozen)
        new_res = resolve_simbad([(node, star)], {}, v2_cache)
        assert old_snap.status == new_res.status == expected_status

    # Equidistant coordinate candidates -> ambiguous in both legacy and v2
    from test_catalog_inputs_units_identity import _qty

    twin_star = _star(
        ["LocalTwin"],
        [
            _qty("ra", value="160.0", unit="deg", condition="ICRS"),
            _qty("dec", value="0.0", unit="deg", condition="ICRS"),
        ],
    )
    old_twin = legacy_simbad.resolve_simbad(
        [("2601.00004v1#/stars/0", twin_star)], frozen
    )
    from hvs_v2.science import LiteratureContribution, LiteratureMetadata

    std_twin = standardize_paper(
        "2601.00004v1",
        LiteratureContribution(
            metadata=LiteratureMetadata(
                arxiv_id="2601.00004", version="v1", title="T", authors=["A"]
            ),
            stars=[twin_star],
            notes=[],
        ),
    )
    parsed_twin = extract_coordinate(twin_star, std_twin.values, star_index=0)
    assert parsed_twin is not None
    new_twin = resolve_simbad(
        [("2601.00004v1#/stars/0", twin_star)],
        {"2601.00004v1#/stars/0": parsed_twin},
        v2_cache,
    )
    assert old_twin.status == new_twin.status == "ambiguous"


# --- Layer 4: Offline real-data 413-paper + r21-simbad-responses end-to-end check ---


def _adapt_legacy_results_to_v1(src_root: Path, dst_root: Path) -> int:
    rules_fp = load_rules().fingerprint.model_dump(mode="json")
    dst_root.mkdir(parents=True, exist_ok=True)
    count = 0
    for paper_dir in sorted(src_root.iterdir()):
        if not paper_dir.is_dir():
            continue
        old_run = json.loads((paper_dir / "run.json").read_text(encoding="utf-8"))
        out_dir = dst_root / paper_dir.name
        out_dir.mkdir()
        shutil.copyfile(
            paper_dir / "literature_contribution.json",
            out_dir / "literature_contribution.json",
        )
        shutil.copyfile(
            paper_dir / "evidence_audit.json",
            out_dir / "evidence_audit.json",
        )
        new_run = {
            "format_version": 1,
            "arxiv_id": old_run["arxiv_id"],
            "arxiv_version": old_run["arxiv_version"],
            "completion": old_run["completion"],
            "software_version": "1.0.0",
            "rules": rules_fp,
            "pdf": old_run["pdf"],
            "roster": old_run["roster"],
            "stars": [
                {
                    "roster_index": obj["source_index"],
                    "result_index": obj["result_index"],
                    "status": obj["status"],
                    "issues": obj["issues"],
                    "rejected": obj["rejected"],
                }
                for obj in old_run.get("objects", [])
            ],
            "result_ref": old_run["result_ref"],
            "evidence_audit_ref": old_run["evidence_audit_ref"],
        }
        (out_dir / "run.json").write_text(
            json.dumps(new_run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        count += 1
    return count


def _adapt_legacy_simbad_cache(
    src_dir: Path,
    dst_dir: Path,
    v2_positions: list[SkyPosition] = (),
) -> int:
    cache = SimbadCache(dst_dir)
    count = 0
    for path in sorted(src_dir.glob("*.json")):
        raw = json.loads(path.read_bytes())["response"]
        old_q = raw["query"]
        if old_q["method"] == "identifier":
            q = SimbadQuery(method="identifier", identifier=old_q["identifier"])
        else:
            pos = old_q["position"]
            q = SimbadQuery(
                method="coordinates",
                position=SkyPosition(
                    ra_deg=pos["ra_deg"],
                    dec_deg=pos["dec_deg"],
                    frame=pos["frame"],
                    equinox=pos.get("equinox"),
                ),
                radius_arcsec=old_q.get("radius_arcsec", 5.0),
            )
        cands = []
        for c in raw.get("candidates", []):
            c_pos = c.get("position")
            cands.append(
                SimbadCandidate(
                    main_id=c["main_id"],
                    aliases=c.get("aliases", []),
                    position=SkyPosition(
                        ra_deg=c_pos["ra_deg"],
                        dec_deg=c_pos["dec_deg"],
                        frame=c_pos["frame"],
                        equinox=c_pos.get("equinox"),
                    )
                    if c_pos
                    else None,
                    fields=c.get("fields", {}),
                    photometry=c.get("photometry", []),
                )
            )
        resp = SimbadResponse(
            query=q,
            queried_at=raw["queried_at"],
            client_version=raw["client_version"],
            service_version=raw.get("service_version"),
            candidates=cands,
            raw_response=[],  # skip copying 65MB of XML inside temp test dir
            error=raw.get("error"),
        )
        cache.write(resp)
        # Re-index 1-ULP IEEE-754 float differences between legacy astropy.Angle and exact Decimal.
        if q.method == "coordinates" and q.position is not None:
            for v2_pos in v2_positions:
                if (
                    v2_pos != q.position
                    and v2_pos.frame == q.position.frame
                    and v2_pos.equinox == q.position.equinox
                    and abs(v2_pos.ra_deg - q.position.ra_deg) < 1e-11
                    and abs(v2_pos.dec_deg - q.position.dec_deg) < 1e-11
                ):
                    alias_q = SimbadQuery(
                        method="coordinates",
                        position=v2_pos,
                        radius_arcsec=q.radius_arcsec,
                    )
                    cache.write(resp.model_copy(update={"query": alias_q}))
        count += 1
    return count


def _adapt_legacy_review_to_4file(src_dir: Path, dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    old_papers = json.loads((src_dir / "papers.json").read_text(encoding="utf-8"))
    old_identity = json.loads((src_dir / "identity.json").read_text(encoding="utf-8"))
    old_corr = json.loads((src_dir / "corrections.json").read_text(encoding="utf-8"))

    # attributions.json (only reviewed papers; omit empty-star papers or keep all reviewed)
    attr_papers = []
    for p in old_papers.get("papers", []):
        if not p.get("values_reviewed", True):
            continue
        entry = {"paper": p["paper"]}
        if p.get("approved"):
            entry["approved"] = p["approved"]
        if p.get("note"):
            entry["note"] = p["note"]
        if p.get("exceptions"):
            entry["exceptions"] = p["exceptions"]
        attr_papers.append(entry)
    (dst_dir / "attributions.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "method": old_papers["method"],
                "approved": old_papers["approved"],
                "papers": attr_papers,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # identity.json (revoke -> action="reject", main_id -> action="approve", object -> label)
    new_decisions = []
    for d in old_identity.get("decisions", []):
        item: dict[str, object] = {
            "id": d["id"],
            "type": d["type"],
            "groups": d["groups"],
            "reason": d["reason"],
            "evidence": d["evidence"],
            "approved": d["approved"],
        }
        if d.get("object"):
            item["label"] = d["object"]
        if d.get("display_name"):
            item["display_name"] = d["display_name"]
        if d.get("aliases"):
            item["aliases"] = d["aliases"]
        if d.get("unresolved"):
            item["unresolved"] = True
        if d["type"] == "simbad":
            if d.get("revoke"):
                item["action"] = "reject"
            else:
                item["action"] = "approve"
                item["main_id"] = d["main_id"]
            # Leave responses empty so bind_review binds against adapted v1 cache!
        new_decisions.append(item)
    (dst_dir / "identity.json").write_text(
        json.dumps(
            {"format_version": 1, "decisions": new_decisions},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # corrections.json (change -> action="edit", withdraw -> action="withdraw", object -> label)
    new_corrs = []
    for c in old_corr.get("corrections", []):
        item = {
            "id": c["id"],
            "path": c["path"],
            "action": "withdraw" if c.get("withdraw") else "edit",
            "evidence": c["evidence"],
            "reason": c["reason"],
            "approved": c["approved"],
        }
        if c.get("object"):
            item["label"] = c["object"]
        if c.get("change"):
            item["change"] = c["change"]
        new_corrs.append(item)
    (dst_dir / "corrections.json").write_text(
        json.dumps(
            {"format_version": 1, "corrections": new_corrs},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.skipif(
    not (LEGACY_RESULTS.is_dir() and LEGACY_SIMBAD.is_dir() and LEGACY_REVIEW.is_dir()),
    reason="Local offline 413-paper real-data assets not present.",
)
def test_real_data_413_papers_offline_build_verify_and_compare(tmp_path: Path) -> None:
    results_v1 = tmp_path / "results_v1"
    simbad_v1 = tmp_path / "simbad_v1"
    review_v1 = tmp_path / "review_v1"

    adapted_papers = _adapt_legacy_results_to_v1(LEGACY_RESULTS, results_v1)
    assert adapted_papers == 413

    counts = check_inputs(results_v1)
    assert counts["papers"] == 413
    assert counts["stars"] == 1278

    sel = select_papers(results_v1, tmp_path / "selection.json")
    v2_positions: list[SkyPosition] = []
    for loaded in load_papers(sel):
        std = standardize_paper(loaded.key, loaded.contribution)
        for idx, star in enumerate(loaded.contribution.stars):
            parsed = extract_coordinate(star, std.values, star_index=idx)
            if parsed is not None:
                v2_positions.append(parsed.position)

    adapted_simbad = _adapt_legacy_simbad_cache(LEGACY_SIMBAD, simbad_v1, v2_positions)
    assert adapted_simbad == 1293
    _adapt_legacy_review_to_4file(LEGACY_REVIEW, review_v1)
    bind_review(review_v1, sel, simbad_cache=simbad_v1)

    out_dir = tmp_path / "catalog_v1"
    manifest, queue = build_catalog(
        sel,
        out_dir,
        data_version="2026-10-25-v2-offline-check",
        simbad_cache=simbad_v1,
        review_dir=review_v1,
        release=False,
    )

    # Full offline self-verification passes on all 413 papers and all stars
    verified = verify_catalog(out_dir)
    assert verified == manifest
    assert manifest.counts.papers == 413
    assert manifest.counts.source_records == 1278
    assert manifest.counts.values == 7621

    # Core scientific invariants: HVS1, US 708, S5-HVS1 each assemble cleanly with readable slugs
    star_index = json.loads(
        (out_dir / "stars" / "index.json").read_text(encoding="utf-8")
    )
    by_slug = {s["slug"]: s for s in star_index["stars"]}
    assert "hvs1" in by_slug and by_slug["hvs1"]["display_name"] == "HVS1"
    assert "us-708" in by_slug and by_slug["us-708"]["display_name"] == "US 708"
    assert "s5-hvs1" in by_slug and by_slug["s5-hvs1"]["display_name"] == "S5-HVS1"

    # HVS1 has >= 32 papers, US 708 has >= 35 papers
    hvs1_doc = json.loads((out_dir / "stars" / "hvs1.json").read_text(encoding="utf-8"))
    us708_doc = json.loads(
        (out_dir / "stars" / "us-708.json").read_text(encoding="utf-8")
    )
    assert len(hvs1_doc["sources"]) >= 32
    assert len(us708_doc["sources"]) >= 35

    # Standard-unit fixes recovered all 10 previously missed values: 22 -> 12 unstandardized!
    assert len(queue.diagnostics.unstandardized_values) == 12

    # Expected intentional rule deltas surface cleanly in the review queue:
    # (1) same_simbad_object (from dropping automatic SIMBAD back-merge)
    # (2) near_coordinates (from symmetric 1.0"-5.0" cross-paper coordinate gate)
    identity_reason_kinds = {
        r["kind"]
        for item in queue.items
        if item["kind"] == "identity"
        for r in item["reasons"]
    }
    assert "same_simbad_object" in identity_reason_kinds
    assert "near_coordinates" in identity_reason_kinds

    # Compare catalog against itself yields zero diffs
    self_diff = compare_catalogs(out_dir, out_dir)
    assert self_diff["regrouped"] == []
    assert self_diff["removed_records"] == []
    assert self_diff["content"]["removed"] == 0
    assert self_diff["content"]["added"] == 0
    assert self_diff["attributions"]["changed"] == 0
    assert self_diff["corrections"] == 128
