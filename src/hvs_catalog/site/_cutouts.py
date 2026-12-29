"""Fetch and cache survey finding charts via CDS HiPS2FITS."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

from hvs_catalog.catalog import verify_catalog

from ._views import choose, coordinates

CUTOUTS_FORMAT_VERSION = 1
HIPS2FITS_URL = "https://alasky.cds.unistra.fr/hips-image-services/hips2fits"
PANSTARRS_HIPS = "CDS/P/PanSTARRS/DR1/color-i-r-g"
SKYMAPPER_HIPS = "CDS/P/Skymapper/DR4/color"
DSS2_HIPS = "CDS/P/DSS2/color"
SURVEY_LABELS = {
    PANSTARRS_HIPS: "Pan-STARRS DR1 (i/r/g)",
    SKYMAPPER_HIPS: "SkyMapper DR4 (i/r/g)",
    DSS2_HIPS: "DSS2 color",
}
DEFAULT_FOV_ARCMIN = 2.0
DEFAULT_SIZE_PX = 300
DEFAULT_MIN_PRIMARY_BYTES = 6000
PANSTARRS_MIN_DEC = -30.0
_JPEG_MAGIC = b"\xff\xd8\xff"


class CutoutError(ValueError):
    """Raised for invalid cutout archive inputs or parameters."""


def _star_coordinates(star: dict[str, Any]) -> tuple[str, str, str] | None:
    quantities = {q["quantity"]: q["values"] for q in star.get("quantities", [])}
    defaults = {
        key: choose(quantities[key]) for key in ("ra", "dec") if key in quantities
    }
    coords = coordinates(star, defaults)
    if coords is None:
        return None
    source = "SIMBAD" if coords["text"].endswith("(SIMBAD)") else "paper"
    return coords["ra"], coords["dec"], source


def _hips_candidates(dec_deg: float) -> tuple[str, ...]:
    if dec_deg >= PANSTARRS_MIN_DEC:
        return (PANSTARRS_HIPS, DSS2_HIPS)
    return (SKYMAPPER_HIPS, DSS2_HIPS)


def _cutout_url(
    base_url: str,
    hips: str,
    ra_deg: str,
    dec_deg: str,
    fov_arcmin: float,
    size_px: int,
) -> str:
    params = {
        "hips": hips,
        "ra": ra_deg,
        "dec": dec_deg,
        "fov": f"{fov_arcmin / 60:.6f}",
        "width": str(size_px),
        "height": str(size_px),
        "projection": "TAN",
        "format": "jpg",
    }
    return f"{base_url}?{urlencode(params)}"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _write_index(output: Path, index: dict[str, Any]) -> None:
    payload = (
        json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    _atomic_write(output / "index.json", payload)


def _load_existing_index(output: Path) -> dict[str, Any]:
    path = output / "index.json"
    if not path.exists():
        return {"format_version": CUTOUTS_FORMAT_VERSION, "stars": {}}
    if path.is_symlink():
        raise CutoutError("Cutouts index.json must not be a symbolic link")
    data = json.loads(path.read_bytes())
    if (
        not isinstance(data, dict)
        or type(data.get("format_version")) is not int
        or data["format_version"] != CUTOUTS_FORMAT_VERSION
        or not isinstance(data.get("stars"), dict)
    ):
        raise CutoutError("Invalid cutouts index.json format")
    return data


def _is_valid_cached(
    output: Path,
    entry: dict[str, Any] | None,
    ra_deg: str,
    dec_deg: str,
    fov_arcmin: float,
    size_px: int,
) -> bool:
    if not isinstance(entry, dict) or entry.get("status") != "ok":
        return False
    if (
        entry.get("ra_deg") != ra_deg
        or entry.get("dec_deg") != dec_deg
        or entry.get("fov_arcmin") != fov_arcmin
        or entry.get("size_px") != size_px
    ):
        return False
    rel = entry.get("file")
    digest = entry.get("sha256")
    if not isinstance(rel, str) or not isinstance(digest, str):
        return False
    image_path = (output / rel).resolve()
    root = output.resolve()
    if root not in image_path.parents or not image_path.is_file():
        return False
    return hashlib.sha256(image_path.read_bytes()).hexdigest() == digest


def fetch_cutouts(
    catalog: Path,
    output: Path,
    *,
    slugs: Sequence[str] | None = None,
    dry_run: bool = False,
    retry_failed: bool = False,
    fov_arcmin: float = DEFAULT_FOV_ARCMIN,
    size_px: int = DEFAULT_SIZE_PX,
    base_url: str = HIPS2FITS_URL,
    delay_seconds: float = 0.25,
    timeout_seconds: float = 30.0,
    min_primary_bytes: int = DEFAULT_MIN_PRIMARY_BYTES,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Fetch or preview survey finding charts for stars in a verified catalog."""
    if fov_arcmin <= 0 or size_px <= 0:
        raise CutoutError("fov_arcmin and size_px must be positive")
    if delay_seconds < 0 or timeout_seconds <= 0:
        raise CutoutError("delay_seconds must be >= 0 and timeout_seconds > 0")

    catalog_root = Path(catalog).resolve()
    output_raw = Path(output).absolute()
    if output_raw.is_symlink():
        raise CutoutError("Cutouts output directory must not be a symbolic link")
    output_root = output_raw.resolve()
    if (
        output_root == catalog_root
        or output_root in catalog_root.parents
        or catalog_root in output_root.parents
    ):
        raise CutoutError("Cutouts output must be separate from the catalog")

    manifest = verify_catalog(catalog_root)
    stars_index = json.loads((catalog_root / manifest.stars.path).read_bytes())["stars"]
    by_slug = {entry["slug"]: entry for entry in stars_index}

    if slugs is not None:
        requested = list(dict.fromkeys(slugs))
        unknown = [s for s in requested if s not in by_slug]
        if unknown:
            raise CutoutError(f"Unknown star slugs: {', '.join(unknown)}")
        targets = [by_slug[s] for s in requested]
    else:
        targets = stars_index

    index = _load_existing_index(output_root)
    existing_stars: dict[str, Any] = index["stars"]

    cached = 0
    skipped_no_coordinates = 0
    skipped_failed = 0
    planned: list[dict[str, Any]] = []

    for entry in targets:
        slug = entry["slug"]
        star = json.loads((catalog_root / entry["file"]["path"]).read_bytes())
        coords = _star_coordinates(star)
        if coords is None:
            skipped_no_coordinates += 1
            continue
        ra_deg, dec_deg, coord_source = coords
        prior = existing_stars.get(slug)
        if _is_valid_cached(output_root, prior, ra_deg, dec_deg, fov_arcmin, size_px):
            cached += 1
            continue
        if (
            isinstance(prior, dict)
            and prior.get("status") == "failed"
            and not retry_failed
        ):
            skipped_failed += 1
            continue
        candidates = _hips_candidates(float(dec_deg))
        planned.append(
            {
                "slug": slug,
                "display_name": star["display_name"],
                "ra_deg": ra_deg,
                "dec_deg": dec_deg,
                "coord_source": coord_source,
                "hips": candidates[0],
                "fallback_hips": candidates[1] if len(candidates) > 1 else None,
                "url": _cutout_url(
                    base_url, candidates[0], ra_deg, dec_deg, fov_arcmin, size_px
                ),
            }
        )

    summary: dict[str, Any] = {
        "catalog_data_version": manifest.data_version,
        "output": str(output_root),
        "dry_run": dry_run,
        "fov_arcmin": fov_arcmin,
        "size_px": size_px,
        "targets": len(targets),
        "cached": cached,
        "skipped_no_coordinates": skipped_no_coordinates,
        "skipped_failed": skipped_failed,
        "planned": len(planned),
        "fetched": 0,
        "failed": 0,
    }
    if dry_run:
        summary["planned_queries"] = planned
        return summary

    index["catalog_data_version"] = manifest.data_version
    index["fov_arcmin"] = fov_arcmin
    index["size_px"] = size_px
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "images").mkdir(exist_ok=True)

    owns_session = session is None
    client = session or requests.Session()
    headers = {"User-Agent": "hvs-catalog/1.0"}
    fetched = 0
    failed = 0

    try:
        for idx, item in enumerate(planned):
            if idx > 0 and delay_seconds > 0:
                time.sleep(delay_seconds)
            slug = item["slug"]
            candidates = (
                (item["hips"], item["fallback_hips"])
                if item["fallback_hips"]
                else (item["hips"],)
            )
            last_error = "Unknown error"
            saved = False
            for hips in candidates:
                url = _cutout_url(
                    base_url,
                    hips,
                    item["ra_deg"],
                    item["dec_deg"],
                    fov_arcmin,
                    size_px,
                )
                try:
                    response = client.get(url, headers=headers, timeout=timeout_seconds)
                except requests.RequestException as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue
                if response.status_code != 200:
                    last_error = f"HTTP {response.status_code}"
                    continue
                content = response.content
                if not content.startswith(_JPEG_MAGIC):
                    last_error = "Response was not a JPEG image"
                    continue
                if hips != DSS2_HIPS and len(content) < min_primary_bytes:
                    last_error = (
                        f"Primary survey tile looked blank ({len(content)} bytes)"
                    )
                    continue
                rel_path = f"images/{slug}.jpg"
                _atomic_write(output_root / rel_path, content)
                existing_stars[slug] = {
                    "status": "ok",
                    "ra_deg": item["ra_deg"],
                    "dec_deg": item["dec_deg"],
                    "coord_source": item["coord_source"],
                    "hips": hips,
                    "survey_label": SURVEY_LABELS.get(hips, hips),
                    "fov_arcmin": fov_arcmin,
                    "size_px": size_px,
                    "file": rel_path,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "bytes": len(content),
                    "fetched_at": datetime.now(UTC).isoformat(),
                }
                fetched += 1
                saved = True
                break
            if not saved:
                existing_stars[slug] = {
                    "status": "failed",
                    "ra_deg": item["ra_deg"],
                    "dec_deg": item["dec_deg"],
                    "coord_source": item["coord_source"],
                    "error": last_error,
                    "fetched_at": datetime.now(UTC).isoformat(),
                }
                failed += 1
            _write_index(output_root, index)
        if not planned and not (output_root / "index.json").exists():
            _write_index(output_root, index)
    finally:
        if owns_session:
            client.close()

    summary["fetched"] = fetched
    summary["failed"] = failed
    return summary
