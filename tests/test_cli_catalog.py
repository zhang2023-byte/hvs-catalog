"""Exercise catalog and site commands with synthetic literature results."""

import json

from test_catalog_inputs_units_identity import _star, _write_paper

from hvs_catalog import catalog
from hvs_catalog.cli import main


def test_catalog_to_site_offline(tmp_path, capsys):
    results = tmp_path / "results"
    _write_paper(results, "2401.00001", "v1", [_star(["HVS Example"])])
    selection = tmp_path / "selection.json"
    cache = tmp_path / "cache"
    review = tmp_path / "review"
    review.mkdir()
    built = tmp_path / "catalog"
    queue = tmp_path / "custom-queue.json"
    website = tmp_path / "website"

    def run(*arguments):
        assert main(list(map(str, arguments))) == 0
        out, err = capsys.readouterr()
        assert not err
        return json.loads(out)

    assert run("catalog", "check-inputs", "--results", results) == {
        "papers": 1,
        "empty_papers": 0,
        "stars": 1,
        "values": 0,
        "audit_observations": 0,
    }
    selected = run("catalog", "select", "--results", results, "--output", selection)
    assert selected["papers"][0]["arxiv_id"] == "2401.00001"
    assert selection.is_file()
    dry = run(
        "catalog",
        "fetch-simbad",
        "--selection",
        selection,
        "--cache",
        cache,
        "--review",
        review,
        "--dry-run",
        "--retry-failed",
    )
    assert dry["dry_run"] is True and dry["groups"] == 1
    assert not cache.exists()

    bindings = run(
        "catalog", "bind-review", review, "--selection", selection, "--simbad", cache
    )
    assert bindings["refreshed_papers"] == 0
    build = run(
        "catalog",
        "build",
        "--selection",
        selection,
        "--output",
        built,
        "--data-version",
        "test-release",
        "--simbad",
        cache,
        "--review",
        review,
        "--queue",
        queue,
    )
    assert build["manifest"]["data_version"] == "test-release" and queue.is_file()
    assert run("catalog", "verify", built)["counts"]["stars"] == 1
    assert run("catalog", "compare", built, built)["unchanged_groups"] == 1
    summary = run(
        "site",
        "build",
        "--catalog",
        built,
        "--output",
        website,
        "--repository",
        "https://github.com/example/catalog",
        "--simbad-date",
        "2024-01-02",
    )
    assert summary == {
        "output": str(website),
        "data_version": "test-release",
        "stars": 1,
        "papers": 1,
    }
    assert (website / "downloads" / "catalog.zip").is_file()

    (built / "manifest.json").write_text("{}")
    assert main(["catalog", "verify", str(built)]) == 1
    out, err = capsys.readouterr()
    assert not out and err.startswith("Error: ") and len(err.splitlines()) == 1


def test_simbad_service_failure_is_exit_one_with_json(tmp_path, monkeypatch, capsys):
    results = tmp_path / "results"
    _write_paper(results, "2401.00001", "v1", [_star(["HVS Example"])])
    selection = tmp_path / "selection.json"
    catalog.select_papers(results, selection)
    cache = tmp_path / "cache"
    review = tmp_path / "review"
    review.mkdir()

    def fetch(selected, cache_dir, *, review_dir, dry_run, retry_failed):
        assert selected.papers[0].arxiv_id == "2401.00001"
        assert (cache_dir, review_dir, dry_run, retry_failed) == (
            cache,
            review,
            False,
            True,
        )
        return {"dry_run": False, "failed": 1}

    monkeypatch.setattr(catalog, "fetch_simbad", fetch)
    assert (
        main(
            [
                "catalog",
                "fetch-simbad",
                "--selection",
                str(selection),
                "--cache",
                str(cache),
                "--review",
                str(review),
                "--retry-failed",
            ]
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out)["failed"] == 1
    assert err == "Error: Some SIMBAD queries failed.\n"
