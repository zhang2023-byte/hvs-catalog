import csv
import json
import re

import pytest
from _site_catalog import GAIA, REPOSITORY, coordinate_edge, release, sample_release
from test_catalog_build_verify_compare import _cand, _FakeSimbadClient
from test_catalog_inputs_units_identity import _qty, _star, _write_paper

from hvs_catalog.catalog import build_catalog, fetch_simbad, select_papers
from hvs_catalog.site import build_site


def test_scientific_projections_share_one_default(tmp_path):
    catalog = release(
        tmp_path,
        [
            _star(
                ["HD 99"],
                [
                    _qty(
                        "radial_velocity",
                        value="-3.00",
                        lower_error="0.20",
                        upper_error="0.2",
                        unit="km/s",
                    ),
                    _qty(
                        "distance",
                        value="12",
                        lower_error="unknown",
                        upper_error="unclear",
                        unit="mag",
                    ),
                ],
            )
        ],
    )
    output = tmp_path / "public"
    build_site(catalog, output, "https://github.com/a/b")
    (row,) = json.loads((output / "index.json").read_text())["rows"]
    view = json.loads((output / "views" / (row["slug"] + ".json")).read_text())
    assert (
        row["values"]["radial_velocity"]["display"]
        == view["latest"]["radial_velocity"]["display"]
        == "−3.00 ± 0.20"
    )
    assert (
        view["literature"][0]["cells"]["distance"]["main"]["table_display"]
        == "12 +unclear −unknown mag"
    )
    with (output / "downloads/stars.csv").open() as stream:
        (record,) = csv.DictReader(stream)
    assert record["rv_km_s"] == "-3.00"


def test_reviewed_identity_evidence_and_coordinates(tmp_path):
    catalog = sample_release(tmp_path)
    coordinate_edge(catalog, accepted=True)
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    raw = (output / "views/example.json").read_text()
    assert not re.search(
        r"[TI]:p\d+-b\d+|[a-f0-9]{64}|warnings|private-|raw_response", raw
    )
    view = json.loads(raw)
    assert view["position_note"]
    assert (
        view["coordinates"]["text"]
        == "RA 00:00:00.00  Dec −10:00:00.0 (de Vries et al. 2020)"
    )
    assert view["coordinates"]["copy"] == "00:00:00.00 -10:00:00.0"
    assert view["simbad"] is None
    assert "simbad_url" not in view and "gaia_url" not in view
    assert view["aliases"] == ["Alias–A", "Alias C", "SDSS J1234+1234"]
    assert view["more_aliases"] == ["SDSS J4321+4321", "Reviewed Alias"]
    corrected = view["latest"]["bound_probability"]
    assert corrected["reported"] == "PDF-corrected value: 40 %"
    assert corrected["correction_notice"] == "Corrected against the fixed PDF."
    assert [p["quotes"] for p in corrected["evidence"]] == [
        [{"text": "40%", "label": "PDF correction"}],
        [{"text": "row", "label": "Original extraction evidence"}],
    ]
    assert view["latest"]["distance"]["display"] == "2–5"
    assert view["latest"]["galactocentric_radius"]["display"] == "< 6"
    assert view["latest"]["radial_velocity"]["display"] == "−20 +1 −2"


def test_default_tiers_submission_order_and_first_tie(tmp_path):
    results = tmp_path / "results"
    for key, version, value in [
        ("2001.00001", "v9", "1"),
        ("2001.00002", "v1", "2"),
        ("2002.00001", "v1", "3"),
    ]:
        rv = _qty("radial_velocity", value=value, error="1", unit="km/s")
        rv.values.extend(
            _qty("radial_velocity", value="99", error="2", unit="km/s").values
        )
        _write_paper(
            results, key, version, [_star([GAIA], [rv])], authors=["van Dijk, E."]
        )
    probability = _qty("bound_probability", value="~0.130", unit="1")
    _write_paper(
        results,
        "2101.00001",
        "v1",
        [
            _star(
                [GAIA],
                [_qty("radial_velocity", lower_bound="444", unit="km/s"), probability],
            )
        ],
    )
    catalog = tmp_path / "catalog"
    build_catalog(
        select_papers(results, tmp_path / "selection.json"),
        catalog,
        data_version="test",
    )
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    view = json.loads(next((output / "views").glob("*.json")).read_bytes())
    rv = view["latest"]["radial_velocity"]
    assert rv["display"] == "3 ± 1" and rv["source"]["label"] == "van Dijk 2020"
    assert view["latest"]["bound_probability"]["display"] == "~0.130"
    assert "unbound_probability" not in view["latest"]


def test_conflicting_gaia_ids_refuse_whole_build(tmp_path):
    catalog = release(tmp_path, [_star(["Gaia DR3 12345", "Gaia EDR3 67890"])])
    with pytest.raises(ValueError, match="Conflicting Gaia"):
        build_site(catalog, tmp_path / "site", REPOSITORY)
    assert not (tmp_path / "site").exists()


def test_coordinate_matched_simbad_takes_precedence(tmp_path):
    results = tmp_path / "results"
    _write_paper(
        results,
        "2001.00001",
        "v1",
        [
            _star(
                ["LocalStar"],
                [
                    _qty("ra", value="200.0", unit="deg", condition="ICRS"),
                    _qty("dec", value="10", unit="deg", condition="ICRS"),
                ],
            )
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    cache = tmp_path / "cache"
    fetch_simbad(
        sel,
        cache,
        client=_FakeSimbadClient(
            {
                "pos:200.0000,10.0000": (
                    [_cand("HD 7", 200.0001, 10, ["Gaia DR3 9876"])],
                    None,
                )
            }
        ),
    )
    catalog = tmp_path / "catalog"
    build_catalog(sel, catalog, data_version="test", simbad_cache=cache)
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    view = json.loads(next((output / "views").glob("*.json")).read_bytes())
    assert (
        view["coordinates"]["ra"] == "200.0001"
        and "(SIMBAD)" in view["coordinates"]["text"]
        and view["coordinates"]["copy"] == "13:20:00.02 +10:00:00.0"
    )
    assert not view["position_note"]
    assert view["gaia"] == "9876"
    assert "simbad_url" not in view and "gaia_url" not in view
    assert view["simbad"] == {
        "label": "SIMBAD (2026-11-28)",
        "main_id": "HD 7",
        "object_type": "HV*",
        "spectral_type": "",
        "photometry": [],
        "matched_by_position": True,
        "archived_date": "2026-11-28",
        "summary": "HD 7 · Type HV* · matched by position",
        "photometry_text": "",
    }


def test_archived_simbad_summary_formats_type_spectral_and_photometry(tmp_path):
    from hvs_catalog.catalog import SimbadCandidate, SkyPosition

    results = tmp_path / "results"
    _write_paper(
        results,
        "2001.00001",
        "v1",
        [
            _star(["HD 10"]),
            _star(["HD 20"]),
        ],
    )
    sel = select_papers(results, tmp_path / "selection.json")
    cache = tmp_path / "cache"
    fetch_simbad(
        sel,
        cache,
        client=_FakeSimbadClient(
            {
                "id:HD 10": (
                    [
                        SimbadCandidate(
                            main_id="NGC  5904   191",
                            aliases=["HD 10", "NGC  5904   191"],
                            position=SkyPosition(
                                ra_deg=15.0, dec_deg=-5.0, frame="icrs"
                            ),
                            fields={
                                "main_id": {"value": "NGC  5904   191"},
                                "otype": {"value": "HV*"},
                                "sp_type": {"value": "B3-6Ve"},
                                "ra": {"value": 15.0, "unit": "deg"},
                                "dec": {"value": -5.0, "unit": "deg"},
                            },
                            photometry=[
                                {
                                    "band": "K",
                                    "fields": {"flux": {"value": 10.8800001}},
                                },
                                {
                                    "band": "G",
                                    "fields": {"flux": {"value": 15.3087997}},
                                },
                                {"band": "V", "fields": {"flux": {"value": -0.044}}},
                                {"band": "u", "fields": {"flux": {"value": 19.654}}},
                                {
                                    "band": "J",
                                    "fields": {"flux": {"value": 12.0950003}},
                                },
                            ],
                        )
                    ],
                    None,
                ),
                "id:HD 20": (
                    [
                        SimbadCandidate(
                            main_id="HD  20",
                            aliases=["HD 20"],
                            position=SkyPosition(
                                ra_deg=20.0, dec_deg=5.0, frame="icrs"
                            ),
                            fields={
                                "main_id": {"value": "HD  20"},
                                "otype": {"value": "*"},
                                "ra": {"value": 20.0, "unit": "deg"},
                                "dec": {"value": 5.0, "unit": "deg"},
                            },
                            photometry=[],
                        )
                    ],
                    None,
                ),
            }
        ),
    )
    catalog = tmp_path / "catalog"
    build_catalog(sel, catalog, data_version="test", simbad_cache=cache)
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    view_10 = json.loads((output / "views/hd-10.json").read_bytes())
    assert view_10["simbad"] == {
        "label": "SIMBAD (2026-11-28)",
        "main_id": "NGC 5904 191",
        "object_type": "HV*",
        "spectral_type": "B3-6Ve",
        "photometry": ["u 19.65", "V −0.04", "G 15.31", "J 12.10", "K 10.88"],
        "matched_by_position": False,
        "archived_date": "2026-11-28",
        "summary": "NGC 5904 191 · Type HV* · SpT B3-6Ve",
        "photometry_text": "u 19.65 · V −0.04 · G 15.31 · J 12.10 · K 10.88",
    }
    view_20 = json.loads((output / "views/hd-20.json").read_bytes())
    assert view_20["simbad"]["main_id"] == ""
    assert view_20["simbad"]["summary"] == "Type *"
    assert view_20["simbad"]["photometry_text"] == ""
    index = json.loads((output / "index.json").read_bytes())
    assert "object_types" not in index
    assert index["spectral_classes"] == ["B", "Unclassified"]
    rows_by_slug = {row["slug"]: row for row in index["rows"]}
    assert rows_by_slug["hd-10"]["spectral_type"] == "B3-6Ve"
    assert rows_by_slug["hd-10"]["spectral_class"] == "B"
    assert rows_by_slug["hd-20"]["spectral_type"] == ""
    assert rows_by_slug["hd-20"]["spectral_class"] == ""


def test_unified_spectral_class_mapping():
    from hvs_catalog.site._views import (
        SPECTRAL_CLASS_ORDER,
        filter_options,
        spectral_class,
    )

    assert spectral_class("B3-6Ve") == "B"
    assert spectral_class("A5II-IIIkA0mA0") == "A"
    assert spectral_class("F5") == "F"
    assert spectral_class("G8IV") == "G"
    assert spectral_class("K5II") == "K"
    assert spectral_class("M0.0III") == "M"
    assert spectral_class("sdB+K3V") == "Subdwarf (sd)"
    assert spectral_class("sdOHe") == "Subdwarf (sd)"
    assert spectral_class("D6") == "White dwarf (D)"
    assert spectral_class("DAB:") == "White dwarf (D)"
    assert spectral_class("CEMP-s") == "Carbon / CEMP"
    assert spectral_class("C-H3.5") == "Carbon / CEMP"
    assert spectral_class("?") == "Other"
    assert spectral_class("") == ""

    rows = [
        {"spectral_class": "White dwarf (D)"},
        {"spectral_class": "B"},
        {"spectral_class": ""},
    ]
    assert filter_options(rows, "spectral_class", SPECTRAL_CLASS_ORDER) == [
        "B",
        "White dwarf (D)",
        "Unclassified",
    ]


def test_compact_latex_and_absolute_values_survive_html_cleanup(tmp_path):
    text = r"<table><tr><td>$0<v<v_{esc}$</td><td>|v| and mean <v></td></tr></table>"
    catalog = release(
        tmp_path,
        [
            _star(
                ["Gaia DR3 Source ID 577294697514301440"],
                [_qty("distance", value="2", unit="kpc", quote=text)],
            )
        ],
    )
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    view = json.loads(next((output / "views").glob("*.json")).read_bytes())
    assert (
        view["latest"]["distance"]["evidence"][0]["quotes"][0]["text"]
        == r"$0<v<v_{esc}$ | |v| and mean <v>"
    )
    assert view["gaia"] == "577294697514301440"


def test_index_sort_keys_preserve_decimal_order_and_finite_json(tmp_path):
    stars = [
        _star([name], [_qty("galactic_rest_frame_velocity", value=n, unit="km/s")])
        for name, n in [
            ("A", "501.00000000000001"),
            ("Z", "501.00000000000002"),
            ("Big", "1e400"),
        ]
    ]
    catalog = release(tmp_path, stars)
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)

    def invalid(token):
        raise ValueError(token)

    rows = json.loads((output / "index.json").read_bytes(), parse_constant=invalid)[
        "rows"
    ]
    assert [
        row["name"]
        for row in sorted(
            rows,
            key=lambda row: row["values"]["galactic_rest_frame_velocity"]["sort_value"],
            reverse=True,
        )
    ] == ["Big", "Z", "A"]


def test_papers_view_and_bibtex_formatting(tmp_path):
    from hvs_catalog.site._views import bibtex_entry

    results = tmp_path / "results"
    _write_paper(
        results,
        "astro-ph/0501177",
        "v1",
        [_star(["HVS1", "Gaia DR3 577294697514301440"])],
        title="Discovery of an Unbound Star & Halo",
        authors=[
            "Warren R. Brown",
            "Margaret J. Geller",
            "Scott J. Kenyon",
            "M. Kurtz",
        ],
    )
    _write_paper(
        results,
        "2001.00002",
        "v2",
        [_star(["HVS1", "Gaia DR3 577294697514301440"]), _star(["US 708"])],
        title="100% Fast Stars",
        authors=["Alice Smith"],
    )
    catalog = tmp_path / "catalog"
    build_catalog(
        select_papers(results, tmp_path / "selection.json"),
        catalog,
        data_version="test",
    )
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    papers = json.loads((output / "papers.json").read_bytes())
    assert papers["paper_count"] == 2
    assert papers["contributing_papers"] == 2
    assert papers["star_count"] == 2
    assert [p["id"] for p in papers["papers"]] == ["2001.00002v2", "astro-ph/0501177v1"]
    newer, older = papers["papers"]
    assert newer["year"] == 2020
    assert newer["star_count"] == 2
    assert [s["name"] for s in newer["stars"]] == [
        "Gaia DR3 577294697514301440",
        "US 708",
    ]
    assert newer["authors"] == "Alice Smith"
    assert older["year"] == 2005
    assert (
        older["authors"]
        == "Warren R. Brown, Margaret J. Geller, Scott J. Kenyon et al."
    )
    assert r"title = {{Discovery of an Unbound Star \& Halo}}" in older["bibtex"]
    assert "eprint = {astro-ph/0501177}" in older["bibtex"]
    assert "url = {https://arxiv.org/abs/astro-ph/0501177v1}" in older["bibtex"]
    assert r"title = {{100\% Fast Stars}}" in newer["bibtex"]
    assert "@article{Brown2005_0501177," in older["bibtex"]
    assert "@article{Smith2020_2001_00002," in newer["bibtex"]

    entry = bibtex_entry(
        "1204.4755v1",
        {
            "authors": ["José de Vries"],
            "title": r"CD-62\degree1346 & 100%",
        },
    )
    assert "@article{Vries2012_1204_4755," in entry
    assert r"CD-62\degree1346 \& 100\%" in entry
