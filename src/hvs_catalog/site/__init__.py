"""Build a portable static site from a verified Released Catalog."""

import csv
import hashlib
import json
import shutil
import zipfile
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from hvs_catalog.catalog import verify_catalog

from ._about import SEARCH_PERIOD, SEARCH_TERMS, about_view
from ._views import HOME_KEYS, NUMERIC_FIELDS, QUANTITIES, rank_home_values, star_view

__all__ = ["build_site"]


def _catalog_json(path):
    record = json.loads(path.read_bytes())
    if type(record.get("format_version")) is not int or record["format_version"] != 1:
        raise ValueError(f"Expected format_version 1 in {path.name}")
    return record


def _write_json(path, data):
    path.write_text(
        json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
    )


def build_site(
    catalog: Path,
    output: Path,
    repository: str,
    *,
    search_terms: tuple[str, ...] = SEARCH_TERMS,
    search_period: tuple[str, str] = SEARCH_PERIOD,
    simbad_date: str | None = None,
) -> None:
    """Verify the catalog and publish a complete site into a new, separate directory."""
    output = Path(output).absolute()
    catalog = Path(catalog).resolve()
    destination = output.resolve()
    if (
        destination == catalog
        or destination in catalog.parents
        or catalog in destination.parents
    ):
        raise ValueError("Output must be separate from the read-only catalog")
    if destination.exists() or output.is_symlink():
        raise ValueError("Output already exists")
    output = destination
    url = urlsplit(repository)
    if any(c.isspace() for c in repository) or "\\" in repository:
        raise ValueError("Invalid HTTPS repository URL")
    _ = url.port  # urlsplit validates the port on access.
    if url.scheme != "https" or not url.hostname or not url.path.strip("/"):
        raise ValueError("Repository must be an HTTPS repository URL")
    manifest = verify_catalog(catalog)
    _catalog_json(catalog / "manifest.json")
    for paper in _catalog_json(catalog / manifest.papers.path)["papers"].values():
        pdf = urlsplit(paper["pdf_url"])
        if pdf.scheme != "https" or not pdf.hostname:
            raise ValueError("Fixed PDF links must use HTTPS")
    views, rows, records = [], [], []
    sources = set()
    query_dates = []
    for entry in _catalog_json(catalog / manifest.stars.path)["stars"]:
        star = _catalog_json(catalog / entry["file"]["path"])
        provenance = _catalog_json(catalog / star["provenance"]["path"])
        view, row, record = star_view(star, provenance, repository)
        views.append(view)
        rows.append(row)
        records.append(record)
        queried = star.get("simbad", {}).get("last_queried_at")
        if queried and simbad_date is None:
            stamp = datetime.fromisoformat(queried)
            query_dates.append(
                stamp.replace(tzinfo=stamp.tzinfo or UTC)
                .astimezone(UTC)
                .date()
                .isoformat()
            )
        sources.update(star["sources"])
    rank_home_values(rows)
    index = {
        "data_version": manifest.data_version,
        "paper_count": manifest.counts.papers,
        "contributing_papers": len(sources),
        "star_count": len(rows),
        "columns": [
            {"key": key, "label": label, "unit": unit}
            for key, label, unit, _ in QUANTITIES
            if key in HOME_KEYS
        ],
        "rows": rows,
        "repository": repository,
    }
    about = about_view(
        index,
        search_terms,
        search_period,
        simbad_date if simbad_date is not None else max(query_dates, default=None),
    )
    output.mkdir(parents=True)
    try:
        downloads = output / "downloads"
        downloads.mkdir()
        (output / "views").mkdir()
        _write_json(output / "index.json", index)
        _write_json(output / "about.json", about)
        assets = files(__package__).joinpath("assets")
        script = assets.joinpath("app.js").read_bytes()
        (output / "app.js").write_bytes(script)
        (output / "style.css").write_bytes(assets.joinpath("style.css").read_bytes())
        template = Template(assets.joinpath("index.html").read_text(encoding="utf-8"))
        (output / "index.html").write_text(
            template.substitute(app_version=hashlib.sha256(script).hexdigest()),
            encoding="utf-8",
        )
        with zipfile.ZipFile(downloads / "catalog.zip", "w") as archive:
            for path in sorted(
                catalog.rglob("*"), key=lambda p: p.relative_to(catalog).as_posix()
            ):
                if path.is_file():
                    info = zipfile.ZipInfo(
                        "catalog/" + path.relative_to(catalog).as_posix()
                    )
                    info.create_system = 3
                    info.external_attr = 0o100644 << 16
                    archive.writestr(
                        info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED
                    )
        for view in views:
            name = view["slug"] + ".json"
            _write_json(output / "views" / name, view)
            shutil.copyfile(catalog / "stars" / name, downloads / name)
        fields = [
            "slug",
            "name",
            "aliases",
            "gaia_dr3_id",
            "ra_deg",
            "dec_deg",
            "papers",
            "first",
        ]
        for _, _, _, stem in QUANTITIES:
            fields.extend(
                stem if f == "value" else f"{stem}_{f}"
                for f in (
                    *NUMERIC_FIELDS,
                    "limit",
                    "lower_inclusive",
                    "upper_inclusive",
                    "approximate",
                    "source",
                )
            )
        with (downloads / "stars.csv").open(
            "w", newline="", encoding="utf-8"
        ) as stream:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows(records)
    except BaseException:
        shutil.rmtree(output)
        raise
