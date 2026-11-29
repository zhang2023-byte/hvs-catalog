"""Version-scoped SIMBAD cache, TAP client seam, offline resolution, and science projection."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from ..science import LiteratureStar
from .identity import (
    ParsedCoordinate,
    gaia_conflicts,
    identifier_key,
    sdss_query_identifier,
    separation_arcsec,
    star_names,
    to_skycoord,
)
from .models import (
    SIMBAD_CACHE_FORMAT_VERSION,
    CachedSimbadFile,
    CatalogError,
    PublishedSimbad,
    SimbadCandidate,
    SimbadQuery,
    SimbadResponse,
    SimbadScience,
    SimbadStatus,
    SimbadSummary,
    SkyPosition,
    atomic_write_bytes,
    canonical_sha256,
    json_bytes,
)

SIMBAD_COORDINATE_RADIUS_ARCSEC = 5.0
SIMBAD_AUTO_COORDINATE_ARCSEC = 1.0
_EPS = 1e-9


def query_key(query: SimbadQuery) -> str:
    """Compute the canonical 64-hex cache key for one SIMBAD query."""
    return canonical_sha256(query.model_dump(mode="json", exclude_none=True))


def response_sha256(response: SimbadResponse) -> str:
    """Compute the canonical 64-hex content digest of a SIMBAD response."""
    return canonical_sha256(response.model_dump(mode="json", exclude_none=True))


class SimbadClient(Protocol):
    """External SIMBAD query seam (implemented by AstroquerySimbadClient or test fakes)."""

    def query(self, query: SimbadQuery) -> SimbadResponse: ...


class SimbadCache:
    """Version-scoped local SIMBAD cache directory (`<query_key>.json`, format_version=1)."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self.used: dict[str, str] = {}

    def _path(self, key: str) -> Path | None:
        return self.root / f"{key}.json" if self.root is not None else None

    def read_by_key(self, key: str) -> tuple[SimbadResponse, str] | None:
        path = self._path(key)
        if path is None or not path.exists():
            return None
        if path.is_symlink() or not path.is_file():
            raise CatalogError(f"Unsafe SIMBAD cache entry: {path}")
        try:
            envelope = CachedSimbadFile.model_validate_json(path.read_bytes())
        except ValidationError as exc:
            raise CatalogError(f"Invalid SIMBAD cache file {path.name}: {exc}") from exc
        if query_key(envelope.response.query) != key:
            raise CatalogError(
                f"SIMBAD cache file {path.name} key disagrees with its query."
            )
        if response_sha256(envelope.response) != envelope.sha256:
            raise CatalogError(
                f"SIMBAD cache file {path.name} failed sha256 verification."
            )
        self.used[key] = envelope.sha256
        return envelope.response, envelope.sha256

    def read(self, query: SimbadQuery) -> tuple[SimbadResponse, str] | None:
        key = query_key(query)
        found = self.read_by_key(key)
        if found is None:
            return None
        response, digest = found
        if response.query != query:
            raise CatalogError(
                f"Cached SIMBAD response for {key} does not match query."
            )
        return response, digest

    def write(self, response: SimbadResponse) -> tuple[str, str]:
        if self.root is None:
            raise CatalogError("Cannot write to an unbacked SimbadCache.")
        if self.root.is_symlink():
            raise CatalogError(
                f"Symbolic link is forbidden for SIMBAD cache: {self.root}"
            )
        self.root.mkdir(parents=True, exist_ok=True)
        key = query_key(response.query)
        digest = response_sha256(response)
        envelope = CachedSimbadFile(
            format_version=SIMBAD_CACHE_FORMAT_VERSION,
            sha256=digest,
            response=response,
        )
        target = self.root / f"{key}.json"
        atomic_write_bytes(target, json_bytes(envelope))
        self.used[key] = digest
        return key, digest


def identifier_query_inputs(
    star_nodes: Sequence[tuple[str, LiteratureStar]],
) -> dict[str, list[dict[str, Any]]]:
    """Map each derived SIMBAD identifier query string to its source identifier evidence."""
    inputs: dict[str, list[dict[str, Any]]] = {}
    for node_key, star in star_nodes:
        for ident in star.identifiers:
            original = identifier_key(ident.value)
            derived = sdss_query_identifier(ident.value)
            for key, derivation in (
                (original, "reported_identifier"),
                (derived, "sdss_standard_truncation"),
            ):
                if not key or (
                    derivation == "sdss_standard_truncation" and key == original
                ):
                    continue
                item = {
                    "source_record": node_key,
                    "original_identifier": ident.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "derivation": derivation,
                }
                bucket = inputs.setdefault(key, [])
                if item not in bucket:
                    bucket.append(item)
    return inputs


def identifier_queries_for(
    star_nodes: Sequence[tuple[str, LiteratureStar]],
) -> list[SimbadQuery]:
    """Return sorted identifier queries for one object group."""
    return [
        SimbadQuery(method="identifier", identifier=name)
        for name in sorted(identifier_query_inputs(star_nodes))
    ]


def coordinate_queries_for(
    coords: Mapping[str, ParsedCoordinate],
) -> list[SimbadQuery]:
    """Return sorted deduplicated 5.0-arcsec coordinate queries for one object group."""
    by_key: dict[str, SimbadQuery] = {}
    for parsed in coords.values():
        query = SimbadQuery(
            method="coordinates",
            position=parsed.position,
            radius_arcsec=SIMBAD_COORDINATE_RADIUS_ARCSEC,
        )
        by_key[query_key(query)] = query
    return [by_key[k] for k in sorted(by_key)]


def queries_for_group(
    star_nodes: Sequence[tuple[str, LiteratureStar]],
    coords: Mapping[str, ParsedCoordinate],
) -> list[SimbadQuery]:
    """Return all identifier and coordinate queries associated with one object group."""
    return [*identifier_queries_for(star_nodes), *coordinate_queries_for(coords)]


@dataclass
class SimbadResolution:
    """Offline SIMBAD resolution state for one final star group."""

    status: SimbadStatus
    method: str | None = None
    selected: SimbadCandidate | None = None
    reason: str | None = None
    queries: list[dict[str, Any]] = field(default_factory=list)
    matches: list[dict[str, Any]] = field(default_factory=list)
    bindings: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def resolve_simbad(
    star_nodes: Sequence[tuple[str, LiteratureStar]],
    coords: Mapping[str, ParsedCoordinate],
    cache: SimbadCache,
) -> SimbadResolution:
    """Resolve one star group purely offline against a version-scoped SimbadCache."""
    ident_sources = identifier_query_inputs(star_nodes)
    ident_queries = [
        SimbadQuery(method="identifier", identifier=name)
        for name in sorted(ident_sources)
    ]
    coord_queries = coordinate_queries_for(coords)
    coord_inputs: dict[str, list[dict[str, Any]]] = {}
    for node_key, parsed in sorted(coords.items()):
        q = SimbadQuery(
            method="coordinates",
            position=parsed.position,
            radius_arcsec=SIMBAD_COORDINATE_RADIUS_ARCSEC,
        )
        coord_inputs.setdefault(query_key(q), []).append(
            {
                "node": node_key,
                "position": {
                    **parsed.position.model_dump(mode="json", exclude_none=True),
                    "evidence": parsed.evidence,
                },
                "interpretation": parsed.interpretation(),
            }
        )

    all_names = [name for _, star in star_nodes for name in star_names(star)]
    if gaia_conflicts(all_names):
        return SimbadResolution(
            status="conflict",
            reason="Reported Gaia identities conflict within a release.",
        )

    history: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []
    warnings: list[str] = []
    any_failure = False

    def read_query(query: SimbadQuery) -> SimbadResponse | None:
        nonlocal any_failure
        found = cache.read(query)
        response, digest = found if found is not None else (None, None)
        entry: dict[str, Any] = {
            "query": query.model_dump(mode="json", exclude_none=True),
            "response_sha256": digest,
            "queried_at": response.queried_at if response else None,
            "client_version": response.client_version if response else None,
            "service_version": response.service_version if response else None,
            "error": response.error if response else None,
        }
        if query.method == "identifier":
            assert query.identifier is not None
            entry["identifier_inputs"] = ident_sources[query.identifier]
        else:
            q_key = query_key(query)
            entry["coordinate_inputs"] = coord_inputs[q_key]
            for item in coord_inputs[q_key]:
                if item["interpretation"]["frame_assumed"]:
                    warning = (
                        "Coordinate reference frame was not reported; "
                        "ICRS was assumed for matching."
                    )
                    if warning not in warnings:
                        warnings.append(warning)
        history.append(entry)
        if response is not None and response.error:
            any_failure = True
        return response

    # Pass 1: Identifier queries first.
    ident_selected: dict[str, SimbadCandidate] = {}
    for query in ident_queries:
        response = read_query(query)
        if response is None or response.error:
            continue
        for cand in response.candidates:
            matches.append(
                {
                    "main_id": cand.main_id,
                    "method": "identifier",
                    "identifier": query.identifier,
                    "candidate": cand.model_dump(mode="json", exclude_none=True),
                }
            )
            ident_selected[cand.main_id] = cand

    if len(ident_selected) > 1:
        return SimbadResolution(
            status="conflict",
            reason="Reliable identifiers resolve to different objects.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )
    if any_failure:
        return SimbadResolution(
            status="failed",
            reason="An identifier query failed.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )
    if ident_selected:
        chosen = next(iter(ident_selected.values()))
        external_names = [
            name
            for m in matches
            for name in (m["candidate"]["main_id"], *m["candidate"].get("aliases", []))
        ]
        if gaia_conflicts([*all_names, *external_names]):
            return SimbadResolution(
                status="conflict",
                reason="SIMBAD aliases conflict with reported identifiers.",
                queries=history,
                matches=matches,
                warnings=warnings,
            )
        if any(q["response_sha256"] is None for q in history):
            warnings.append("Some identifier queries have no cached response.")
        return SimbadResolution(
            status="matched",
            method="identifier",
            selected=chosen,
            queries=history,
            matches=matches,
            warnings=warnings,
        )

    # Do not fall back to coordinates while any identifier cache entry is missing.
    if any(q["response_sha256"] is None for q in history):
        return SimbadResolution(
            status="not_queried",
            reason="A required cached identifier response is missing.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )

    # Pass 2: Coordinate fallback (only when all identifier queries were cached with 0 matches).
    coord_choices: dict[str, SimbadCandidate] = {}
    ambiguous = False
    for query in coord_queries:
        response = read_query(query)
        if response is None or response.error:
            continue
        assert query.position is not None
        ranked: list[tuple[float, str, SimbadCandidate]] = []
        for cand in response.candidates:
            if cand.position is None:
                continue
            dist = separation_arcsec(query.position, cand.position)
            if dist <= SIMBAD_COORDINATE_RADIUS_ARCSEC + _EPS:
                ranked.append((dist, cand.main_id, cand))
                matches.append(
                    {
                        "main_id": cand.main_id,
                        "method": "coordinates",
                        "separation_arcsec": dist,
                        "candidate": cand.model_dump(mode="json", exclude_none=True),
                        "query": query.model_dump(mode="json", exclude_none=True),
                    }
                )
        ranked.sort(key=lambda item: (item[0], item[1]))
        if len(ranked) > 1:
            warn = "Multiple SIMBAD candidates; the nearest candidate was considered."
            if warn not in warnings:
                warnings.append(warn)
            if math.isclose(ranked[0][0], ranked[1][0], abs_tol=_EPS, rel_tol=0.0):
                ambiguous = True
                continue
        if ranked:
            cand = ranked[0][2]
            coord_choices[cand.main_id] = cand

    if any_failure:
        return SimbadResolution(
            status="failed",
            reason="A coordinate query failed.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )
    if ambiguous or len(coord_choices) > 1:
        return SimbadResolution(
            status="ambiguous",
            reason="Coordinates do not select one unambiguous nearest object.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )
    if coord_choices:
        chosen = next(iter(coord_choices.values()))
        if gaia_conflicts([*all_names, chosen.main_id, *chosen.aliases]):
            return SimbadResolution(
                status="conflict",
                reason="The nearest candidate conflicts with reported identifiers.",
                queries=history,
                matches=matches,
                warnings=warnings,
            )
        warnings.append(
            "SIMBAD association is based on coordinates only; no epoch propagation."
        )
        bindings = _build_coordinate_bindings(coords, chosen, history, matches)
        return SimbadResolution(
            status="matched",
            method="coordinates",
            selected=chosen,
            queries=history,
            matches=matches,
            bindings=bindings,
            warnings=warnings,
        )

    if (not ident_queries and not coord_queries) or any(
        q["response_sha256"] is None for q in history
    ):
        return SimbadResolution(
            status="not_queried",
            reason="No usable query or a required cached response is missing.",
            queries=history,
            matches=matches,
            warnings=warnings,
        )
    return SimbadResolution(
        status="not_found",
        reason="No candidate matched the requested identifiers or radius.",
        queries=history,
        matches=matches,
        warnings=warnings,
    )


def _build_coordinate_bindings(
    coords: Mapping[str, ParsedCoordinate],
    selected: SimbadCandidate,
    history: Sequence[dict[str, Any]],
    matches: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    bindings: list[dict[str, Any]] = []
    for node_key, parsed in sorted(coords.items()):
        q_dict = SimbadQuery(
            method="coordinates",
            position=parsed.position,
            radius_arcsec=SIMBAD_COORDINATE_RADIUS_ARCSEC,
        ).model_dump(mode="json", exclude_none=True)
        q_hist = next((q for q in history if q["query"] == q_dict), None)
        q_matches = [m for m in matches if m.get("query") == q_dict]
        chosen_match = next(
            (m for m in q_matches if m["main_id"] == selected.main_id), None
        )
        if chosen_match is None or q_hist is None or not q_hist.get("response_sha256"):
            continue
        bindings.append(
            {
                "method": "coordinates",
                "left": node_key,
                "right": f"simbad:{selected.main_id}",
                "accepted": True,
                "details": {
                    "left_position": {
                        **parsed.position.model_dump(mode="json", exclude_none=True),
                        "evidence": parsed.evidence,
                    },
                    "coordinate_interpretation": parsed.interpretation(),
                    "right_position": chosen_match["candidate"].get("position"),
                    "separation_arcsec": chosen_match["separation_arcsec"],
                    "threshold_arcsec": SIMBAD_COORDINATE_RADIUS_ARCSEC,
                    "epoch_propagation": False,
                    "selection": "nearest",
                    "query": q_hist,
                    "candidates": q_matches,
                },
            }
        )
    return bindings


# --- Science Projection & Publication Compaction ---


def _nonempty(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def _clean(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in mapping.items() if _nonempty(v)}


class _FieldCursor:
    def __init__(self, fields: Mapping[str, dict[str, Any]]) -> None:
        self.fields = fields
        self.used: set[str] = set()

    def take(self, key: str) -> dict[str, Any]:
        self.used.add(key)
        item = self.fields.get(key, {})
        return copy.deepcopy(item) if _nonempty(item.get("value")) else {}

    def value(self, key: str) -> Any:
        return self.take(key).get("value")

    def metadata(self, prefix: str) -> dict[str, Any]:
        return _clean(
            {
                target: self.value(f"{prefix}_{source}")
                for source, target in (
                    ("qual", "quality"),
                    ("bibcode", "bibcode"),
                    ("wavelength", "wavelength"),
                )
            }
        )

    def remaining(self, administrative: set[str] = frozenset()) -> dict[str, Any]:
        return {
            k: copy.deepcopy(v)
            for k, v in self.fields.items()
            if k not in self.used
            and k not in administrative
            and not k.endswith("_prec")
            and _nonempty(v.get("value"))
        }


def _ellipse(cursor: _FieldCursor, prefix: str) -> dict[str, Any]:
    return _clean(
        {
            name: cursor.take(f"{prefix}_err_{col}")
            for name, col in (("major", "maj"), ("minor", "min"), ("angle", "angle"))
        }
    )


def _measurement(
    cursor: _FieldCursor,
    value_key: str,
    error_key: str | None = None,
    prefix: str | None = None,
) -> dict[str, Any]:
    result = cursor.take(value_key)
    if error_key and (error := cursor.take(error_key)):
        result["error"] = error["value"]
        if "unit" in error and error["unit"] != result.get("unit"):
            result["error_unit"] = error["unit"]
    if prefix:
        result.update(cursor.metadata(prefix))
    return result


def project_simbad_science(
    candidate: SimbadCandidate | Mapping[str, Any],
) -> SimbadScience:
    """Project raw SIMBAD TAP columns into structured science without rounding or unit conversion."""
    raw = (
        candidate.model_dump(mode="json", exclude_none=True)
        if isinstance(candidate, SimbadCandidate)
        else candidate
    )
    cursor = _FieldCursor(raw.get("fields", {}))
    coordinates = _clean({"ra": cursor.take("ra"), "dec": cursor.take("dec")})
    if pos := raw.get("position"):
        for axis in ("ra", "dec"):
            coordinates.setdefault(axis, {"value": pos[f"{axis}_deg"], "unit": "deg"})
        coordinates.update(_clean({k: pos.get(k) for k in ("frame", "equinox")}))
    coordinates.update(
        _clean({"error_ellipse": _ellipse(cursor, "coo"), **cursor.metadata("coo")})
    )
    proper_motion = _clean(
        {
            "ra_cosdec": cursor.take("pmra"),
            "dec": cursor.take("pmdec"),
            "error_ellipse": _ellipse(cursor, "pm"),
            **cursor.metadata("pm"),
        }
    )
    velocity = _clean(
        {
            "radial_velocity": cursor.take("rvz_radvel"),
            "redshift": cursor.take("rvz_redshift"),
            "reported_as": cursor.value("rvz_type"),
            "error": cursor.take("rvz_err"),
            "nature": cursor.value("rvz_nature"),
            **cursor.metadata("rvz"),
        }
    )
    photometry: list[dict[str, Any]] = []
    for band in raw.get("photometry", []):
        band_cursor = _FieldCursor(band.get("fields", {}))
        row: dict[str, Any] = {
            "band": band["band"],
            **_measurement(band_cursor, "flux", "flux_err"),
            **_clean({k: band_cursor.value(k) for k in ("system", "bibcode")}),
            **_clean({"quality": band_cursor.value("qual")}),
        }
        if band_cursor.fields.get("filter", {}).get("value") == band["band"]:
            band_cursor.used.add("filter")
        row.update(_clean({"additional_fields": band_cursor.remaining({"oidref"})}))
        photometry.append(row)

    result: dict[str, Any] = _clean(
        {
            "main_id": raw["main_id"],
            "aliases": raw.get("aliases", []),
            "object_type": cursor.value("otype"),
            "coordinates": coordinates,
            "proper_motion": proper_motion,
            "parallax": _measurement(cursor, "plx_value", "plx_err", "plx"),
            "velocity": velocity,
            "spectral_type": _measurement(cursor, "sp_type", prefix="sp"),
            "photometry": photometry,
        }
    )
    for col, value in (
        ("main_id", raw["main_id"]),
        ("otype_txt", result.get("object_type")),
    ):
        if cursor.fields.get(col, {}).get("value") == value:
            cursor.used.add(col)
    result.update(
        _clean({"additional_fields": cursor.remaining({"nbref", "hpx", "update_date"})})
    )
    return SimbadScience.model_validate(result)


def build_published_simbad(resolution: SimbadResolution) -> PublishedSimbad:
    """Deduplicate candidates/queries via local JSON pointer `$ref` inside provenance."""
    selected_dict = (
        resolution.selected.model_dump(mode="json", exclude_none=True)
        if resolution.selected is not None
        else None
    )
    alternatives: list[dict[str, Any]] = []
    queries: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []

    def cand_ref(value: dict[str, Any]) -> dict[str, str]:
        if value == selected_dict:
            return {"$ref": "#/simbad/selected"}
        if value not in alternatives:
            alternatives.append(value)
        return {"$ref": f"#/simbad/alternatives/{alternatives.index(value)}"}

    def query_ref(value: dict[str, Any]) -> dict[str, str]:
        if value not in queries:
            queries.append(copy.deepcopy(value))
        return {"$ref": f"#/simbad/queries/{queries.index(value)}"}

    def match_ref(value: dict[str, Any]) -> dict[str, str]:
        cloned = copy.deepcopy(value)
        for field_name in ("candidate", "rejected_candidate"):
            if field_name in cloned and isinstance(cloned[field_name], dict):
                cloned[field_name] = cand_ref(cloned[field_name])
        if cloned not in matches:
            matches.append(cloned)
        return {"$ref": f"#/simbad/matches/{matches.index(cloned)}"}

    for q in resolution.queries:
        query_ref(q)
    for m in resolution.matches:
        match_ref(m)

    compact_bindings: list[dict[str, Any]] = []
    for binding in resolution.bindings:
        cloned = copy.deepcopy(binding)
        details = cloned.get("details", {})
        if "query" in details and isinstance(details["query"], dict):
            details["query"] = query_ref(details["query"])
        if "candidates" in details and isinstance(details["candidates"], list):
            details["candidates"] = [match_ref(c) for c in details["candidates"]]
        compact_bindings.append(cloned)

    return PublishedSimbad.model_validate(
        _clean(
            {
                "status": resolution.status,
                "method": resolution.method,
                "selected": resolution.selected,
                "reason": resolution.reason,
                "queries": queries,
                "matches": matches,
                "alternatives": alternatives,
                "bindings": compact_bindings,
            }
        )
    )


def compact_simbad_summary(published: PublishedSimbad) -> SimbadSummary:
    """Derive the compact `stars/<slug>.json` SIMBAD summary from provenance trace."""
    match: dict[str, Any] = {}
    if published.selected is not None:
        if published.method == "identifier":
            match["identifiers"] = sorted(
                {
                    item["identifier"]
                    for item in published.matches
                    if item.get("method") == "identifier"
                    and item.get("main_id") == published.selected.main_id
                    and "rejected_candidate" not in item
                }
            )
        elif published.method == "coordinates":
            coord_entries: list[dict[str, Any]] = []
            for binding in published.bindings:
                if (
                    not binding.get("accepted", True)
                    or binding.get("right") != f"simbad:{published.selected.main_id}"
                ):
                    continue
                details = binding["details"]
                interp = details.get("coordinate_interpretation", {})
                entry: dict[str, Any] = {
                    "source_record": binding["left"],
                    "separation_arcsec": details["separation_arcsec"],
                    "radius_arcsec": details["threshold_arcsec"],
                }
                count = len(details.get("candidates", []))
                if count > 1:
                    entry["candidate_count"] = count
                if interp.get("frame_assumed"):
                    entry["assumed_frame"] = interp["frame"]
                if entry not in coord_entries:
                    coord_entries.append(entry)
            if coord_entries:
                match["coordinates"] = coord_entries
    elif published.status in {"conflict", "ambiguous"}:
        match["candidates"] = sorted(
            {m["main_id"] for m in published.matches if m.get("main_id")}
        )

    times = [q["queried_at"] for q in published.queries if q.get("queried_at")]
    return SimbadSummary.model_validate(
        _clean(
            {
                "status": published.status,
                "method": published.method,
                "selected": project_simbad_science(published.selected)
                if published.selected is not None
                else None,
                "reason": published.reason,
                "match": _clean(match),
                "last_queried_at": max(times, key=datetime.fromisoformat)
                if times
                else None,
            }
        )
    )


# --- Live Astroquery TAP Client ---


class AstroquerySimbadClient:
    """Query SIMBAD `basic`, `ids`, and `flux` TAP tables via astroquery (maxrec=10000)."""

    def __init__(self, client: Any = None, *, server: str | None = None) -> None:
        if client is None:
            from astroquery.simbad import Simbad

            client = Simbad()
        if server is not None:
            client.server = server
        self.client = client

    def query(self, query: SimbadQuery) -> SimbadResponse:
        import numpy as np
        from astroquery.exceptions import RemoteServiceError
        from pyvo.dal.exceptions import DALAccessError
        from requests.exceptions import RequestException

        captured: list[tuple[str, list[bytes]]] = []
        if hasattr(self.client, "clear_cache"):
            self.client.clear_cache()

        def capture(response: Any, *args: Any, **kwargs: Any) -> None:
            chunks: list[bytes] = []
            captured.append((response.encoding or "utf-8", chunks))
            original_read = response.raw.read

            def record_read(*read_args: Any, **read_kwargs: Any) -> bytes:
                data = original_read(*read_args, **read_kwargs)
                chunks.append(data)
                return data

            response.raw.read = record_read

        session = getattr(self.client, "_session", None)
        if session is not None:
            session.hooks.setdefault("response", []).append(capture)

        def clean_val(item: Any) -> Any:
            if np.ma.is_masked(item):
                return None
            if hasattr(item, "item"):
                item = item.item()
            if isinstance(item, bytes):
                item = item.decode("utf-8", errors="replace")
            if isinstance(item, float) and not math.isfinite(item):
                return None
            return item

        def table_fields(table: Any, row: Any) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for name in table.colnames:
                val = clean_val(row[name])
                if val is None:
                    continue
                entry: dict[str, Any] = {"value": val}
                if table[name].unit is not None:
                    entry["unit"] = str(table[name].unit)
                out[name] = entry
            return out

        candidates: list[SimbadCandidate] = []
        error: str | None = None
        try:
            if query.method == "identifier":
                assert query.identifier is not None
                escaped = query.identifier.replace("'", "''")
                where = f"b.oid IN (SELECT oidref FROM ident WHERE id = '{escaped}')"
            else:
                assert query.position is not None
                pos = to_skycoord(query.position).icrs
                where = (
                    "1=CONTAINS(POINT('ICRS',b.ra,b.dec),CIRCLE('ICRS',"
                    f"{pos.ra.deg:.16g},{pos.dec.deg:.16g},{SIMBAD_COORDINATE_RADIUS_ARCSEC / 3600:.16g}))"
                )
            table = self.client.query_tap(
                "SELECT b.*, i.ids FROM basic AS b LEFT JOIN ids AS i ON b.oid=i.oidref WHERE "
                + where,
                maxrec=10000,
            )
            if len(table) >= 10000:
                raise ValueError("SIMBAD candidate response reached its row limit.")
            for row in table:
                data = table_fields(table, row)
                main_id = str(clean_val(row["main_id"]))
                aliases = sorted(
                    {a for a in str(clean_val(row["ids"]) or "").split("|") if a}
                )
                oid = int(row["oid"])
                flux = self.client.query_tap(
                    f"SELECT * FROM flux WHERE oidref={oid}", maxrec=10000
                )
                if len(flux) >= 10000:
                    raise ValueError(
                        "SIMBAD photometry response reached its row limit."
                    )
                photometry = []
                for flux_row in flux:
                    band_data = table_fields(flux, flux_row)
                    if "filter" not in band_data:
                        raise ValueError("Returned photometry has no band.")
                    photometry.append(
                        {"band": band_data["filter"]["value"], "fields": band_data}
                    )
                cand_pos = None
                if "ra" in data and "dec" in data:
                    cand_pos = SkyPosition(
                        ra_deg=float(data["ra"]["value"]),
                        dec_deg=float(data["dec"]["value"]),
                        frame="icrs",
                    )
                candidates.append(
                    SimbadCandidate(
                        main_id=main_id,
                        aliases=aliases,
                        position=cand_pos,
                        fields={
                            k: v for k, v in data.items() if k not in {"ids", "oid"}
                        },
                        photometry=photometry,
                    )
                )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RequestException,
            DALAccessError,
            RemoteServiceError,
        ) as exc:
            error = f"{type(exc).__name__}: {exc}"
            candidates = []
        finally:
            if session is not None and capture in session.hooks.get("response", []):
                session.hooks["response"].remove(capture)

        return SimbadResponse(
            query=query,
            queried_at=datetime.now(UTC).isoformat(),
            client_version=version("astroquery"),
            candidates=candidates,
            raw_response=[
                b"".join(chunks).decode(encoding, errors="replace")
                for encoding, chunks in captured
            ],
            error=error,
        )
