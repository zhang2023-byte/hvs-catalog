"""Offline, reviewed Module 4 input shared by site and differential tests."""

import json
from hashlib import sha256

from test_catalog_build_verify_compare import _FakeSimbadClient, _write_json
from test_catalog_inputs_units_identity import _qty, _star, _write_paper

from hvs_catalog.catalog import bind_review, build_catalog, fetch_simbad, select_papers
from hvs_catalog.science import ImageEvidence

REPOSITORY = "https://github.com/a/b"
FAST = "Fast <img src=x onerror=alert(1)>"
GAIA = "Gaia EDR3 1234567890123456789"


def sample_release(root):
    results = root / "results"
    speed = _qty(
        "galactic_rest_frame_velocity",
        value="30",
        error="2",
        unit="km/s",
        loc="T:p12-b1",
        quote="<table><tr><td>star</td><td>10</td></tr></table>",
    )
    speed.values[0].evidence.append(ImageEvidence(location="I:p12-b2"))
    speed.values.extend(
        _qty(
            speed.quantity, value="20", unit="km/s", condition="Synthetic model A"
        ).values
    )
    names = [
        GAIA,
        "SDSS J1234+1234",
        "SDSS J4321+4321",
        "Alias-A",
        "Alias–A",
        "HVS",
        "ID 1",
        "Alias C",
    ]
    quantities = [
        speed,
        _qty(
            "radial_velocity",
            value="-20",
            lower_error="2",
            upper_error="1",
            unit="km/s",
        ),
        _qty(
            "distance",
            lower_bound="2",
            upper_bound="5",
            lower_inclusive=True,
            unit="kpc",
        ),
        _qty("galactocentric_radius", upper_bound="6", unit="kpc"),
        _qty("bound_probability", value="50", unit="%"),
        _qty("unbound_probability", value="30", unit="%"),
        _qty("parallax", value="2", unit="mas"),
        _qty("proper_motion_ra", value="3", unit="mas/yr"),
        _qty("proper_motion_dec", value="-1", unit="mas/yr"),
        _qty("ra", value="359.9999999", unit="deg", condition="ICRS"),
        _qty("dec", value="-10", unit="deg", condition="ICRS"),
    ]
    _write_paper(
        results,
        "2001.00001",
        "v1",
        [
            _star(names, quantities),
            _star(
                ["Only bound"], [_qty(speed.quantity, lower_bound="100", unit="km/s")]
            ),
            _star(["Missing"], [_qty(speed.quantity, value="9", unit="km/s")]),
            _star([FAST], [_qty(speed.quantity, value="50", unit="km/s")]),
            _star(["Empty"]),
        ],
        authors=["A. de Vries", "Example, Ann"],
    )
    _write_paper(
        results,
        "2101.00001",
        "v1",
        [_star([GAIA, "Alias–A"], [_qty(speed.quantity, value="100", unit="km/s")])],
    )
    _write_paper(
        results,
        "2201.00001",
        "v1",
        [_star([GAIA], [_qty("radial_velocity", value="300", unit="km/s")])],
    )
    sel = select_papers(results, root / "selection.json")
    cache = root / "cache"
    fetch_simbad(sel, cache, client=_FakeSimbadClient({}))
    review = root / "review"
    approved = "2026-11-28 Reviewer"
    keys = ["2001.00001v1", "2101.00001v1", "2201.00001v1"]

    def exception(path, attribution):
        return {
            "path": path,
            "attribution": attribution,
            "reason": "Reviewed against fixed PDF.",
        }

    _write_json(
        review / "attributions.json",
        {
            "format_version": 1,
            "approved": approved,
            "method": "Unlisted values are own.",
            "papers": [
                {
                    "paper": keys[0],
                    "exceptions": [
                        exception("/stars/2/quantities/0/values/0", "cited")
                    ],
                },
                {"paper": keys[1]},
                {
                    "paper": keys[2],
                    "exceptions": [
                        exception("/stars/0/quantities/0/values/0", "mismatch")
                    ],
                },
            ],
        },
    )
    _write_json(
        review / "identity.json",
        {
            "format_version": 1,
            "decisions": [
                {
                    "id": "private-name",
                    "type": "name",
                    "groups": [[p + "#/stars/0" for p in keys]],
                    "display_name": "Example",
                    "aliases": ["Reviewed Alias"],
                    "reason": "Approved display name.",
                    "evidence": [
                        {"paper": keys[0], "location": "T:p1-b0", "quote": GAIA}
                    ],
                    "approved": approved,
                }
            ],
        },
    )
    _write_json(
        review / "corrections.json",
        {
            "format_version": 1,
            "corrections": [
                {
                    "id": "private-correction",
                    "path": keys[0] + "#/stars/0/quantities/4/values/0",
                    "action": "edit",
                    "change": {"value": ["50", "40"]},
                    "evidence": [
                        {"page": 8, "location": "table", "quote": "<b>40%</b>"}
                    ],
                    "reason": "PDF transcription.",
                    "approved": approved,
                }
            ],
        },
    )
    bind_review(review, sel, simbad_cache=cache)
    catalog = root / "catalog"
    build_catalog(
        sel,
        catalog,
        data_version="synthetic",
        simbad_cache=cache,
        review_dir=review,
        release=True,
    )
    return catalog


def write_ref(path, data):
    """Replace a synthetic artifact and return its new file digest."""

    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def coordinate_edge(catalog, *, accepted):
    """Represent a reviewed cross-paper coordinate edge with valid release digests."""

    manifest_path = catalog / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    idx_path = catalog / manifest["stars"]["path"]
    index = json.loads(idx_path.read_bytes())
    entry = next(e for e in index["stars"] if e["slug"] == "example")
    star_path = catalog / entry["file"]["path"]
    star = json.loads(star_path.read_bytes())
    prov_path = catalog / star["provenance"]["path"]
    provenance = json.loads(prov_path.read_bytes())
    provenance["associations"].append(
        {
            "method": "coordinates",
            "left": "2001.00001v1#/stars/0",
            "right": "2101.00001v1#/stars/0",
            "accepted": accepted,
        }
    )
    star["provenance"]["sha256"] = write_ref(prov_path, provenance)
    entry["file"]["sha256"] = write_ref(star_path, star)
    manifest["stars"]["sha256"] = write_ref(idx_path, index)
    write_ref(manifest_path, manifest)


def release(tmp_path, stars=()):
    results = tmp_path / "results"
    _write_paper(results, "2001.00001", "v1", list(stars))
    catalog = tmp_path / "catalog"
    build_catalog(
        select_papers(results, tmp_path / "selection.json"),
        catalog,
        data_version="synthetic",
    )
    return catalog
