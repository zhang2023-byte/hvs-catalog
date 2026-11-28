"""Compare complete outputs from the two independent builders on identical science."""

import csv
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from _site_catalog import REPOSITORY, coordinate_edge, sample_release
from test_catalog_inputs_units_identity import _star, _write_paper

from hvs_v2.catalog import build_catalog, select_papers
from hvs_v2.site import build_site


def read(path):
    return json.loads(path.read_bytes())


def legacy_release(root, catalog, monkeypatch):
    """Publish and verify a schema-5 snapshot from the same papers and review decisions."""
    from hvs_catalog.catalogue.build import build_catalog as publish
    from hvs_catalog.catalogue.inputs import LoadedPaper, digest
    from hvs_catalog.catalogue.publication import verify_catalog
    from hvs_catalog.records.catalog import CatalogSelection, CatalogSource
    from hvs_catalog.records.catalog_review import CatalogReview
    from hvs_catalog.records.evidence_audit import EvidenceAudit
    from hvs_catalog.records.literature_contribution import LiteratureContribution

    papers = {}
    for key, entry in read(catalog / "papers/index.json")["papers"].items():
        raw = (catalog / entry["science"]["path"]).read_bytes()
        science = LiteratureContribution.model_validate_json(raw)
        audit_raw = (catalog / entry["audit"]["path"]).read_bytes()
        audit = EvidenceAudit.model_validate_json(audit_raw)
        source = CatalogSource(
            **science.metadata.model_dump(),
            paper_notes=[],
            result_status="complete",
            roster_status="complete",
            roster_issues=[],
            roster_rejected={},
            errors=[],
            result_sha256=digest(raw),
            run_sha256="a" * 64,
            input_sha256="b" * 64,
            pdf_sha256=entry["pdf_sha256"],
            pdf_url=entry["pdf_url"],
            pdf_origin={"kind": "synthetic"},
            objects=[
                {
                    "result_index": i,
                    "source_index": i,
                    "status": "complete",
                    "snapshot_ref": {"record_id": f"synthetic-{i}", "revision": 1},
                    "issues": [],
                    "rejected": {},
                    "source_paths": [],
                    "evidence_audit": [],
                }
                for i in range(len(science.stars))
            ],
        )
        papers[key] = LoadedPaper(science, raw, audit, audit_raw, source)
    review = root / "review"
    approval = {"approved_by": "Reviewer", "approved_on": "2026-11-28"}
    (name,) = read(review / "identity.json")["decisions"]
    name.pop("approved")
    name.update(approval, papers={k: p.source.result_sha256 for k, p in papers.items()})
    (edit,) = read(review / "corrections.json")["corrections"]
    key, path = edit["path"].split("#")
    paper = papers[key]
    original = paper.science.stars[0].quantities[4].values[0].model_dump(mode="json")
    correction = {
        **approval,
        "id": edit["id"],
        "type": "correct",
        "paper": key,
        "path": path,
        "science_sha256": paper.source.result_sha256,
        "pdf_sha256": paper.source.pdf_sha256,
        "original": original,
        "replacement": {**original, "value": edit["change"]["value"][1]},
        "evidence": edit["evidence"],
        "reason": edit["reason"],
    }
    reviewed = CatalogReview.model_validate(
        {
            "decisions": [name, correction],
            "papers": [
                {
                    **r,
                    **approval,
                    "reviewed": True,
                    "reason": "Reviewed against fixed PDF.",
                    "science_sha256": papers[r["paper"]].source.result_sha256,
                }
                for r in read(review / "attributions.json")["papers"]
            ],
        }
    )
    old = root / "old"
    monkeypatch.setattr(
        "hvs_catalog.catalogue.build.load_papers", lambda _: list(papers.values())
    )
    publish(CatalogSelection(data_version="synthetic", papers=[]), old, review=reviewed)
    verify_catalog(old)
    return old


def test_keep_change_fix_drop_against_legacy(tmp_path, monkeypatch):
    catalog = sample_release(tmp_path)
    coordinate_edge(catalog, accepted=False)
    old = legacy_release(tmp_path, catalog, monkeypatch)
    legacy, current = tmp_path / "legacy", tmp_path / "current"
    subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[1] / "tools/build_site.py"),
            "--catalog",
            str(old),
            "--output",
            str(legacy),
            "--repository",
            REPOSITORY,
        ],
        check=True,
    )
    build_site(catalog, current, REPOSITORY)
    old_index, new_index = [read(site / "index.json") for site in (legacy, current)]
    assert old_index.pop("preview") == [] and "preview" not in new_index
    old_rows = old_index.pop("rows")
    new_rows = new_index.pop("rows")
    assert old_index == new_index
    for before, after in zip(
        sorted(old_rows, key=lambda r: r["slug"]), new_rows, strict=True
    ):
        assert before.pop("available") and before.pop("catalog_number")
        assert "catalog_number" not in after and "available" not in after
        if after["name"] == "Example":
            assert "alias–a" in before["search"] and "aliasa" in after["search"]
        before.pop("search")
        for key, cell in before["values"].items():
            if cell:
                cell.pop("sort_value")
                after["values"][key].pop("sort_value")
        assert before == {k: v for k, v in after.items() if k != "search"}
        name = after["slug"] + ".json"
        a, b = [read(site / "views" / name) for site in (legacy, current)]

        # Sort keys belong to the home table; compare scientific views verbatim.
        def without_sort_keys(obj):
            return {
                k: v for k, v in obj.items() if k not in {"sort_group", "sort_value"}
            }

        a = json.loads(json.dumps(a), object_hook=without_sort_keys)
        assert a.pop("catalog_id").startswith("hvs-catalog") and "catalog_id" not in b
        for key in (
            "latest",
            "coordinates",
            "literature",
            "literature_defaults",
            "columns",
            "gaia",
            "gaia_url",
        ):
            assert a[key] == b[key]
        if after["name"] == "Example":
            monkeypatch.syspath_prepend(
                str(Path(__file__).resolve().parents[1] / "tools")
            )
            from sitegen.views import linked_by_position

            star = read(catalog / "stars/example.json")
            assert linked_by_position(star, read(catalog / star["provenance"]["path"]))
            assert not b["position_note"]
            assert (
                "Reviewed Alias" in b["more_aliases"]
                and "Reviewed Alias" not in a["more_aliases"]
            )
    with (
        (legacy / "downloads/stars.csv").open() as left,
        (current / "downloads/stars.csv").open() as right,
    ):
        a, b = csv.DictReader(left), csv.DictReader(right)
        assert a.fieldnames[0] == "catalog_id" and b.fieldnames[0] == "slug"
        assert a.fieldnames[1:] == b.fieldnames[1:] and len(b.fieldnames) == 107
        for old_row, new_row in zip(
            sorted(a, key=lambda r: r["name"]),
            sorted(b, key=lambda r: r["name"]),
            strict=True,
        ):
            if new_row["name"] == "Example":
                assert (
                    "Alias-A" in old_row["aliases"]
                    and "Alias-A" not in new_row["aliases"]
                )
                assert (
                    "Alias–A" in new_row["aliases"]
                    and "Reviewed Alias" in new_row["aliases"]
                )
            for field in b.fieldnames[3:]:
                assert old_row[field] == new_row[field]
    with (
        zipfile.ZipFile(legacy / "downloads/catalog.zip") as left,
        zipfile.ZipFile(current / "downloads/catalog.zip") as right,
    ):
        for archive, root in [(left, old), (right, catalog)]:
            assert archive.namelist() == sorted(
                "catalog/" + f.relative_to(root).as_posix()
                for f in root.rglob("*")
                if f.is_file()
            )
            assert {
                (i.date_time, i.external_attr, i.compress_type)
                for i in archive.infolist()
            } == {((1980, 1, 1, 0, 0, 0), 0o100644 << 16, zipfile.ZIP_DEFLATED)}
    a, b = [(site / "about.json").read_text() for site in (legacy, current)]
    for obsolete in ("hvs-catalog-000001", "positions within 5″", "2026-10-25"):
        assert obsolete in a and obsolete not in b
    for current_text in ("≤ 1″", "1″–5″", "slug", "2026-11-28"):
        assert current_text in b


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
    rows = read(output / "index.json")["rows"]
    assert [r["slug"] for r in rows] == ["hivel14-2101-00001", "hivel14-2101-00002"]
    for row in rows:
        slug = row["slug"]
        assert (
            read(output / "views" / f"{slug}.json")["download"]
            == f"downloads/{slug}.json"
        )
        assert (output / "downloads" / f"{slug}.json").read_bytes() == (
            catalog / "stars" / f"{slug}.json"
        ).read_bytes()
