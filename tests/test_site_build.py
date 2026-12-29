import csv
import hashlib
import json
import zipfile

import pytest
from _site_catalog import REPOSITORY, release, write_ref
from test_catalog_inputs_units_identity import _star, _write_paper

from hvs_catalog.catalog import build_catalog, select_papers
from hvs_catalog.site import build_site


def test_empty_release(tmp_path):
    catalog = release(tmp_path)
    output = tmp_path / "site"
    build_site(catalog, output, "https://github.com/a/b")
    index = json.loads((output / "index.json").read_text())
    assert index["rows"] == []
    assert "No SIMBAD queries were recorded." in (output / "about.json").read_text()
    with (output / "downloads/stars.csv").open() as stream:
        (header,) = csv.reader(stream)
    assert len(header) == 107
    assert header[:8] == [
        "slug",
        "name",
        "aliases",
        "gaia_dr3_id",
        "ra_deg",
        "dec_deg",
        "papers",
        "first",
    ]


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_portable_reproducible_downloads_and_about(tmp_path):
    catalog = release(tmp_path, [_star(["HD 7"])])
    original = snapshot(catalog)
    for name in ("one", "two"):
        build_site(
            catalog,
            tmp_path / name,
            "https://github.com/a/b",
            search_terms=("fast star",),
            search_period=("2010", "2020"),
            simbad_date="2026-04-01",
        )
    site = tmp_path / "one"
    files = snapshot(site)
    script_version = hashlib.sha256(files["app.js"]).hexdigest()
    assert f'src="app.js?v={script_version}"'.encode() in files["index.html"]
    assert files == snapshot(tmp_path / "two")
    assert snapshot(catalog) == original
    assert set(files) == {
        "index.json",
        "papers.json",
        "index.html",
        "style.css",
        "app.js",
        "about.json",
        "views/hd-7.json",
        "downloads/hd-7.json",
        "downloads/stars.csv",
        "downloads/catalog.zip",
    }
    assert files["downloads/hd-7.json"] == original["stars/hd-7.json"]
    with zipfile.ZipFile(site / "downloads/catalog.zip") as archive:
        assert archive.namelist() == ["catalog/" + p for p in sorted(original)]
        for item in archive.infolist():
            assert archive.read(item) == original[item.filename[8:]]
            assert (item.compress_type, item.external_attr >> 16, item.date_time) == (
                zipfile.ZIP_DEFLATED,
                0o100644,
                (1980, 1, 1, 0, 0, 0),
            )
    about = files["about.json"].decode()
    for term in [
        "2026-04-01",
        "fast star",
        "2010",
        "2020",
        "≤ 1″",
        "1″–5″",
        "slug",
        "data_version",
    ]:
        assert term in about


@pytest.mark.parametrize(
    "damage", ["missing-version", "wrong-version", "missing", "extra", "modified"]
)
def test_rejects_damaged_catalog_before_writing(tmp_path, damage):
    catalog = release(tmp_path)
    if damage.endswith("version"):
        path = catalog / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest.pop("format_version")
        if damage == "wrong-version":
            manifest["format_version"] = 2
        path.write_text(json.dumps(manifest))
    elif damage == "missing":
        (catalog / "papers/index.json").unlink()
    elif damage == "extra":
        (catalog / "extra").touch()
    else:
        with (catalog / "stars/index.json").open("a") as stream:
            stream.write(" ")
    before = snapshot(catalog)
    with pytest.raises(ValueError):
        build_site(catalog, tmp_path / "site", REPOSITORY)
    assert not (tmp_path / "site").exists()
    assert before == snapshot(catalog)


def test_rejects_occupied_and_overlapping_outputs(tmp_path):
    catalog = release(tmp_path)
    existing = tmp_path / "existing"
    existing.mkdir()
    for path in [catalog, catalog.parent, catalog / "nested", existing]:
        with pytest.raises(ValueError):
            build_site(catalog, path, REPOSITORY)
    assert not (catalog / "nested").exists()
    assert not list(existing.iterdir())


@pytest.mark.parametrize(
    "repository",
    [
        "http://example.org/a",
        "https://example.org/",
        "https:///a",
        "https://bad host/path",
        "https://example.org:invalid/a",
    ],
)
def test_repository_requires_valid_https_url(tmp_path, repository):
    catalog = release(tmp_path)
    with pytest.raises(ValueError):
        build_site(catalog, tmp_path / "site", repository)
    assert not (tmp_path / "site").exists()


def test_slug_collisions_use_release_addresses(tmp_path):
    results = tmp_path / "results"
    for paper, name in [("2101.00001", "HiVel14"), ("2101.00002", "Hivel14")]:
        _write_paper(results, paper, "v1", [_star([name])])
    catalog = tmp_path / "catalog"
    build_catalog(
        select_papers(results, tmp_path / "selection.json"),
        catalog,
        data_version="synthetic",
    )
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    rows = json.loads((output / "index.json").read_bytes())["rows"]
    assert [r["slug"] for r in rows] == ["hivel14-2101-00001", "hivel14-2101-00002"]
    for row in rows:
        slug = row["slug"]
        assert (
            json.loads((output / "views" / f"{slug}.json").read_bytes())["download"]
            == f"downloads/{slug}.json"
        )
        assert (output / "downloads" / f"{slug}.json").read_bytes() == (
            catalog / "stars" / f"{slug}.json"
        ).read_bytes()


def test_rejects_non_https_fixed_pdf_even_for_paper_without_stars(tmp_path):
    catalog = release(tmp_path)
    path = catalog / "papers/index.json"
    index = json.loads(path.read_bytes())
    index["papers"]["2001.00001v1"]["pdf_url"] = "http://example.org/paper.pdf"
    manifest = json.loads((catalog / "manifest.json").read_bytes())
    manifest["papers"]["sha256"] = write_ref(path, index)
    write_ref(catalog / "manifest.json", manifest)
    with pytest.raises(ValueError, match="HTTPS"):
        build_site(catalog, tmp_path / "site", REPOSITORY)
    assert not (tmp_path / "site").exists()


def test_output_parent_traversal_preserves_catalog_tree(tmp_path):
    catalog = release(tmp_path)
    output = catalog / "new" / ".." / ".." / "site"
    build_site(catalog, output, REPOSITORY)
    assert not (catalog / "new").exists()
    assert (tmp_path / "site/index.json").is_file()


def test_about_uses_latest_utc_query_date_across_stars(tmp_path):
    from test_catalog_build_verify_compare import _FakeSimbadClient
    from test_catalog_inputs_units_identity import _write_paper

    from hvs_catalog.catalog import build_catalog, fetch_simbad, select_papers

    dates = {"HD 71": "2026-04-01T01:00:00+08:00", "HD 72": "2026-04-01T23:00:00-08:00"}

    class DatedSimbad(_FakeSimbadClient):
        def query(self, query):
            return (
                super()
                .query(query)
                .model_copy(update={"queried_at": dates[query.identifier]})
            )

    results = tmp_path / "results"
    _write_paper(results, "2001.00001", "v1", [_star([name]) for name in dates])
    selection = select_papers(results, tmp_path / "selection.json")
    cache = tmp_path / "cache"
    fetch_simbad(selection, cache, client=DatedSimbad({}))
    catalog = tmp_path / "catalog"
    build_catalog(selection, catalog, data_version="synthetic", simbad_cache=cache)
    output = tmp_path / "site"
    build_site(catalog, output, REPOSITORY)
    assert "Latest SIMBAD query: 2026-04-02." in (output / "about.json").read_text()
