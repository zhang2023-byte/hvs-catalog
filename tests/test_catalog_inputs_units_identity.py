"""Tests for hvs_catalog.catalog architecture imports, paper inputs, units, identity, and association."""

from __future__ import annotations

from pathlib import Path

import pytest

from hvs_catalog.catalog import (
    CatalogError,
    assign_slugs,
    associate_papers,
    check_inputs,
    choose_display_name,
    identifier_key,
    load_papers,
    load_selection,
    sdss_query_identifier,
    select_papers,
    standardize_paper,
    standardize_value,
)
from hvs_catalog.science import (
    ArtifactRef,
    AuditMetadata,
    EvidenceAudit,
    LiteratureContribution,
    LiteratureContributionType,
    LiteratureIdentifier,
    LiteratureMetadata,
    LiteratureQuantity,
    LiteratureStar,
    LiteratureValue,
    TextEvidence,
    dump_contribution,
    load_rules,
)
from hvs_catalog.storage import (
    PdfProvenance,
    RosterDiagnostics,
    StarDiagnostics,
    final_result_dir,
    write_final_result,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ev(loc: str = "T:p1-b0", quote: str = "evidence") -> list[TextEvidence]:
    return [TextEvidence(location=loc, quote=quote)]


def _star(
    identifiers: list[str],
    quantities: list[LiteratureQuantity] | None = None,
    *,
    contrib: str = "candidates_found",
) -> LiteratureStar:
    return LiteratureStar(
        identifiers=[
            LiteratureIdentifier(value=name, evidence=_ev(quote=name))
            for name in identifiers
        ],
        contribution_type=LiteratureContributionType(
            value=contrib,  # type: ignore[arg-type]
            evidence=_ev(quote="candidate"),
        ),
        quantities=quantities or [],
    )


def _qty(
    name: str,
    *,
    value: str | None = None,
    error: str | None = None,
    lower_error: str | None = None,
    upper_error: str | None = None,
    lower_bound: str | None = None,
    upper_bound: str | None = None,
    lower_inclusive: bool | None = None,
    upper_inclusive: bool | None = None,
    unit: str | None = None,
    condition: str | None = None,
    loc: str = "T:p2-b0",
    quote: str = "row",
) -> LiteratureQuantity:
    fields = {
        k: v
        for k, v in {
            "value": value,
            "error": error,
            "lower_error": lower_error,
            "upper_error": upper_error,
            "lower_bound": lower_bound,
            "upper_bound": upper_bound,
            "lower_inclusive": lower_inclusive,
            "upper_inclusive": upper_inclusive,
            "unit": unit,
            "condition": condition,
        }.items()
        if v is not None
    }
    return LiteratureQuantity(
        quantity=name,  # type: ignore[arg-type]
        values=[LiteratureValue(**fields, evidence=_ev(loc=loc, quote=quote))],
    )


def _write_paper(
    results_root: Path,
    arxiv_id: str,
    version: str,
    stars: list[LiteratureStar],
    *,
    completion: str = "complete",
    title: str = "Test HVS Paper",
    authors: list[str] | None = None,
    error: str | None = None,
) -> Path:
    rules = load_rules()
    folder = final_result_dir(results_root, arxiv_id)
    import hashlib

    pdf_sha = hashlib.sha256(f"{arxiv_id}{version}".encode()).hexdigest()
    if completion == "failed":
        write_final_result(
            folder,
            arxiv_id=arxiv_id,
            arxiv_version=version,
            completion="failed",
            software_version="1.0.0",
            rules=rules.fingerprint,
            pdf=PdfProvenance(sha256=pdf_sha, origin={"kind": "arxiv"}),
            roster=RosterDiagnostics(status="failed", issues=[], rejected={}),
            stars=[],
            error=error or "Extraction failed",
        )
        return folder

    contribution = LiteratureContribution(
        metadata=LiteratureMetadata(
            arxiv_id=arxiv_id,
            version=version,
            title=title,
            authors=authors or ["Alice Author"],
        ),
        stars=stars,
        notes=[],
    )
    science_bytes = dump_contribution(contribution).encode("utf-8")
    import hashlib

    sci_sha = hashlib.sha256(science_bytes).hexdigest()
    audit = EvidenceAudit(
        metadata=AuditMetadata(
            arxiv_id=arxiv_id,
            arxiv_version=version,
            result_ref=ArtifactRef(path="literature_contribution.json", sha256=sci_sha),
        ),
        quote_mismatches=[],
    )
    star_diags = [
        StarDiagnostics(
            roster_index=i,
            result_index=i,
            status="complete" if completion == "complete" else "partial",
            issues=[],
            rejected={},
        )
        for i in range(len(stars))
    ]
    write_final_result(
        folder,
        arxiv_id=arxiv_id,
        arxiv_version=version,
        completion=completion,  # type: ignore[arg-type]
        software_version="1.0.0",
        rules=rules.fingerprint,
        pdf=PdfProvenance(sha256=pdf_sha, origin={"kind": "arxiv"}),
        roster=RosterDiagnostics(status="complete", issues=[], rejected={}),
        stars=star_diags,
        contribution=contribution,
        audit=audit,
    )
    return folder


# --- Inputs & Selection ---


def test_check_inputs_and_select_papers_roundtrip(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["Gaia DR3 1234567890123456789"],
                [_qty("radial_velocity", value="500", unit="km/s")],
            )
        ],
    )
    _write_paper(results, "2601.00002", "v1", [])  # empty roster is valid
    _write_paper(
        results,
        "astro-ph/0501177",
        "v1",
        [_star(["SDSS J090745.0+024507"])],
        completion="partial",
    )

    counts = check_inputs(results)
    assert counts == {
        "papers": 3,
        "empty_papers": 1,
        "stars": 2,
        "values": 1,
        "audit_observations": 0,
    }

    sel_path = tmp_path / "builds" / "selection.json"
    selection = select_papers(results, sel_path)
    assert selection.format_version == 1
    assert len(selection.papers) == 3

    # Refuses to overwrite existing selection.json
    with pytest.raises(CatalogError, match="already exists"):
        select_papers(results, sel_path)

    loaded_sel = load_selection(sel_path)
    papers = load_papers(loaded_sel)
    assert [p.key for p in papers] == [
        "2601.00001v1",
        "2601.00002v1",
        "astro-ph/0501177v1",
    ]
    assert papers[2].pdf_url == "https://arxiv.org/pdf/astro-ph/0501177v1"


def test_inputs_reject_failed_tampered_and_symlink(tmp_path: Path) -> None:
    results = tmp_path / "results"
    _write_paper(results, "2601.00001", "v1", [], completion="failed")
    with pytest.raises(CatalogError, match="failed"):
        check_inputs(results)

    # Tampered file fails load_papers
    results2 = tmp_path / "results2"
    folder = _write_paper(results2, "2601.00001", "v1", [_star(["HVS1"])])
    sel_path = tmp_path / "sel.json"
    select_papers(results2, sel_path)
    sci = folder / "literature_contribution.json"
    sci.write_text(sci.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(CatalogError):
        load_papers(load_selection(sel_path))

    # Symlink rejected
    results3 = tmp_path / "results3"
    results3.mkdir()
    (results3 / "2601.00001").symlink_to(folder)
    with pytest.raises(CatalogError):
        check_inputs(results3)


# --- Standard units (3-layer Decimal pipeline) ---


@pytest.mark.parametrize(
    (
        "quantity",
        "val_kwargs",
        "expected_unit",
        "expected_field",
        "expected_str",
        "approx",
    ),
    [
        (
            "galactic_rest_frame_velocity",
            {"value": "1,200", "unit": "km/s"},
            "km/s",
            "value",
            "1200",
            False,
        ),
        (
            "galactic_rest_frame_velocity",
            {"value": "1,051.5", "unit": r"$\mathrm{km\,s^{-1}}$"},
            "km/s",
            "value",
            "1051.5",
            False,
        ),
        (
            "radial_velocity",
            {"value": "~500000", "unit": "m/s"},
            "km/s",
            "value",
            "500.000",
            True,
        ),
        ("distance", {"value": "5099", "unit": "pc"}, "kpc", "value", "5.099", False),
        (
            "galactocentric_radius",
            {"value": "1.2 × 10^1", "unit": "kpc"},
            "kpc",
            "value",
            "12",
            False,
        ),
        ("parallax", {"value": "150", "unit": "μas"}, "mas", "value", "0.150", False),
        (
            "proper_motion_ra",
            {"value": "-0.05", "unit": "arcsec/yr"},
            "mas/yr",
            "value",
            "-50.00",
            False,
        ),
        (
            "ra",
            {"value": "9^h07^m45^s.0", "unit": "hourangle"},
            "deg",
            "value",
            "136.9375000000000000000000000",
            False,
        ),
        (
            "ra",
            {"value": "09h33m20s.85", "unit": "hourangle"},
            "deg",
            "value",
            "143.3368750000000000000000000",
            False,
        ),
        (
            "dec",
            {"value": "+02:45:07", "unit": "dms"},
            "deg",
            "value",
            "2.751944444444444444444444444",
            False,
        ),
        (
            "bound_probability",
            {"upper_bound": "0.5", "upper_inclusive": False},
            "1",
            "upper_bound",
            "0.5",
            False,
        ),
        ("unbound_probability", {"value": "0.54"}, "1", "value", "0.54", False),
        (
            "unbound_probability",
            {"value": "85", "unit": "%"},
            "1",
            "value",
            "0.85",
            False,
        ),
    ],
)
def test_standardize_value_happy_paths(
    quantity: str,
    val_kwargs: dict[str, object],
    expected_unit: str,
    expected_field: str,
    expected_str: str,
    approx: bool,
) -> None:
    std, reason = standardize_value(quantity, val_kwargs)
    assert reason is None
    assert std is not None
    assert std.unit == expected_unit
    assert getattr(std, expected_field) == expected_str
    assert std.approximate is approx


def test_standardize_value_deg_plus_minus_mas_and_fail_closed() -> None:
    std, reason = standardize_value(
        "ra", {"value": "136.9375", "error": "3.6", "unit": "deg ± mas"}
    )
    assert reason is None and std is not None
    assert std.unit == "deg"
    assert std.value == "136.9375"
    assert std.error == "0.000001"

    # Fail-closed cases (real 12-item edge cases)
    for quantity, payload in [
        ("distance", {"value": "16.276", "unit": "mag"}),
        ("galactocentric_radius", {"value": "60 (d/55)", "unit": "kpc"}),
        ("parallax", {"value": "0.117 - Z", "unit": "mas"}),
        (
            "proper_motion_ra",
            {"value": "0.53", "error": "0.25(stat) ± 0.33(sys)", "unit": "mas/yr"},
        ),
        ("distance", {"value": "5099", "unit": "pc (column header reads kpc)"}),
        (
            "galactic_rest_frame_velocity",
            {"value": "1,5", "unit": "km/s"},
        ),  # European decimal comma rejected
    ]:
        bad, err = standardize_value(quantity, payload)
        assert bad is None
        assert err is not None


# --- Identifier whitelist, display name ranking, and slugs ---


def test_identifier_whitelist_and_sdss_truncation() -> None:
    # Existing & expanded unambiguous catalogs
    assert (
        identifier_key("Gaia DR3 Source ID 577294697514301440")
        == "Gaia DR3 577294697514301440"
    )
    assert identifier_key("DESI J123456.78+123456.7") == "DESI J123456.78+123456.7"
    assert (
        identifier_key("AllWISE J090744.99+024506.9") == "ALLWISE J090744.99+024506.9"
    )
    assert identifier_key("GD 492") == "GD 492"
    assert identifier_key("PB 3877") == "PB 3877"
    assert identifier_key("PG 1610+062") == "PG 1610+062"
    assert identifier_key("LHS 292") == "LHS 292"
    assert identifier_key("BPS CS 22892-052") == "BPS CS 22892-052"
    assert identifier_key("Feige 34") == "FEIGE 34"
    assert identifier_key("Ton 202") == "TON 202"
    assert identifier_key("PSR J0437−4715") == "PSR J0437-4715"
    assert identifier_key("[BGK2006] HV 1") == "[BGK2006] HV 1"

    # Never auto-merge local or bare names
    for local in (
        "HVS1",
        "HVS-4",
        "HiVel 3",
        "US 708",
        "B485",
        "D6-1",
        "J090745.0+024507",
        "Gaia 577294697514301440",
        "Star 1",
    ):
        assert identifier_key(local) is None

    # SDSS truncation (never rounding)
    assert (
        sdss_query_identifier("SDSS J090744.999+024506.89")
        == "SDSS J090744.99+024506.8"
    )


def test_display_name_vote_category_ranking_and_slugs() -> None:
    # Multi-paper consensus HVS1 beats SDSS
    hvs1_nodes = [
        ("0709.1471v2#/stars/0", _star(["HVS1", "SDSS J090744.99+024506.9"])),
        ("0801.3479v2#/stars/0", _star(["HVS1"])),
        ("0805.1050v1#/stars/1", _star(["HVS 1"])),
    ]
    assert choose_display_name(hvs1_nodes) == "HVS1"

    # Single-paper tie: Gaia DR3 beats survey-local HVS-4
    single_nodes = [
        ("2608.05814v1#/stars/3", _star(["HVS-4", "Gaia DR3 3703665236962337152"])),
    ]
    assert choose_display_name(single_nodes) == "Gaia DR3 3703665236962337152"

    # Generic row label fallback appends earliest bare arXiv ID chronologically (2005 beats 2007!)
    generic_nodes = [
        ("0709.1471v1#/stars/0", _star(["ID 24"])),
        ("astro-ph/0501177v1#/stars/0", _star(["ID 24"])),
    ]
    assert choose_display_name(generic_nodes) == "ID 24 (astro-ph/0501177)"

    # All-digit fallback (no catalog_id!)
    digit_nodes = [("2601.00001v1#/stars/0", _star(["42"]))]
    assert choose_display_name(digit_nodes) == "42 (2601.00001)"

    # Slugs & deterministic chronological collision disambiguation
    slugs = assign_slugs(
        [
            ("HVS1", ["0709.1471v2#/stars/0"]),
            ("HiVel14", ["0709.1471v1#/stars/0", "astro-ph/0501177v1#/stars/0"]),
            ("Hivel14", ["2011.10206v1#/stars/0"]),
        ]
    )
    assert slugs == ["hvs1", "hivel14-astro-ph-0501177", "hivel14-2011-10206"]


def test_coordinate_reference_frames_and_symlink_rejection(tmp_path: Path) -> None:
    from hvs_catalog.catalog.identity import extract_coordinate, separation_arcsec
    from hvs_catalog.catalog.models import SkyPosition

    # 1. FK5/J2000 & FK4/B1950 transform statically into ICRS; non-equatorial & conflicting frames return None
    fk5_star = _star(
        ["FK5Star"],
        [
            _qty("ra", value="150.0", unit="deg", condition="FK5 J2000"),
            _qty("dec", value="20.0", unit="deg", condition="FK5 J2000"),
        ],
    )
    fk4_star = _star(
        ["FK4Star"],
        [
            _qty("ra", value="149.2932", unit="deg", condition="FK4 B1950"),
            _qty("dec", value="20.2405", unit="deg", condition="FK4 B1950"),
        ],
    )
    galactic_star = _star(
        ["GalStar"],
        [
            _qty("ra", value="150.0", unit="deg", condition="Galactic coordinates"),
            _qty("dec", value="20.0", unit="deg", condition="Galactic coordinates"),
        ],
    )
    conflict_star = _star(
        ["ConflictStar"],
        [
            _qty("ra", value="150.0", unit="deg", condition="ICRS FK5 J2000"),
            _qty("dec", value="20.0", unit="deg", condition="ICRS FK5 J2000"),
        ],
    )
    contrib = LiteratureContribution(
        metadata=LiteratureMetadata(
            arxiv_id="2601.00099", version="v1", title="Frames", authors=["Author"]
        ),
        stars=[fk5_star, fk4_star, galactic_star, conflict_star],
        notes=[],
    )
    std = standardize_paper("2601.00099v1", contrib)
    p_fk5 = extract_coordinate(fk5_star, std.values, star_index=0)
    p_fk4 = extract_coordinate(fk4_star, std.values, star_index=1)
    assert (
        p_fk5 is not None
        and p_fk5.position.frame == "fk5"
        and p_fk5.position.equinox == "J2000"
    )
    assert not p_fk5.frame_assumed
    assert (
        p_fk4 is not None
        and p_fk4.position.frame == "fk4"
        and p_fk4.position.equinox == "B1950"
    )
    assert not p_fk4.frame_assumed
    # FK5 J2000 (150, 20) is within 0.1" of ICRS (150, 20); FK4 B1950 rotates significantly (~0.7 deg in RA)
    assert (
        separation_arcsec(
            p_fk5.position, SkyPosition(ra_deg=150.0, dec_deg=20.0, frame="icrs")
        )
        < 0.1
    )
    assert (
        separation_arcsec(
            p_fk4.position, SkyPosition(ra_deg=150.0, dec_deg=20.0, frame="icrs")
        )
        < 120.0
    )
    assert extract_coordinate(galactic_star, std.values, star_index=2) is None
    assert extract_coordinate(conflict_star, std.values, star_index=3) is None
    disputed = fk5_star.model_copy(deep=True)
    disputed.quantities[0].values[0].condition = (
        "FK5 J2000. This published right ascension is disputed and "
        "must not be used for coordinate matching."
    )
    assert extract_coordinate(disputed, std.values, star_index=0) is not None
    disputed.quantities[0].values[0].condition = "FK5 J2000. 论文坐标有争议。"
    assert (
        extract_coordinate(
            disputed, std.values, star_index=0, allow_coordinate_matching=False
        )
        is None
    )

    # 2. Symlink results_root is rejected BEFORE .resolve()
    real_results = tmp_path / "real_results"
    _write_paper(real_results, "2601.00010", "v1", [_star(["HD 1"])])
    link_results = tmp_path / "link_results"
    link_results.symlink_to(real_results)
    with pytest.raises(CatalogError, match="Symbolic link"):
        select_papers(link_results, tmp_path / "sel.json")


# --- Association: symmetric 1"/5" rule, Gaia conflict, same-paper close-coordinate guard ---


def test_association_symmetric_coordinate_gate_and_guards(tmp_path: Path) -> None:
    results = tmp_path / "results"
    # Paper A: Star 0 at (150.0, 20.0); Star 1 at (150.0, 20.0) SAME PAPER -> blocked!
    # Paper B: Star 0 at (150.0, 20.0002) (~0.72" <= 1.0") -> auto-merge with A#/stars/0!
    # Paper C: Star 0 at (150.0, 20.0006) (~2.16", 1" < d <= 5") -> NOT auto-merged, near_coordinates!
    # Paper D: Star 0 same Gaia DR3 ID as E, but E has conflicting Gaia DR3 ID -> Gaia conflict!
    _write_paper(
        results,
        "2601.00001",
        "v1",
        [
            _star(
                ["StarA"],
                [
                    _qty("ra", value="150.0", unit="deg", condition="ICRS"),
                    _qty("dec", value="20.0", unit="deg", condition="ICRS"),
                ],
            ),
            _star(
                ["StarB"],
                [
                    _qty("ra", value="150.0", unit="deg", condition="ICRS"),
                    _qty("dec", value="20.0", unit="deg", condition="ICRS"),
                ],
            ),
        ],
    )
    _write_paper(
        results,
        "2601.00002",
        "v1",
        [
            _star(
                ["CloseMatch"],
                [
                    _qty("ra", value="150.0", unit="deg", condition="ICRS"),
                    _qty("dec", value="20.0002", unit="deg", condition="ICRS"),
                ],
            ),
        ],
    )
    _write_paper(
        results,
        "2601.00003",
        "v1",
        [
            _star(
                ["OuterRingMatch"],
                [
                    _qty("ra", value="150.0", unit="deg", condition="ICRS"),
                    _qty("dec", value="20.0006", unit="deg", condition="ICRS"),
                ],
            ),
        ],
    )
    _write_paper(
        results,
        "2601.00004",
        "v1",
        [
            _star(["HD 12345", "Gaia DR3 1111111111111111111"]),
        ],
    )
    _write_paper(
        results,
        "2601.00005",
        "v1",
        [
            _star(["HD 12345", "Gaia DR3 2222222222222222222"]),
        ],
    )

    sel = select_papers(results, tmp_path / "sel.json")
    papers = {p.key: p for p in load_papers(sel)}
    standardized = {
        key: standardize_paper(key, p.contribution) for key, p in papers.items()
    }

    groups = associate_papers(papers, standardized)
    group_sets = [set(g) for g in groups.groups()]

    # Same-paper stars 2601.00001v1#/stars/0 and /stars/1 MUST NOT auto-merge
    assert any(
        "2601.00001v1#/stars/0" in g and "2601.00001v1#/stars/1" not in g
        for g in group_sets
    )
    assert any(
        "2601.00001v1#/stars/1" in g and "2601.00001v1#/stars/0" not in g
        for g in group_sets
    )
    assert len(groups.same_paper_close_pairs) == 1

    # 2601.00002v1#/stars/0 (0.72") auto-merged with 2601.00001v1#/stars/0
    assert any(
        {"2601.00001v1#/stars/0", "2601.00002v1#/stars/0"} <= g for g in group_sets
    )

    # 2601.00003v1#/stars/0 (2.16" > 1.0") NOT auto-merged, recorded in near_coordinate_pairs
    assert {"2601.00003v1#/stars/0"} in group_sets
    assert any(
        "2601.00003v1#/stars/0" in (p.left, p.right)
        for p in groups.near_coordinate_pairs
    )

    # HD 12345 pair blocked by Gaia DR3 conflict
    assert {"2601.00004v1#/stars/0"} in group_sets
    assert {"2601.00005v1#/stars/0"} in group_sets
    assert any(
        not e.accepted
        and e.method == "identifier"
        and e.details.get("identifier") == "HD 12345"
        for e in groups.edges
    )
