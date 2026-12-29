"""Build a portable static site from a verified Released Catalog."""

import csv
import hashlib
import json
import shutil
import zipfile
from datetime import UTC, datetime
from importlib import import_module
from importlib.resources import files
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from hvs_catalog.catalog import verify_catalog

from ._about import SEARCH_PERIOD, SEARCH_TERMS, about_view
from ._views import (
    HOME_KEYS,
    NUMERIC_FIELDS,
    QUANTITIES,
    SPECTRAL_CLASS_ORDER,
    filter_options,
    papers_view,
    rank_home_values,
    star_view,
)

_CUTOUT_EXPORTS = frozenset(
    {
        "CUTOUTS_FORMAT_VERSION",
        "DEFAULT_FOV_ARCMIN",
        "DEFAULT_SIZE_PX",
        "DSS2_HIPS",
        "HIPS2FITS_URL",
        "PANSTARRS_HIPS",
        "SKYMAPPER_HIPS",
        "SURVEY_LABELS",
        "CutoutError",
        "fetch_cutouts",
    }
)

__all__ = [
    "CUTOUTS_FORMAT_VERSION",
    "DEFAULT_FOV_ARCMIN",
    "DEFAULT_SIZE_PX",
    "DSS2_HIPS",
    "HIPS2FITS_URL",
    "PANSTARRS_HIPS",
    "SKYMAPPER_HIPS",
    "SURVEY_LABELS",
    "CutoutError",
    "build_site",
    "fetch_cutouts",
]


def __getattr__(name: str):
    if name in _CUTOUT_EXPORTS:
        module = import_module("._cutouts", __package__)
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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


def _load_cutouts(cutouts: Path | None):
    if cutouts is None:
        return None, {}
    raw = Path(cutouts).absolute()
    if raw.is_symlink():
        raise ValueError("Cutouts directory must not be a symbolic link")
    root = raw.resolve()
    index_path = root / "index.json"
    if index_path.is_symlink() or not index_path.is_file():
        raise ValueError("Cutouts directory must contain index.json")
    data = json.loads(index_path.read_bytes())
    if (
        not isinstance(data, dict)
        or type(data.get("format_version")) is not int
        or data["format_version"] != 1
        or not isinstance(data.get("stars"), dict)
    ):
        raise ValueError("Expected format_version 1 in cutouts index.json")
    return root, data["stars"]


def _verified_cutout_file(cutouts_root: Path, entry: dict) -> Path:
    rel = entry.get("file")
    digest = entry.get("sha256")
    if not isinstance(rel, str) or not isinstance(digest, str):
        raise TypeError("Cutout entry missing string file or sha256")
    candidate = cutouts_root / rel
    if candidate.is_symlink():
        raise ValueError("Cutout image must not be a symbolic link")
    resolved = candidate.resolve()
    if cutouts_root not in resolved.parents or not resolved.is_file():
        raise ValueError(f"Cutout image missing or outside archive: {rel}")
    if hashlib.sha256(resolved.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Cutout image checksum mismatch: {rel}")
    return resolved


def build_site(
    catalog: Path,
    output: Path,
    repository: str,
    *,
    search_terms: tuple[str, ...] = SEARCH_TERMS,
    search_period: tuple[str, str] = SEARCH_PERIOD,
    simbad_date: str | None = None,
    cutouts: Path | None = None,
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
    cutouts_root, cutouts_stars = _load_cutouts(cutouts)
    if cutouts_root is not None and (
        destination == cutouts_root
        or destination in cutouts_root.parents
        or cutouts_root in destination.parents
    ):
        raise ValueError("Output must be separate from the cutouts archive")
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
    cutout_files = []
    contributing = {}
    query_dates = []
    for entry in _catalog_json(catalog / manifest.stars.path)["stars"]:
        star = _catalog_json(catalog / entry["file"]["path"])
        provenance = _catalog_json(catalog / star["provenance"]["path"])
        cutout_entry = None
        if cutouts_root is not None:
            candidate = cutouts_stars.get(star["slug"])
            if isinstance(candidate, dict) and candidate.get("status") == "ok":
                cutout_files.append(
                    (star["slug"], _verified_cutout_file(cutouts_root, candidate))
                )
                cutout_entry = candidate
        view, row, record = star_view(star, provenance, repository, cutout=cutout_entry)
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
        for source_id, source_meta in star["sources"].items():
            paper = contributing.setdefault(
                source_id, {"source": source_meta, "stars": []}
            )
            paper["stars"].append({"name": star["display_name"], "slug": star["slug"]})
    rank_home_values(rows)
    index = {
        "data_version": manifest.data_version,
        "paper_count": manifest.counts.papers,
        "contributing_papers": len(contributing),
        "star_count": len(rows),
        "columns": [
            {"key": key, "label": label, "unit": unit}
            for key, label, unit, _ in QUANTITIES
            if key in HOME_KEYS
        ],
        "spectral_classes": filter_options(
            rows, "spectral_class", SPECTRAL_CLASS_ORDER
        ),
        "rows": rows,
        "repository": repository,
    }
    papers = papers_view(manifest.counts.papers, len(rows), contributing)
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
        _write_json(output / "papers.json", papers)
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
        if cutout_files:
            cutouts_out = output / "cutouts"
            cutouts_out.mkdir()
            for slug, source_image in cutout_files:
                shutil.copyfile(source_image, cutouts_out / f"{slug}.jpg")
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
