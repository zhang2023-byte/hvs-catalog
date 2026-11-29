"""Tests for SIMBAD cache, query resolution, TAP client, and science projection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_catalog_inputs_units_identity import _star

from hvs_catalog.catalog import (
    CatalogError,
    SimbadCandidate,
    SimbadQuery,
    SimbadResponse,
    SkyPosition,
)
from hvs_catalog.catalog.simbad import (
    AstroquerySimbadClient,
    SimbadCache,
    SimbadResolution,
    build_published_simbad,
    compact_simbad_summary,
    project_simbad_science,
    query_key,
    resolve_simbad,
)


def _cand(
    main_id: str,
    *,
    aliases: list[str] | None = None,
    ra: float = 150.0,
    dec: float = 20.0,
    fields: dict | None = None,
    photometry: list | None = None,
) -> SimbadCandidate:
    return SimbadCandidate(
        main_id=main_id,
        aliases=aliases or [main_id],
        position=SkyPosition(ra_deg=ra, dec_deg=dec, frame="icrs"),
        fields=fields
        or {
            "main_id": {"value": main_id},
            "otype": {"value": "HV*"},
            "otype_txt": {"value": "HV*"},
            "ra": {"value": ra, "unit": "deg"},
            "ra_prec": {"value": 14},
            "dec": {"value": dec, "unit": "deg"},
            "pmra": {"value": -1.25, "unit": "mas / yr"},
            "pmdec": {"value": 0.45, "unit": "mas / yr"},
            "plx_value": {"value": 0.1907, "unit": "mas"},
            "plx_err": {"value": 0.553, "unit": "mas"},
            "rvz_radvel": {"value": 831.2, "unit": "km / s"},
            "rvz_type": {"value": "v"},
            "rvz_err": {"value": 8.9, "unit": "km / s"},
            "nbref": {"value": 42},
        },
        photometry=photometry
        or [
            {
                "band": "G",
                "fields": {
                    "filter": {"value": "G"},
                    "flux": {"value": 19.919971466064453},
                    "flux_err": {"value": 0.0055},
                    "system": {"value": "V"},
                    "qual": {"value": "C"},
                    "bibcode": {"value": "2020yCat.1350....0G"},
                    "oidref": {"value": 999},
                },
            }
        ],
    )


def _resp(
    query: SimbadQuery,
    candidates: list[SimbadCandidate] | None = None,
    *,
    error: str | None = None,
) -> SimbadResponse:
    return SimbadResponse(
        query=query,
        queried_at="2026-11-28T12:00:00+00:00",
        client_version="0.4.11",
        candidates=candidates or [],
        raw_response=["<VOTABLE/>"],
        error=error,
    )


def test_simbad_cache_write_read_and_tamper_detection(tmp_path: Path) -> None:
    cache = SimbadCache(tmp_path / "simbad-cache")
    q = SimbadQuery(method="identifier", identifier="Gaia DR3 577294697514301440")
    r = _resp(q, [_cand("[BGK2006] HV 1", aliases=["Gaia DR3 577294697514301440"])])

    key, digest = cache.write(r)
    assert key == query_key(q)

    read_back = cache.read(q)
    assert read_back is not None
    assert read_back[0] == r
    assert read_back[1] == digest

    # Tampering cached JSON fails sha256 verification
    cached_file = tmp_path / "simbad-cache" / f"{key}.json"
    raw = json.loads(cached_file.read_text(encoding="utf-8"))
    raw["response"]["candidates"][0]["main_id"] = "TAMPERED"
    cached_file.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(CatalogError, match="sha256 verification"):
        cache.read(q)


def test_simbad_resolve_identifier_first_conflict_ambiguous_and_failed(
    tmp_path: Path,
) -> None:
    cache = SimbadCache(tmp_path / "cache")

    # 1. Identifier match succeeds with Gaia DR3 + SDSS truncation query
    star = _star(["Gaia DR3 577294697514301440"])
    q_id = SimbadQuery(method="identifier", identifier="Gaia DR3 577294697514301440")
    cache.write(
        _resp(q_id, [_cand("[BGK2006] HV 1", aliases=["Gaia DR3 577294697514301440"])])
    )
    res = resolve_simbad([("2601.00001v1#/stars/0", star)], {}, cache)
    assert res.status == "matched"
    assert res.method == "identifier"
    assert res.selected is not None and res.selected.main_id == "[BGK2006] HV 1"

    # 2. Service error stays `failed`, never `not_found`
    star_err = _star(["HD 999999"])
    q_err = SimbadQuery(method="identifier", identifier="HD 999999")
    cache.write(_resp(q_err, [], error="RemoteServiceError: timeout"))
    res_err = resolve_simbad([("2601.00002v1#/stars/0", star_err)], {}, cache)
    assert res_err.status == "failed"

    # 3. Missing cache stays `not_queried`
    star_missing = _star(["HD 111111"])
    res_miss = resolve_simbad([("2601.00003v1#/stars/0", star_missing)], {}, cache)
    assert res_miss.status == "not_queried"

    # 4. Gaia release conflict between reported ID and SIMBAD alias -> `conflict`
    star_conf = _star(["HD 55555", "Gaia DR3 1111111111111111111"])
    q_conf = SimbadQuery(method="identifier", identifier="HD 55555")
    cache.write(
        _resp(q_conf, [_cand("HD 55555", aliases=["Gaia DR3 2222222222222222222"])])
    )
    cache.write(
        _resp(
            SimbadQuery(method="identifier", identifier="Gaia DR3 1111111111111111111"),
            [],
        )
    )
    res_conf = resolve_simbad([("2601.00004v1#/stars/0", star_conf)], {}, cache)
    assert res_conf.status == "conflict"

    # 5. Missing identifier cache MUST stay `not_queried` (never silently fall back to cached coordinates!)
    from hvs_catalog.catalog.identity import ParsedCoordinate

    pos_only = SkyPosition(ra_deg=150.0, dec_deg=20.0, frame="icrs")
    q_pos = SimbadQuery(method="coordinates", position=pos_only, radius_arcsec=5.0)
    cache.write(_resp(q_pos, [_cand("COORD-ONLY-OBJ", ra=150.0, dec=20.0)]))
    parsed = ParsedCoordinate(
        position=pos_only,
        frame_basis="coordinate_conditions",
        frame_assumed=False,
        evidence=[],
    )
    res_uncached_id = resolve_simbad(
        [("2601.00005v1#/stars/0", _star(["HD 777777"]))],
        {"2601.00005v1#/stars/0": parsed},
        cache,
    )
    assert res_uncached_id.status == "not_queried"

    # 6. Equidistant twin candidates in coordinate search -> `ambiguous`
    pos_twin = SkyPosition(ra_deg=160.0, dec_deg=0.0, frame="icrs")
    q_twin = SimbadQuery(method="coordinates", position=pos_twin, radius_arcsec=5.0)
    cache.write(
        _resp(
            q_twin,
            [
                _cand("TWIN-A", ra=160.0002, dec=0.0),
                _cand("TWIN-B", ra=159.9998, dec=0.0),
            ],
        )
    )
    parsed_twin = ParsedCoordinate(
        position=pos_twin,
        frame_basis="coordinate_conditions",
        frame_assumed=False,
        evidence=[],
    )
    res_twin = resolve_simbad(
        [("2601.00006v1#/stars/0", _star(["LocalTwin"]))],
        {"2601.00006v1#/stars/0": parsed_twin},
        cache,
    )
    assert res_twin.status == "ambiguous"


def test_simbad_science_projection_preserves_exact_numbers_and_drops_admin_cols() -> (
    None
):
    cand = _cand("[BGK2006] HV 1")
    sci = project_simbad_science(cand)
    assert sci.main_id == "[BGK2006] HV 1"
    assert sci.object_type == "HV*"
    assert sci.coordinates is not None and sci.coordinates.ra is not None
    assert sci.coordinates.ra.value == 150.0
    assert sci.proper_motion is not None and sci.proper_motion.ra_cosdec is not None
    assert sci.proper_motion.ra_cosdec.value == -1.25
    assert sci.parallax is not None and sci.parallax.value == 0.1907
    assert sci.velocity is not None and sci.velocity.radial_velocity is not None
    assert sci.velocity.radial_velocity.value == 831.2
    assert sci.photometry is not None and len(sci.photometry) == 1
    assert sci.photometry[0].value == 19.919971466064453
    # Administrative columns excluded (so empty additional_fields is omitted cleanly)
    assert sci.additional_fields is None
    assert sci.photometry[0].additional_fields is None

    # Non-administrative extra columns are retained verbatim
    extra_cand = _cand(
        "[BGK2006] HV 1",
        fields={
            "main_id": {"value": "[BGK2006] HV 1"},
            "otype": {"value": "HV*"},
            "ra": {"value": 150.0, "unit": "deg"},
            "dec": {"value": 20.0, "unit": "deg"},
            "morph_type": {"value": "S0"},
            "nbref": {"value": 10},
        },
    )
    extra_sci = project_simbad_science(extra_cand)
    assert extra_sci.additional_fields == {"morph_type": {"value": "S0"}}

    # Compact summary matches PublishedSimbad
    res = SimbadResolution(
        status="matched",
        method="identifier",
        selected=cand,
        queries=[
            {
                "query": {"method": "identifier", "identifier": "HD 1"},
                "queried_at": "2026-11-28T12:00:00+00:00",
            }
        ],
        matches=[
            {
                "main_id": "[BGK2006] HV 1",
                "method": "identifier",
                "identifier": "HD 1",
                "candidate": cand.model_dump(mode="json", exclude_none=True),
            }
        ],
    )
    pub = build_published_simbad(res)
    summary = compact_simbad_summary(pub)
    assert summary.status == "matched"
    assert summary.match is not None and summary.match.identifiers == ["HD 1"]
    assert summary.last_queried_at == "2026-11-28T12:00:00+00:00"


def test_astroquery_simbad_client_parses_tap_tables_and_captures_errors() -> None:
    from astropy import units as u
    from astropy.table import Table

    class _FakeTap:
        def __init__(self, mode: str = "ok") -> None:
            self.mode = mode
            self.sqls: list[tuple[str, int]] = []

        def query_tap(self, sql: str, *, maxrec: int = 10000) -> Table:
            self.sqls.append((sql, maxrec))
            if self.mode == "error":
                raise OSError("SIMBAD TAP unreachable")
            if self.mode == "overflow":
                return Table({"oid": list(range(10000))})
            if "FROM flux" in sql:
                return Table(
                    {
                        "filter": ["G"],
                        "flux": [19.92],
                        "flux_err": [0.005],
                        "oidref": [42],
                    }
                )
            t = Table(
                {
                    "oid": [42],
                    "main_id": ["[BGK2006] HV 1"],
                    "ids": ["Gaia DR3 577294697514301440|[BGK2006] HV 1"],
                    "ra": [136.9375] * u.deg,
                    "dec": [2.7519] * u.deg,
                    "otype": ["HV*"],
                }
            )
            return t

    tap = _FakeTap("ok")
    client = AstroquerySimbadClient(client=tap, server="simbad.harvard.edu")
    assert tap.server == "simbad.harvard.edu"
    resp = client.query(
        SimbadQuery(method="identifier", identifier="Gaia DR3 577294697514301440")
    )
    assert resp.error is None
    assert len(resp.candidates) == 1
    assert resp.candidates[0].main_id == "[BGK2006] HV 1"
    assert resp.candidates[0].aliases == [
        "Gaia DR3 577294697514301440",
        "[BGK2006] HV 1",
    ]
    assert resp.candidates[0].photometry[0]["band"] == "G"
    assert tap.sqls[0][1] == 10000

    # Coordinate query builds CONTAINS/CIRCLE query
    coord_resp = client.query(
        SimbadQuery(
            method="coordinates",
            position=SkyPosition(ra_deg=136.9375, dec_deg=2.7519, frame="icrs"),
            radius_arcsec=5.0,
        )
    )
    assert coord_resp.error is None and len(coord_resp.candidates) == 1
    assert "CONTAINS(POINT('ICRS'" in tap.sqls[2][0]

    # Network failure recorded explicitly in error (never silent empty not_found)
    err_resp = AstroquerySimbadClient(client=_FakeTap("error")).query(
        SimbadQuery(method="identifier", identifier="HD 1")
    )
    assert err_resp.candidates == []
    assert err_resp.error is not None and "OSError" in err_resp.error

    # Row-limit truncation recorded as error
    ovf_resp = AstroquerySimbadClient(client=_FakeTap("overflow")).query(
        SimbadQuery(method="identifier", identifier="HD 1")
    )
    assert ovf_resp.candidates == []
    assert ovf_resp.error is not None and "row limit" in ovf_resp.error
