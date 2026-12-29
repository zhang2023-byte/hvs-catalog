"""Offline and loopback HTTP tests for survey finding chart archiving and site integration."""

from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from _site_catalog import REPOSITORY, release
from test_catalog_inputs_units_identity import _qty, _star

from hvs_catalog.site import (
    DSS2_HIPS,
    PANSTARRS_HIPS,
    SKYMAPPER_HIPS,
    CutoutError,
    build_site,
    fetch_cutouts,
)

# Minimal valid 1x1 JPEG bytes for offline tests.
TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb004300030202020202030202020303030304"
    "060404040404080606050609080a0a090809090a0c0f0c0a0b0e0b09090d110d0e0f101011100a0c"
    "12131210130f101010ffc0000b080001000101011100ffc400140001000000000000000000000000"
    "00000009ffc40014100100000000000000000000000000000000ffda0008010100003f00d2cf20ff"
    "d9"
)


@contextmanager
def fake_hips_server(handler_fn):
    requests_log: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            requests_log.append(params)
            status, content_type, body = handler_fn(params)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/hips2fits", requests_log
        finally:
            server.shutdown()
            thread.join()


def _sample_coord_catalog(tmp_path):
    return release(
        tmp_path,
        [
            _star(
                ["NorthStar"],
                [
                    _qty("ra", value="136.9375", unit="deg", condition="ICRS"),
                    _qty("dec", value="2.7519", unit="deg", condition="ICRS"),
                ],
            ),
            _star(
                ["SouthStar"],
                [
                    _qty("ra", value="343.715", unit="deg", condition="ICRS"),
                    _qty("dec", value="-51.196", unit="deg", condition="ICRS"),
                ],
            ),
            _star(["NoCoordStar"]),
        ],
    )


def test_dry_run_plans_surveys_without_writing_or_network(tmp_path):
    catalog = _sample_coord_catalog(tmp_path)
    out = tmp_path / "cutouts"
    summary = fetch_cutouts(catalog, out, dry_run=True)
    assert not out.exists()
    assert summary["targets"] == 3
    assert summary["planned"] == 2
    assert summary["skipped_no_coordinates"] == 1
    by_slug = {item["slug"]: item for item in summary["planned_queries"]}
    assert by_slug["northstar"]["hips"] == PANSTARRS_HIPS
    assert by_slug["northstar"]["fallback_hips"] == DSS2_HIPS
    assert by_slug["southstar"]["hips"] == SKYMAPPER_HIPS
    assert by_slug["southstar"]["fallback_hips"] == DSS2_HIPS

    with pytest.raises(CutoutError, match="Unknown star slugs"):
        fetch_cutouts(catalog, out, slugs=["missing-star"], dry_run=True)
    with pytest.raises(CutoutError, match="separate from the catalog"):
        fetch_cutouts(catalog, catalog / "cutouts", dry_run=True)


@pytest.mark.integration
def test_fetch_cutouts_fallback_caching_retry_and_site_build(tmp_path):
    catalog = _sample_coord_catalog(tmp_path)
    out = tmp_path / "cutouts"
    fail_south = True

    def respond(params):
        hips = params["hips"]
        dec = float(params["dec"])
        if dec >= -30 and hips == PANSTARRS_HIPS:
            # Force fallback from Pan-STARRS to DSS2 for NorthStar.
            return 503, "text/plain", b"unavailable"
        if dec < -30 and fail_south:
            return 200, "text/html", b"<html>not a jpeg</html>"
        return 200, "image/jpeg", TINY_JPEG

    with fake_hips_server(respond) as (base_url, calls):
        first = fetch_cutouts(
            catalog, out, base_url=base_url, delay_seconds=0.0, min_primary_bytes=0
        )
        assert first["fetched"] == 1
        assert first["failed"] == 1
        assert first["skipped_no_coordinates"] == 1
        assert len(calls) == 4  # North PS1 + DSS2, South SkyMapper + DSS2

        index = json.loads((out / "index.json").read_bytes())
        assert index["stars"]["northstar"]["status"] == "ok"
        assert index["stars"]["northstar"]["hips"] == DSS2_HIPS
        assert (
            index["stars"]["northstar"]["sha256"]
            == hashlib.sha256(TINY_JPEG).hexdigest()
        )
        assert index["stars"]["southstar"]["status"] == "failed"

        # Second run without retry-failed makes zero HTTP calls.
        calls.clear()
        second = fetch_cutouts(
            catalog, out, base_url=base_url, delay_seconds=0.0, min_primary_bytes=0
        )
        assert second["cached"] == 1
        assert second["skipped_failed"] == 1
        assert second["fetched"] == 0
        assert calls == []

        # Retry failed succeeds once upstream recovers.
        fail_south = False
        third = fetch_cutouts(
            catalog,
            out,
            base_url=base_url,
            delay_seconds=0.0,
            retry_failed=True,
            min_primary_bytes=0,
        )
        assert third["cached"] == 1
        assert third["fetched"] == 1
        assert third["failed"] == 0
        assert len(calls) == 1
        updated_index = json.loads((out / "index.json").read_bytes())
        assert updated_index["stars"]["southstar"]["hips"] == SKYMAPPER_HIPS

    # Reproducible byte-identical site builds with --cutouts.
    site1, site2 = tmp_path / "site1", tmp_path / "site2"
    build_site(catalog, site1, REPOSITORY, cutouts=out)
    build_site(catalog, site2, REPOSITORY, cutouts=out)
    snap = lambda root: {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }
    files = snap(site1)
    assert files == snap(site2)
    assert files["cutouts/northstar.jpg"] == TINY_JPEG
    assert files["cutouts/southstar.jpg"] == TINY_JPEG
    assert "cutouts/nocoordstar.jpg" not in files
    north_view = json.loads((site1 / "views/northstar.json").read_bytes())
    assert north_view["cutout"]["src"] == "cutouts/northstar.jpg"
    assert north_view["cutout"]["caption"] == "DSS2 color · 2′ × 2′"
    assert north_view["cutout"]["scale_label"] == "30″"
    assert json.loads((site1 / "views/nocoordstar.json").read_bytes())["cutout"] is None

    # Checksum tamper is rejected before creating site output.
    (out / "images/northstar.jpg").write_bytes(b"\xff\xd8\xffcorrupt")
    with pytest.raises(ValueError, match="checksum mismatch"):
        build_site(catalog, tmp_path / "site3", REPOSITORY, cutouts=out)
    assert not (tmp_path / "site3").exists()


@pytest.mark.integration
def test_blank_primary_tile_falls_back_to_dss2(tmp_path):
    catalog = _sample_coord_catalog(tmp_path)
    out = tmp_path / "cutouts"

    def respond(params):
        if params["hips"] == PANSTARRS_HIPS:
            # Tiny blank white JPEG below the primary-tile threshold.
            return 200, "image/jpeg", TINY_JPEG
        return 200, "image/jpeg", TINY_JPEG

    with fake_hips_server(respond) as (base_url, calls):
        result = fetch_cutouts(
            catalog,
            out,
            slugs=["northstar"],
            base_url=base_url,
            delay_seconds=0.0,
            min_primary_bytes=6000,
        )
    assert result["fetched"] == 1
    assert [c["hips"] for c in calls] == [PANSTARRS_HIPS, DSS2_HIPS]
    index = json.loads((out / "index.json").read_bytes())
    assert index["stars"]["northstar"]["hips"] == DSS2_HIPS
