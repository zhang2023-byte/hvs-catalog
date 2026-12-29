"""Offline browser contract on both supported viewport sizes."""

import functools
import json
import threading
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _site_catalog import FAST, REPOSITORY, sample_release
from playwright.sync_api import expect, sync_playwright

from hvs_catalog.site import build_site


@contextmanager
def serve(directory):
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(directory))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.integration
@pytest.mark.parametrize(
    "viewport", [{"width": 1440, "height": 900}, {"width": 390, "height": 844}]
)
def test_browser(tmp_path, viewport):
    catalog = sample_release(tmp_path)
    site = tmp_path / "subpath"
    build_site(catalog, site, REPOSITORY)
    with serve(tmp_path) as base, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page(viewport=viewport)
        errors, external = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def offline(route):
            if route.request.url.startswith(base + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        page.context.route("**/*", offline)
        url = base + "/subpath/"
        pending_index = []
        page.route(
            url + "index.json", lambda route: pending_index.append(route), times=1
        )
        with page.expect_request(url + "index.json"):
            page.goto(url)
        expect(page.get_by_role("button", name="Download", exact=True)).to_be_disabled()
        pending_index.pop().continue_()
        rows = page.locator(".catalog tbody tr")
        expect(rows).to_have_count(5, timeout=2000)
        expect(rows.first).to_contain_text(FAST)
        assert not page.locator("img, .preview, .catalog-number").count()
        assert page.get_by_role("button", name="ID", exact=True).count() == 0
        names = rows.locator(".catalog-name")
        expect(names).to_have_text([FAST, "Example", "Only bound", "Empty", "Missing"])
        pending_star = []
        page.route(
            url + "views/example.json",
            lambda route: pending_star.append(route),
            times=1,
        )
        with page.expect_request(url + "views/example.json"):
            names.get_by_role("link", name="Example", exact=True).click()
        page.get_by_role("link", name="HVS Catalog", exact=True).click()
        expect(rows).to_have_count(5)
        pending_star.pop().fulfill(status=503, body="")
        page.wait_for_load_state("networkidle")
        expect(rows).to_have_count(5)
        for column in [
            "Name",
            "d",
            "RV",
            "P_unbound",
            "P_bound",
            "Papers",
            "First",
            "v_GRF",
        ]:
            header = page.get_by_role("columnheader").filter(
                has=page.get_by_role("button", name=column, exact=True)
            )
            button = header.get_by_role("button")
            button.click()
            sorted_header = page.locator('th[aria-sort]:not([aria-sort="none"])')
            expected = "ascending" if column == "Name" else "descending"
            expect(sorted_header).to_have_attribute("aria-sort", expected)
            if column in {"d", "RV", "P_unbound", "P_bound", "Papers"}:
                expect(names.first).to_have_text("Example")
            sorted_header.get_by_role("button").click()
            expect(sorted_header).to_have_attribute(
                "aria-sort", "descending" if expected == "ascending" else "ascending"
            )
        search = page.get_by_role("searchbox")
        for term in ("a L i A s − a", "1234567890123456789", "ID1"):
            search.fill(term)
            expect(names).to_have_text(["Example"])
        search.fill("")
        page.get_by_label("Has v_GRF", exact=True).check()
        expect(page.locator("#count")).to_have_text("3 stars")
        page.get_by_label("Studied in ≥2 papers").check()
        expect(names).to_have_text(["Example"])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        def sticky(table, selectors):
            wrapper = table.locator("..")
            cells = [table.locator(selector).first for selector in selectors]
            before = [cell.bounding_box()["x"] for cell in cells]
            wrapper.evaluate("e => e.scrollLeft = 200")
            assert wrapper.evaluate("e => e.scrollLeft > 0")
            for cell, x in zip(cells, before, strict=True):
                assert abs(cell.bounding_box()["x"] - x) < 1

        if viewport["width"] == 390:
            sticky(page.locator(".catalog"), ["th.catalog-name", "td.catalog-name"])
        names.get_by_role("link").click()
        heading = page.get_by_role("heading", name="Example", exact=True)
        expect(heading).to_be_visible()
        assert not page.locator(".catalog-label").count()
        assert page.locator('a[href*="simbad.cds.unistra.fr"]').count() == 0
        assert page.locator('a[href*="vizier.cds.unistra.fr"]').count() == 0
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        copy_gaia = page.get_by_role("button", name="Copy Gaia DR3 ID", exact=True)
        copy_gaia.click()
        expect(copy_gaia).to_have_text("Copied")
        assert page.evaluate("navigator.clipboard.readText()") == "1234567890123456789"
        copy_coords = page.get_by_role("button", name="Copy coordinates", exact=True)
        copy_coords.click()
        expect(copy_coords).to_have_text("Copied")
        assert (
            page.evaluate("navigator.clipboard.readText()") == "00:00:00.00 -10:00:00.0"
        )
        more = page.locator(".aliases button")
        more.press("Enter")
        expect(more).to_have_attribute("aria-expanded", "true")
        expect(page.locator("#additional-aliases")).to_contain_text("Reviewed Alias")
        more.press("Enter")
        expect(page.locator("#additional-aliases")).to_be_hidden()
        measurement = page.locator(".latest").get_by_role(
            "button", name="30 ± 2 km/s", exact=False
        )
        measurement.press("Enter")
        modal = page.get_by_role("dialog")
        expect(modal).to_contain_text("Measurement evidence")
        expect(modal.get_by_role("link", name="Fixed PDF · page 12")).to_have_attribute(
            "href", "https://arxiv.org/pdf/2001.00001v1#page=12"
        )
        expect(modal.locator("blockquote")).to_have_text(["star | 10"])
        page.keyboard.press("Escape")
        expect(measurement).to_be_focused()
        papers = page.locator(".literature tbody tr")
        expect(papers).to_have_count(2)
        page.get_by_label("Show papers without visible values").check()
        expect(papers).to_have_count(3)
        page.get_by_label("Show quoted and non-comparable values").check()
        expect(papers).to_contain_text(["not comparable", "", ""])
        if viewport["width"] == 390:
            sticky(
                page.locator(".literature"),
                [
                    "th.literature-year",
                    "td.literature-year",
                    "th.literature-paper",
                    "td.literature-paper",
                ],
            )
        page.get_by_role("button", name="+1", exact=True).click()
        expect(modal).to_contain_text("Synthetic model A")
        page.keyboard.press("Escape")
        page.reload()
        expect(heading).to_be_visible()

        def download(label, expected):
            with page.expect_download() as item:
                page.get_by_role("link", name=label, exact=True).click()
            assert item.value.path().read_bytes() == expected.read_bytes()

        download("Download JSON", catalog / "stars/example.json")
        page.get_by_role("button", name="Download", exact=True).click()
        download("stars.csv", site / "downloads/stars.csv")
        download("Complete catalog ZIP", site / "downloads/catalog.zip")
        page.keyboard.press("Escape")
        page.get_by_role("link", name="About", exact=True).click()
        expect(page.locator(".about")).to_contain_text("3 papers read")
        expect(page.locator(".about pre")).to_contain_text("pd.read_csv")
        expect(page.get_by_role("link", name="Known issues")).to_have_attribute(
            "href", REPOSITORY + "/issues?q=is%3Aissue+label%3Adata-defect"
        )
        page.reload()
        expect(page.locator(".about")).to_be_visible()
        page.go_back()
        expect(heading).to_be_visible()
        page.go_forward()
        expect(page.locator(".about")).to_be_visible()
        page.get_by_role("link", name="Papers", exact=True).click()
        expect(page.get_by_role("heading", name="Papers", exact=True)).to_be_visible()
        paper_rows = page.locator(".papers tbody tr")
        expect(paper_rows).to_have_count(3)
        expect(page.locator("#papers-count")).to_have_text("3 papers")
        page.get_by_role("button", name="Stars", exact=True).click()
        expect(paper_rows.first).to_contain_text("2001.00001v1")
        paper_search = page.get_by_role("searchbox")
        paper_search.fill("2001.00001")
        expect(paper_rows).to_have_count(1)
        copy_bib = page.get_by_role(
            "button", name="Copy BibTeX for de Vries et al. 2020", exact=True
        )
        copy_bib.click()
        expect(copy_bib).to_have_text("Copied")
        assert "@article{" in page.evaluate("navigator.clipboard.readText()")
        assert "eprint = {2001.00001}" in page.evaluate(
            "navigator.clipboard.readText()"
        )
        paper_rows.first.locator(".papers-stars button").click()
        expect(modal).to_contain_text("Example")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        modal.get_by_role("link", name="Example", exact=True).click()
        expect(heading).to_be_visible()
        for entry in json.loads((catalog / "stars/index.json").read_text())["stars"]:
            page.goto(url + "#/star/" + entry["slug"])
            expect(
                page.get_by_role("heading", name=entry["display_name"], exact=True)
            ).to_be_visible()
            if entry["slug"] in {"empty", "missing"}:
                expect(
                    page.get_by_label("Show quoted and non-comparable values")
                ).to_be_checked()
                expect(
                    page.get_by_label("Show papers without visible values")
                ).to_be_checked(checked=entry["slug"] == "empty")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors and not external
        browser.close()


@pytest.mark.integration
@pytest.mark.parametrize(
    "viewport", [{"width": 1440, "height": 900}, {"width": 390, "height": 844}]
)
def test_browser_archived_simbad_and_gaia_named_copy(tmp_path, viewport):
    from test_catalog_build_verify_compare import _FakeSimbadClient
    from test_catalog_inputs_units_identity import _star, _write_paper

    from hvs_catalog.catalog import (
        SimbadCandidate,
        SkyPosition,
        build_catalog,
        fetch_simbad,
        select_papers,
    )

    results = tmp_path / "results"
    _write_paper(
        results,
        "2001.00001",
        "v1",
        [
            _star(["HD 10"]),
            _star(["Gaia DR3 999888777666555444"]),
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
                            main_id="[BGK2006] HV 1",
                            aliases=["HD 10", "Gaia DR3 577294697514301440"],
                            position=SkyPosition(
                                ra_deg=136.9375, dec_deg=2.7519, frame="icrs"
                            ),
                            fields={
                                "main_id": {"value": "[BGK2006] HV 1"},
                                "otype": {"value": "HV*"},
                                "sp_type": {"value": "B9V"},
                                "ra": {"value": 136.9375, "unit": "deg"},
                                "dec": {"value": 2.7519, "unit": "deg"},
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
                                {
                                    "band": "V",
                                    "fields": {"flux": {"value": 16.4099998}},
                                },
                            ],
                        )
                    ],
                    None,
                ),
            }
        ),
    )
    catalog = tmp_path / "catalog"
    build_catalog(sel, catalog, data_version="synthetic", simbad_cache=cache)
    site = tmp_path / "site"
    build_site(catalog, site, REPOSITORY)
    with serve(tmp_path) as base, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page(viewport=viewport)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        errors, external = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.context.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(base + "/")
                else (external.append(route.request.url), route.abort())
            ),
        )
        page.goto(base + "/site/")
        rows = page.locator(".catalog tbody tr")
        expect(rows).to_have_count(2)
        expect(page.locator(".catalog thead th button")).to_have_text(
            [
                "Name",
                "v_GRF ↓",
                "d",
                "RV",
                "P_unbound",
                "P_bound",
                "SpT",
                "Papers",
                "First",
            ]
        )
        names = rows.locator(".catalog-name")
        assert page.get_by_label("Object type", exact=True).count() == 0
        spt_select = page.get_by_label("Spectral class", exact=True)
        expect(spt_select).to_be_visible()
        hd10_row = rows.filter(has_text="HD 10")
        expect(hd10_row).to_contain_text("B9V")
        spt_select.select_option("B")
        expect(names).to_have_text(["HD 10"])
        spt_select.select_option("Unclassified")
        expect(names).to_have_text(["Gaia DR3 999888777666555444"])
        spt_select.select_option("")
        expect(rows).to_have_count(2)
        page.get_by_role("button", name="SpT", exact=True).click()
        expect(names).to_have_text(["HD 10", "Gaia DR3 999888777666555444"])
        page.get_by_role("button", name="SpT ↑", exact=True).click()
        expect(names).to_have_text(["HD 10", "Gaia DR3 999888777666555444"])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.goto(base + "/site/#/star/hd-10")
        expect(page.get_by_role("heading", name="HD 10", exact=True)).to_be_visible()
        summary = page.locator(".simbad-summary")
        expect(summary).to_contain_text(
            "SIMBAD (2026-11-28): [BGK2006] HV 1 · Type HV* · SpT B9V"
        )
        expect(summary).to_contain_text("Photometry (mag): V 16.41 · G 15.31 · K 10.88")
        assert page.locator('a[href*="simbad.cds.unistra.fr"]').count() == 0
        assert page.locator('a[href*="vizier.cds.unistra.fr"]').count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.goto(base + "/site/#/star/gaia-dr3-999888777666555444")
        expect(
            page.get_by_role("heading", name="Gaia DR3 999888777666555444", exact=True)
        ).to_be_visible()
        copy_id = page.get_by_role("button", name="Copy Gaia DR3 ID", exact=True)
        expect(copy_id).to_have_text("Copy ID")
        copy_id.click()
        expect(copy_id).to_have_text("Copied")
        assert page.evaluate("navigator.clipboard.readText()") == "999888777666555444"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors and not external
        browser.close()


@pytest.mark.integration
@pytest.mark.parametrize(
    "viewport", [{"width": 1440, "height": 900}, {"width": 390, "height": 844}]
)
def test_browser_finding_chart_cutout(tmp_path, viewport):
    import hashlib

    from _site_catalog import release
    from test_catalog_inputs_units_identity import _qty, _star
    from test_site_cutouts import TINY_JPEG

    catalog = release(
        tmp_path,
        [
            _star(
                ["ChartStar"],
                [
                    _qty("ra", value="136.9375", unit="deg", condition="ICRS"),
                    _qty("dec", value="2.7519", unit="deg", condition="ICRS"),
                    _qty(
                        "galactic_rest_frame_velocity",
                        value="730",
                        error="50",
                        unit="km/s",
                    ),
                ],
            )
        ],
    )
    cutouts = tmp_path / "cutouts"
    (cutouts / "images").mkdir(parents=True)
    (cutouts / "images/chartstar.jpg").write_bytes(TINY_JPEG)
    (cutouts / "index.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "catalog_data_version": "synthetic",
                "fov_arcmin": 2.0,
                "size_px": 300,
                "stars": {
                    "chartstar": {
                        "status": "ok",
                        "ra_deg": "136.9375",
                        "dec_deg": "2.7519",
                        "coord_source": "paper",
                        "hips": "CDS/P/PanSTARRS/DR1/color-i-r-g",
                        "survey_label": "Pan-STARRS DR1 (i/r/g)",
                        "fov_arcmin": 2.0,
                        "size_px": 300,
                        "file": "images/chartstar.jpg",
                        "sha256": hashlib.sha256(TINY_JPEG).hexdigest(),
                        "bytes": len(TINY_JPEG),
                        "fetched_at": "2026-12-29T03:30:00+00:00",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    site = tmp_path / "site"
    build_site(catalog, site, REPOSITORY, cutouts=cutouts)
    with serve(tmp_path) as base, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page(viewport=viewport)
        errors, external = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.context.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(base + "/")
                else (external.append(route.request.url), route.abort())
            ),
        )
        page.goto(base + "/site/#/star/chartstar")
        expect(
            page.get_by_role("heading", name="Finding chart", exact=True)
        ).to_be_visible()
        img = page.locator(".finding-chart img")
        expect(img).to_be_visible()
        assert img.evaluate("el => el.complete && el.naturalWidth > 0")
        expect(page.locator(".finding-chart figcaption")).to_contain_text(
            "Pan-STARRS DR1 (i/r/g) · 2′ × 2′"
        )
        expect(page.locator(".finding-chart svg")).to_contain_text("30″")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors and not external
        browser.close()
