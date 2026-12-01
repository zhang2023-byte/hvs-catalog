"""SIMBAD fetcher, offline catalog builder, atomic publisher, verifier, and comparator."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..science import (
    ArtifactRef,
    EvidenceAudit,
    LiteratureContribution,
    load_rules,
)
from ..storage import safe_paper_dirname
from .association import Groups, associate_papers
from .identity import (
    ParsedCoordinate,
    assign_slugs,
    choose_display_name,
    gaia_conflicts,
    separation_arcsec,
    star_identifier_keys,
    star_names,
)
from .inputs import LoadedPaper, load_papers
from .models import (
    CATALOG_FORMAT_VERSION,
    AppliedCorrectionDecision,
    AppliedIdentityDecision,
    CatalogCounts,
    CatalogError,
    CatalogManifest,
    CatalogSelection,
    IdentifierAssociation,
    IdentityLink,
    PaperEntry,
    PaperIndex,
    ReviewQueue,
    SimbadQuery,
    SkyPosition,
    StarEntry,
    StarIndex,
    StarProvenance,
    StarRecord,
    StarSource,
    atomic_write_bytes,
    canonical_sha256,
    json_bytes,
    parse_source_node,
)
from .review import ReviewEngine, apply_corrections_in_memory
from .simbad import (
    SIMBAD_COORDINATE_RADIUS_ARCSEC,
    AstroquerySimbadClient,
    SimbadCache,
    SimbadClient,
    SimbadResolution,
    build_published_simbad,
    compact_simbad_summary,
    coordinate_queries_for,
    identifier_queries_for,
    identifier_query_inputs,
    query_key,
    resolve_simbad,
)
from .units import StandardizedPaper, standardize_paper, standardize_value

_VALUE_ANNOTATIONS = frozenset(
    {"attribution", "attribution_reason", "standard", "correction"}
)


def _software_version() -> str:
    try:
        return version("hvs-catalog")
    except PackageNotFoundError:
        return "1.0.0"


def _artifact(path: str, raw: bytes) -> ArtifactRef:
    return ArtifactRef(path=path, sha256=hashlib.sha256(raw).hexdigest())


def _paper_incomplete_summary(paper: LoadedPaper) -> dict[str, Any] | None:
    run = paper.run
    result: dict[str, Any] = {}
    if run.completion != "complete":
        result["result_status"] = run.completion
    if run.roster.status != "complete":
        result["roster_status"] = run.roster.status
    if run.roster.issues:
        result["roster_issues"] = run.roster.issues
    if run.roster.rejected:
        result["roster_rejected"] = run.roster.rejected
    records: dict[str, Any] = {}
    for star_diag in run.stars:
        entry: dict[str, Any] = {}
        if star_diag.status != "complete":
            entry["status"] = star_diag.status
        if star_diag.issues:
            entry["issues"] = star_diag.issues
        if star_diag.rejected:
            entry["rejected"] = star_diag.rejected
        if entry:
            records[f"/stars/{star_diag.result_index}"] = entry
    if records:
        result["records"] = records
    return result or None


def _prepare_groups(
    selection: CatalogSelection,
    *,
    review_dir: Path | None = None,
    simbad_cache: SimbadCache | None = None,
) -> tuple[
    dict[str, LoadedPaper],
    ReviewEngine,
    dict[str, StandardizedPaper],
    Groups,
]:
    papers = {p.key: p for p in load_papers(selection)}
    review = ReviewEngine(review_dir, papers, simbad_cache)
    standardized = {
        key: standardize_paper(key, contrib)
        for key, contrib in review.effective.items()
    }
    groups = associate_papers(
        papers,
        standardized,
        effective_contributions=review.effective,
        coordinate_matching_disabled=review.coordinate_matching_disabled,
        excluded_nodes=review.excluded_objects,
        separations=review.separation_pairs(),
    )
    review.apply_merges(groups)
    return papers, review, standardized, groups


def _group_coords(
    groups: Groups, members: Sequence[str]
) -> dict[str, ParsedCoordinate]:
    return {
        node: coord
        for node in members
        if (coord := groups.nodes[node].coordinate) is not None
    }


def fetch_simbad(
    selection: CatalogSelection,
    cache_dir: Path,
    *,
    review_dir: Path | None = None,
    client: SimbadClient | None = None,
    dry_run: bool = False,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Preview (`dry_run=True`) or explicitly fetch SIMBAD responses into a version-scoped cache.

    Implements on-demand coordinate fallback: once a group's identifier queries yield
    a unique unambiguous match (or conflict/error), coordinate queries for that group
    are skipped.
    """
    cache = SimbadCache(cache_dir)
    _, _, _, groups = _prepare_groups(
        selection, review_dir=review_dir, simbad_cache=cache
    )
    all_groups = groups.groups()

    if dry_run:
        ident_keys: dict[str, SimbadQuery] = {}
        coord_keys: dict[str, SimbadQuery] = {}
        for members in all_groups:
            star_nodes = groups.star_nodes(members)
            coords = _group_coords(groups, members)
            for q in identifier_queries_for(star_nodes):
                ident_keys[query_key(q)] = q
            for q in coordinate_queries_for(coords):
                coord_keys[query_key(q)] = q
        all_keys = {**ident_keys, **coord_keys}
        cached_ok = 0
        cached_failed = 0
        missing = 0
        for q in all_keys.values():
            found = cache.read(q)
            if found is None:
                missing += 1
            elif found[0].error is not None:
                cached_failed += 1
            else:
                cached_ok += 1
        return {
            "dry_run": True,
            "groups": len(all_groups),
            "identifier_queries": len(ident_keys),
            "potential_coordinate_queries": len(coord_keys),
            "cached_ok": cached_ok,
            "cached_failed": cached_failed,
            "to_fetch_max": cached_failed if retry_failed else missing,
        }

    active_client = client if client is not None else AstroquerySimbadClient()
    fetched = 0
    reused = 0
    retried = 0
    failed = 0
    skipped_coord_queries = 0
    processed_keys: set[str] = set()

    def query_and_cache(q: SimbadQuery) -> Any:
        new_resp = active_client.query(q)
        if new_resp.query != q:
            raise CatalogError("SIMBAD client returned a response for another query.")
        cache.write(new_resp)
        return new_resp

    def ensure_query(q: SimbadQuery) -> tuple[Any | None, bool]:
        nonlocal fetched, reused, retried, failed
        q_key = query_key(q)
        found = cache.read(q)
        if found is not None:
            resp = found[0]
            if resp.error is None or not retry_failed or q_key in processed_keys:
                if q_key not in processed_keys:
                    reused += 1
                    processed_keys.add(q_key)
                return resp, False
            # Explicit retry of a previously failed cached response.
            new_resp = query_and_cache(q)
            processed_keys.add(q_key)
            retried += 1
            if new_resp.error is not None:
                failed += 1
            return new_resp, True

        if retry_failed:
            # --retry-failed only retries cached entries that recorded error != null.
            return None, False

        new_resp = query_and_cache(q)
        processed_keys.add(q_key)
        fetched += 1
        if new_resp.error is not None:
            failed += 1
        return new_resp, True

    for members in all_groups:
        star_nodes = groups.star_nodes(members)
        coords = _group_coords(groups, members)
        ident_queries = identifier_queries_for(star_nodes)
        coord_queries = coordinate_queries_for(coords)

        matched_ids: set[str] = set()
        ident_error = False
        for q in ident_queries:
            resp, _ = ensure_query(q)
            if resp is None:
                continue
            if resp.error is not None:
                ident_error = True
            else:
                for cand in resp.candidates:
                    matched_ids.add(cand.main_id)

        # On-demand coordinate fallback: skip coordinates whenever identifiers matched or errored.
        if matched_ids or ident_error:
            skipped_coord_queries += len(coord_queries)
            continue

        for q in coord_queries:
            ensure_query(q)

    return {
        "dry_run": False,
        "groups": len(all_groups),
        "fetched": fetched,
        "reused": reused,
        "retried": retried,
        "failed": failed,
        "skipped_coordinate_queries": skipped_coord_queries,
    }


def _collect_star_warnings(
    members: Sequence[str],
    edges: Sequence[IdentityLink],
    simbad_res: SimbadResolution,
    papers: Mapping[str, LoadedPaper],
    star_nodes: Sequence[tuple[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    coord_warning = "Association based on coordinates only; no epoch propagation."
    for w in simbad_res.warnings:
        warnings.append(coord_warning if "coordinates only" in w else w)

    if gaia_conflicts([name for _, star in star_nodes for name in star_names(star)]):
        warnings.append("Reported identifiers contain a Gaia release conflict.")

    if any(e.accepted and e.method == "coordinates" for e in edges):
        warnings.append(coord_warning)
        for e in edges:
            if e.accepted and e.method == "coordinates":
                interps = e.details.get("coordinate_interpretations", {})
                for side in ("left", "right"):
                    if interps.get(side, {}).get("frame_assumed"):
                        warnings.append(
                            "Coordinate reference frame was not reported; "
                            "ICRS was assumed for matching."
                        )

    if any(not e.accepted for e in edges):
        warnings.append("An identity association was rejected; inspect provenance.")

    if simbad_res.status in {"failed", "ambiguous", "conflict"}:
        warnings.append(f"SIMBAD enrichment is {simbad_res.status}.")

    for node in members:
        paper_key, idx_str = node.split("#/stars/", 1)
        idx = int(idx_str)
        paper = papers[paper_key]
        star_diag = paper.run.stars[idx]
        if star_diag.status != "complete":
            warnings.append(
                f"{node}: extraction is {star_diag.status}; "
                "missing values are not evidence of absence in the paper."
            )
        if star_diag.issues or star_diag.rejected:
            warnings.append(
                f"{node}: retained extraction diagnostics are recorded in papers/index.json."
            )
        prefix = f"/stars/{idx}/"
        for mismatch in paper.audit.quote_mismatches:
            if (
                mismatch.reason == "whitespace_difference"
                or not mismatch.result_path.startswith(prefix)
            ):
                continue
            warnings.append(
                f"{paper_key}#{mismatch.result_path}: quote audit {mismatch.reason} "
                f"at {mismatch.location}; check the paper evidence."
            )
    return list(dict.fromkeys(warnings))


def _collapse_associations(
    edges: Sequence[IdentityLink],
) -> list[IdentifierAssociation | IdentityLink]:
    by_ident: dict[str, set[str]] = {}
    other_links: dict[str, IdentityLink] = {}
    for edge in edges:
        if edge.left == edge.right:
            continue
        if edge.method == "identifier" and edge.accepted:
            ident = edge.details["identifier"]
            by_ident.setdefault(ident, set()).update((edge.left, edge.right))
            continue
        link_id = canonical_sha256(edge.model_dump(mode="json", exclude_none=True))
        other_links[link_id] = edge

    collapsed: list[IdentifierAssociation | IdentityLink] = [
        IdentifierAssociation(identifier=ident, nodes=sorted(nodes))
        for ident, nodes in sorted(by_ident.items())
    ]
    collapsed.extend(other_links.values())
    return collapsed


def _check_output_paths(
    selection: CatalogSelection, output: Path, queue_path: Path
) -> None:
    out = output.resolve()
    results_root = Path(selection.results_root).resolve()
    if (
        out == results_root
        or results_root in out.parents
        or out in results_root.parents
    ):
        raise CatalogError("Publish the catalog outside the input results workspace.")
    q_resolved = queue_path.resolve()
    if q_resolved == out or out in q_resolved.parents:
        raise CatalogError("Write the review queue outside the catalog directory.")


def _publish_atomic(
    output: Path,
    files: Mapping[str, bytes],
    *,
    hook: Callable[[str, Path], None] | None = None,
) -> None:
    raw_output = Path(output)
    if raw_output.is_symlink():
        raise CatalogError(
            f"Symbolic link is forbidden for catalog output: {raw_output}"
        )
    target = raw_output.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f".{target.name}.lock"
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        if target.exists():
            raise CatalogError(
                f"Catalog destination already exists; choose a new directory: {target}"
            )
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}-", dir=target.parent))
        try:
            for rel_path, raw in files.items():
                dest = staging / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            verify_catalog(staging)
            if hook is not None:
                hook("before_publish", staging)
            os.replace(staging, target)
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


def build_catalog(
    selection: CatalogSelection,
    output: Path,
    *,
    data_version: str,
    simbad_cache: Path | None = None,
    review_dir: Path | None = None,
    queue_path: Path | None = None,
    release: bool = False,
    hook: Callable[[str, Path], None] | None = None,
) -> tuple[CatalogManifest, ReviewQueue]:
    """Offline one-way linear catalog build, queue export, atomic publish, and verify."""
    if not data_version or not data_version.strip():
        raise CatalogError("data_version must be a non-empty string.")
    out_path = Path(output)
    q_path = (
        Path(queue_path)
        if queue_path is not None
        else out_path.with_name(f"{out_path.name}.queue.json")
    )
    _check_output_paths(selection, out_path, q_path)

    cache = SimbadCache(simbad_cache)
    papers, review, standardized, groups = _prepare_groups(
        selection, review_dir=review_dir, simbad_cache=cache
    )

    # Step 3: Per-group SIMBAD resolution & display name election (no SIMBAD back-merge).
    provisional: list[
        tuple[list[str], str, list[str], SimbadResolution, list[tuple[str, Any]]]
    ] = []
    for members in groups.groups():
        star_nodes = groups.star_nodes(members)
        if not star_nodes:
            continue
        coords = _group_coords(groups, members)
        simbad_res = resolve_simbad(star_nodes, coords, cache)
        simbad_res = review.apply_simbad_decision(members, star_nodes, simbad_res)
        name_dec = review.name_decision_for(members)
        disp = (
            name_dec.display_name
            if name_dec and name_dec.display_name
            else choose_display_name(star_nodes)
        )
        aliases = list(name_dec.aliases) if name_dec else []
        provisional.append((members, disp, aliases, simbad_res, star_nodes))

    # Assign deterministic slugs across all stars, then sort index by slug.
    slugs = assign_slugs([(disp, members) for members, disp, _, _, _ in provisional])
    files: dict[str, bytes] = {}
    star_entries: list[StarEntry] = []
    built_for_queue: list[tuple[StarRecord, list[str], SimbadResolution]] = []
    total_values = 0

    paired = sorted(zip(slugs, provisional, strict=True), key=lambda item: item[0])
    for slug, (members, disp, aliases, simbad_res, star_nodes) in paired:
        sources: dict[str, StarSource] = {}
        identifiers: list[dict[str, Any]] = []
        contrib_types: list[dict[str, Any]] = []
        quantities_map: dict[str, list[dict[str, Any]]] = {}

        for node, star in star_nodes:
            paper_key, idx = parse_source_node(node)
            paper = papers[paper_key]
            if paper_key not in sources:
                sources[paper_key] = StarSource(
                    title=paper.contribution.metadata.title,
                    authors=list(paper.contribution.metadata.authors),
                    pdf_url=paper.pdf_url,
                    records=[f"/stars/{idx}"],
                )
            else:
                sources[paper_key].records.append(f"/stars/{idx}")
            contrib_types.append(
                {
                    **star.contribution_type.model_dump(mode="json", exclude_none=True),
                    "source": paper_key,
                }
            )
            for kind, qty_name, item in review.star_items(
                paper_key, idx, standardized[paper_key]
            ):
                if kind == "identifier":
                    identifiers.append(item)
                else:
                    assert qty_name is not None
                    quantities_map.setdefault(qty_name, []).append(item)
                    total_values += 1

        member_set = set(members)
        edges = [
            e for e in groups.edges if e.left in member_set or e.right in member_set
        ]
        published_simbad = build_published_simbad(simbad_res)
        simbad_summary = compact_simbad_summary(published_simbad)
        provenance = StarProvenance(
            format_version=CATALOG_FORMAT_VERSION,
            data_version=data_version,
            slug=slug,
            associations=_collapse_associations(edges),
            review_decisions=review.decisions_for(members),
            simbad=published_simbad,
        )
        prov_path = f"provenance/{slug}_provenance.json"
        prov_bytes = json_bytes(provenance)
        files[prov_path] = prov_bytes

        warnings = _collect_star_warnings(
            members, edges, simbad_res, papers, star_nodes
        )
        star_record = StarRecord(
            format_version=CATALOG_FORMAT_VERSION,
            data_version=data_version,
            slug=slug,
            display_name=disp,
            aliases=aliases,
            sources=sources,
            identifiers=identifiers,  # type: ignore[arg-type]
            contribution_types=contrib_types,  # type: ignore[arg-type]
            quantities=[
                {"quantity": q, "values": vals}
                for q, vals in quantities_map.items()  # type: ignore[misc]
            ],
            simbad=simbad_summary,
            provenance=_artifact(prov_path, prov_bytes),
            warnings=warnings,
        )
        star_path = f"stars/{slug}.json"
        star_bytes = json_bytes(star_record)
        files[star_path] = star_bytes
        star_entries.append(
            StarEntry(
                slug=slug,
                display_name=disp,
                file=_artifact(star_path, star_bytes),
            )
        )
        built_for_queue.append((star_record, members, simbad_res))

    # Build papers/index.json and copy exact paper science + rebound audit JSONs.
    paper_entries: dict[str, PaperEntry] = {}
    for paper_key, paper in sorted(papers.items()):
        safe_id = safe_paper_dirname(paper.arxiv_id)
        safe_key = paper_key.replace("/", "_")
        science_path = f"papers/{safe_id}/{safe_key}__literature_contribution.json"
        audit_path = f"papers/{safe_id}/{safe_key}__evidence_audit.json"
        science_ref = _artifact(science_path, paper.science_bytes)
        rebound_audit = paper.audit.model_dump(mode="json", exclude_none=True)
        rebound_audit["metadata"]["result_ref"] = science_ref.model_dump(mode="json")
        audit_raw = json_bytes(rebound_audit)
        files[science_path] = paper.science_bytes
        files[audit_path] = audit_raw
        paper_entries[paper_key] = PaperEntry(
            science=science_ref,
            audit=_artifact(audit_path, audit_raw),
            original_audit_sha256=paper.audit_sha256,
            pdf_url=paper.pdf_url,
            pdf_sha256=paper.pdf_sha256,
            pdf_origin=paper.run.pdf.origin,
            incomplete=_paper_incomplete_summary(paper),
            excluded_objects=[
                review.excluded_objects[node]
                for i in range(len(paper.contribution.stars))
                if (node := f"{paper_key}#/stars/{i}") in review.excluded_objects
            ],
        )

    papers_index = PaperIndex(papers=paper_entries)
    stars_index = StarIndex(stars=star_entries)
    files["papers/index.json"] = json_bytes(papers_index)
    files["stars/index.json"] = json_bytes(stars_index)

    input_fingerprint = canonical_sha256(
        {
            "papers": {
                k: {
                    "run_sha256": p.run_sha256,
                    "science_sha256": p.science_sha256,
                    "audit_sha256": p.audit_sha256,
                    "pdf_sha256": p.pdf_sha256,
                }
                for k, p in sorted(papers.items())
            },
            "review": review.fingerprint,
        }
    )
    simbad_fingerprint = canonical_sha256(
        {"responses": dict(sorted(cache.used.items()))}
    )

    manifest = CatalogManifest(
        format_version=CATALOG_FORMAT_VERSION,
        data_version=data_version,
        software_version=_software_version(),
        rules=load_rules().fingerprint,
        counts=CatalogCounts(
            papers=len(papers),
            stars=len(star_entries),
            source_records=len(groups.nodes),
            values=total_values,
        ),
        input_fingerprint=input_fingerprint,
        simbad_fingerprint=simbad_fingerprint,
        papers=_artifact("papers/index.json", files["papers/index.json"]),
        stars=_artifact("stars/index.json", files["stars/index.json"]),
    )
    files["manifest.json"] = json_bytes(manifest)

    # Write review queue atomically beside output (never inside output).
    queue = review.build_queue(groups, built_for_queue, standardized)
    atomic_write_bytes(q_path, json_bytes(queue))

    if release and queue.counts.pending > 0:
        raise CatalogError(
            f"Release blocked: {queue.counts.pending} pending review item(s) remain in {q_path.name}."
        )

    _publish_atomic(out_path, files, hook=hook)
    return verify_catalog(out_path), queue


# --- Full Offline Verification ---


def _reject_symlinks_tree(root: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise CatalogError(f"Catalog root is missing or is a symbolic link: {root}")
    for cur_root, dirs, filenames in os.walk(root, followlinks=False):
        base = Path(cur_root)
        for name in (*dirs, *filenames):
            if (base / name).is_symlink():
                raise CatalogError(
                    f"Symbolic link is forbidden inside catalog: {base / name}"
                )


def _read_checked(root: Path, ref: ArtifactRef) -> bytes:
    if "/" in ref.path and (ref.path.startswith("/") or ".." in Path(ref.path).parts):
        raise CatalogError(f"Unsafe catalog relative path: {ref.path!r}")
    target = (root / ref.path).resolve()
    if root not in target.parents or not target.is_file():
        raise CatalogError(f"Missing or escaping catalog file: {ref.path}")
    raw = target.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref.sha256:
        raise CatalogError(f"SHA-256 mismatch for catalog file: {ref.path}")
    return raw


def _expand_local_refs(
    value: Any, doc: Mapping[str, Any], stack: tuple[str, ...] = ()
) -> Any:
    if isinstance(value, list):
        return [_expand_local_refs(item, doc, stack) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"$ref"}:
        ref = value["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/simbad/") or ref in stack:
            raise CatalogError(f"Invalid or cyclic provenance $ref: {ref!r}")
        cur: Any = doc
        try:
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                cur = cur[int(part)] if isinstance(cur, list) else cur[part]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise CatalogError(f"Dangling provenance $ref: {ref}") from exc
        return _expand_local_refs(cur, doc, (*stack, ref))
    return {k: _expand_local_refs(v, doc, stack) for k, v in value.items()}


def _read_verified_catalog(
    root: Path,
) -> tuple[
    CatalogManifest,
    PaperIndex,
    StarIndex,
    dict[str, LiteratureContribution],
    dict[str, StarRecord],
    dict[str, StarProvenance],
]:
    resolved = Path(root).resolve()
    _reject_symlinks_tree(resolved)

    manifest_path = resolved / "manifest.json"
    if not manifest_path.is_file():
        raise CatalogError(f"Missing manifest.json in {resolved}")
    try:
        manifest = CatalogManifest.model_validate_json(manifest_path.read_bytes())
        paper_index = PaperIndex.model_validate_json(
            _read_checked(resolved, manifest.papers)
        )
        star_index = StarIndex.model_validate_json(
            _read_checked(resolved, manifest.stars)
        )
    except ValidationError as exc:
        raise CatalogError(f"Invalid catalog manifest or index: {exc}") from exc

    expected_files: set[str] = {
        "manifest.json",
        manifest.papers.path,
        manifest.stars.path,
    }

    papers: dict[str, LiteratureContribution] = {}
    for paper_key, entry in paper_index.papers.items():
        try:
            science = LiteratureContribution.model_validate_json(
                _read_checked(resolved, entry.science)
            )
            audit = EvidenceAudit.model_validate_json(
                _read_checked(resolved, entry.audit)
            )
        except ValidationError as exc:
            raise CatalogError(f"Invalid published paper {paper_key}: {exc}") from exc
        if paper_key != f"{science.metadata.arxiv_id}{science.metadata.version}":
            raise CatalogError(
                f"Manifest paper key disagrees with metadata: {paper_key}"
            )
        if audit.metadata.result_ref != entry.science:
            raise CatalogError(
                f"Audit result_ref disagrees with paper science ref: {paper_key}"
            )
        papers[paper_key] = science
        expected_files.update((entry.science.path, entry.audit.path))

    stars: dict[str, StarRecord] = {}
    provenances: dict[str, StarProvenance] = {}
    seen_slugs: set[str] = set()
    for star_entry in star_index.stars:
        if star_entry.slug in seen_slugs:
            raise CatalogError(f"Duplicate slug in stars/index.json: {star_entry.slug}")
        seen_slugs.add(star_entry.slug)
        if star_entry.file.path != f"stars/{star_entry.slug}.json":
            raise CatalogError(f"Unexpected star file path: {star_entry.file.path}")
        try:
            star = StarRecord.model_validate_json(
                _read_checked(resolved, star_entry.file)
            )
        except ValidationError as exc:
            raise CatalogError(f"Invalid star record {star_entry.slug}: {exc}") from exc
        if (
            star.slug != star_entry.slug
            or star.display_name != star_entry.display_name
            or star.data_version != manifest.data_version
        ):
            raise CatalogError(
                f"Star index disagrees with star file: {star_entry.slug}"
            )
        if star.provenance.path != f"provenance/{star.slug}_provenance.json":
            raise CatalogError(f"Unexpected provenance path for {star.slug}")
        prov_bytes = _read_checked(resolved, star.provenance)
        try:
            prov = StarProvenance.model_validate_json(prov_bytes)
        except ValidationError as exc:
            raise CatalogError(f"Invalid provenance for {star.slug}: {exc}") from exc
        if prov.slug != star.slug or prov.data_version != manifest.data_version:
            raise CatalogError(f"Provenance metadata disagrees with star: {star.slug}")
        _expand_local_refs(json.loads(prov_bytes), json.loads(prov_bytes))
        if star.simbad != compact_simbad_summary(prov.simbad):
            raise CatalogError(
                f"Star SIMBAD summary disagrees with provenance: {star.slug}"
            )
        stars[star.slug] = star
        provenances[star.slug] = prov
        expected_files.update((star_entry.file.path, star.provenance.path))

    actual_files = {
        p.relative_to(resolved).as_posix() for p in resolved.rglob("*") if p.is_file()
    }
    if actual_files != expected_files:
        missing = sorted(expected_files - actual_files)
        extra = sorted(actual_files - expected_files)
        raise CatalogError(
            f"Catalog file set mismatch (missing={missing[:5]}, unexpected={extra[:5]})."
        )

    return manifest, paper_index, star_index, papers, stars, provenances


def _verify_star_provenance(
    star: StarRecord,
    prov: StarProvenance,
    paper_index: PaperIndex,
    effective: Mapping[str, LiteratureContribution],
) -> None:
    local_nodes = {
        f"{paper_key}#{rec}"
        for paper_key, src in star.sources.items()
        for rec in src.records
    }
    decisions_by_id = {d.id: d for d in prov.review_decisions}

    # Verify SIMBAD identifier inputs against effective source records.
    for q in prov.simbad.queries:
        for binding in q.get("identifier_inputs", []):
            node = binding["source_record"]
            if node not in local_nodes:
                raise CatalogError(
                    f"SIMBAD identifier input {node} is outside star {star.slug}."
                )
            pkey, idx_str = node.split("#/stars/", 1)
            expected_inputs = identifier_query_inputs(
                [(node, effective[pkey].stars[int(idx_str)])]
            ).get(q["query"].get("identifier"), [])
            if binding not in expected_inputs:
                raise CatalogError(
                    f"SIMBAD identifier input differs from source evidence in {star.slug}."
                )

    # Verify review decisions bound to this star.
    for dec in prov.review_decisions:
        if isinstance(dec, AppliedCorrectionDecision):
            continue
        for pkey, digest in dec.papers.items():
            if (
                pkey not in paper_index.papers
                or paper_index.papers[pkey].science.sha256 != digest
            ):
                raise CatalogError(
                    f"Stale review paper binding in {star.slug}: {dec.id}"
                )
        target = {n for g in dec.groups for n in g}
        if not (local_nodes & target):
            raise CatalogError(
                f"Unrelated review decision attached to {star.slug}: {dec.id}"
            )
        if dec.type == "merge" and not (target <= local_nodes):
            raise CatalogError(
                f"Applied merge missing members in {star.slug}: {dec.id}"
            )
        if dec.type in {"name", "simbad"} and target != local_nodes:
            raise CatalogError(
                f"Single-group decision group mismatch in {star.slug}: {dec.id}"
            )
        if dec.type == "name" and (
            star.display_name != dec.display_name or star.aliases != dec.aliases
        ):
            raise CatalogError(f"Star display_name/aliases disagree with {dec.id}")
        if (
            dec.type == "separate"
            and sum(bool(set(g) & local_nodes) for g in dec.groups) > 1
        ):
            raise CatalogError(f"Star {star.slug} violates separation {dec.id}")

    if star.aliases and not any(
        isinstance(d, AppliedIdentityDecision) and d.type == "name"
        for d in prov.review_decisions
    ):
        raise CatalogError(f"Star {star.slug} carries aliases without a name decision.")

    if star.simbad.method == "review":
        assert star.simbad.selected is not None
        approved = [
            d
            for d in prov.review_decisions
            if isinstance(d, AppliedIdentityDecision)
            and d.type == "simbad"
            and d.action == "approve"
            and d.main_id == star.simbad.selected.main_id
        ]
        if len(approved) != 1:
            raise CatalogError(
                f"Reviewed SIMBAD selection lacks decision in {star.slug}."
            )

    # Verify association edges.
    for assoc in prov.associations:
        if isinstance(assoc, IdentifierAssociation):
            for node in assoc.nodes:
                pkey, idx_str = node.split("#/stars/", 1)
                if assoc.identifier not in star_identifier_keys(
                    effective[pkey].stars[int(idx_str)]
                ):
                    raise CatalogError(
                        f"Identifier association {assoc.identifier} unsupported in {star.slug}."
                    )
        else:
            if assoc.method == "review":
                dec_id = assoc.details.get("decision_id")
                dec = decisions_by_id.get(dec_id) if isinstance(dec_id, str) else None
                if (
                    not isinstance(dec, AppliedIdentityDecision)
                    or dec.type != "merge"
                    or assoc.details.get("reason") != dec.reason
                ):
                    raise CatalogError(
                        f"Review merge edge lacks matching decision in {star.slug}."
                    )

    # Verify SIMBAD coordinate bindings.
    if prov.simbad.status == "matched" and prov.simbad.method == "coordinates":
        assert prov.simbad.selected is not None
        if not prov.simbad.bindings:
            raise CatalogError(
                f"Coordinate SIMBAD match lacks bindings in {star.slug}."
            )
        for binding in prov.simbad.bindings:
            details = binding["details"]
            left_pos = SkyPosition.model_validate(
                {k: v for k, v in details["left_position"].items() if k != "evidence"}
            )
            right_pos = SkyPosition.model_validate(details["right_position"])
            if (
                details["threshold_arcsec"] != SIMBAD_COORDINATE_RADIUS_ARCSEC
                or details["epoch_propagation"] is not False
                or abs(
                    separation_arcsec(left_pos, right_pos)
                    - details["separation_arcsec"]
                )
                > 1e-7
                or details["separation_arcsec"] > SIMBAD_COORDINATE_RADIUS_ARCSEC + 1e-9
            ):
                raise CatalogError(
                    f"Inconsistent SIMBAD coordinate binding in {star.slug}."
                )


def verify_catalog(catalog_dir: Path) -> CatalogManifest:
    """Offline integrity, scientific invariance, standard-unit, and provenance verifier."""
    manifest, paper_index, star_index, papers, stars, provenances = (
        _read_verified_catalog(catalog_dir)
    )

    # Collect & verify all applied corrections across all stars.
    corrections_by_id: dict[str, AppliedCorrectionDecision] = {}
    corrections_by_path: dict[tuple[str, str], AppliedCorrectionDecision] = {}
    for slug, star in stars.items():
        local_nodes = {
            f"{pkey}#{rec}" for pkey, src in star.sources.items() for rec in src.records
        }
        for dec in provenances[slug].review_decisions:
            if not isinstance(dec, AppliedCorrectionDecision):
                continue
            parts = dec.path.strip("/").split("/")
            node = f"{dec.paper}#/stars/{parts[1]}"
            if node not in local_nodes:
                raise CatalogError(
                    f"Correction {dec.id} attached to wrong star {slug}."
                )
            if dec.paper not in paper_index.papers:
                raise CatalogError(
                    f"Correction {dec.id} references unknown paper {dec.paper}."
                )
            p_entry = paper_index.papers[dec.paper]
            if (dec.science_sha256, dec.pdf_sha256) != (
                p_entry.science.sha256,
                p_entry.pdf_sha256,
            ):
                raise CatalogError(f"Correction {dec.id} has stale paper/PDF bindings.")
            if dec.id in corrections_by_id and corrections_by_id[dec.id] != dec:
                raise CatalogError(f"Conflicting provenance for correction {dec.id}.")
            corrections_by_id[dec.id] = dec
            corrections_by_path[(dec.paper, dec.path)] = dec

    effective, _ = apply_corrections_in_memory(papers, list(corrections_by_id.values()))

    # Verify star ordering, source coverage, exact scientific values, standard units, provenance.
    slugs_list = [e.slug for e in star_index.stars]
    if slugs_list != sorted(slugs_list):
        raise CatalogError("stars/index.json must be sorted by slug.")

    covered_nodes: set[str] = set()
    total_values = 0

    for star_entry in star_index.stars:
        star = stars[star_entry.slug]
        prov = provenances[star_entry.slug]
        _verify_star_provenance(star, prov, paper_index, effective)

        expected_identifiers: list[dict[str, Any]] = []
        expected_types: list[dict[str, Any]] = []
        expected_quantities: dict[str, list[dict[str, Any]]] = {}

        for pkey, src in star.sources.items():
            if pkey not in papers:
                raise CatalogError(f"Star {star.slug} references unknown paper {pkey}.")
            meta = papers[pkey].metadata
            p_entry = paper_index.papers[pkey]
            if (src.title, src.authors, src.pdf_url) != (
                meta.title,
                list(meta.authors),
                p_entry.pdf_url,
            ):
                raise CatalogError(
                    f"Embedded source metadata differs from paper {pkey} in {star.slug}."
                )
            for rec in src.records:
                if not rec.startswith("/stars/"):
                    raise CatalogError(
                        f"Invalid source record pointer {rec!r} in {star.slug}."
                    )
                idx = int(rec.removeprefix("/stars/"))
                node = f"{pkey}#/stars/{idx}"
                if node in covered_nodes or idx >= len(papers[pkey].stars):
                    raise CatalogError(f"Duplicate or out-of-range source node: {node}")
                covered_nodes.add(node)

                raw_star = papers[pkey].stars[idx]
                expected_types.append(
                    {
                        **raw_star.contribution_type.model_dump(
                            mode="json", exclude_none=True
                        ),
                        "source": pkey,
                    }
                )
                for i_idx, ident in enumerate(raw_star.identifiers):
                    path = f"/stars/{idx}/identifiers/{i_idx}"
                    corr = corrections_by_path.get((pkey, path))
                    if corr is None:
                        item = ident.model_dump(mode="json", exclude_none=True)
                    else:
                        assert corr.replacement is not None
                        item = dict(corr.replacement)
                        item["correction"] = {
                            "decision": corr.id,
                            "evidence": [
                                e.model_dump(mode="json") for e in corr.evidence
                            ],
                        }
                    item["source"] = pkey
                    expected_identifiers.append(item)

                for q_idx, qty in enumerate(raw_star.quantities):
                    for v_idx, val in enumerate(qty.values):
                        path = f"/stars/{idx}/quantities/{q_idx}/values/{v_idx}"
                        corr = corrections_by_path.get((pkey, path))
                        if corr is not None and corr.action == "withdraw":
                            continue
                        if corr is None:
                            item = val.model_dump(mode="json", exclude_none=True)
                        else:
                            assert corr.replacement is not None
                            item = dict(corr.replacement)
                            item["correction"] = {
                                "decision": corr.id,
                                "evidence": [
                                    e.model_dump(mode="json") for e in corr.evidence
                                ],
                            }
                        item["source"] = pkey
                        expected_quantities.setdefault(qty.quantity, []).append(item)

        actual_identifiers = [
            i.model_dump(mode="json", exclude_none=True) for i in star.identifiers
        ]
        actual_types = [
            c.model_dump(mode="json", exclude_none=True)
            for c in star.contribution_types
        ]
        actual_quantities = {
            q.quantity: [
                v.model_dump(
                    mode="json",
                    exclude_none=True,
                    exclude={"attribution", "attribution_reason", "standard"},
                )
                for v in q.values
            ]
            for q in star.quantities
        }
        if (
            actual_identifiers != expected_identifiers
            or actual_types != expected_types
            or actual_quantities != expected_quantities
        ):
            raise CatalogError(
                f"Scientific content or evidence altered in star {star.slug}."
            )

        # Independently recompute every value's standard derivation.
        for q in star.quantities:
            for val in q.values:
                total_values += 1
                expected_std, _ = standardize_value(q.quantity, val)
                if val.standard != expected_std:
                    raise CatalogError(
                        f"Standard-unit derivation mismatch in {star.slug} ({q.quantity})."
                    )

    expected_nodes = {
        f"{pkey}#/stars/{i}"
        for pkey, contrib in papers.items()
        for i in range(len(contrib.stars))
    }
    exclusion_ids: set[str] = set()
    decision_ids = {
        d.id for prov in provenances.values() for d in prov.review_decisions
    }
    for pkey, entry in paper_index.papers.items():
        for exclusion in entry.excluded_objects:
            paper, _ = parse_source_node(exclusion.node)
            if paper != pkey or exclusion.node not in expected_nodes:
                raise CatalogError(
                    f"Invalid or repeated excluded source object {exclusion.node}."
                )
            if exclusion.id in exclusion_ids or exclusion.id in decision_ids:
                raise CatalogError(
                    f"Conflicting decision ID for object exclusion {exclusion.id}."
                )
            if (exclusion.science_sha256, exclusion.pdf_sha256) != (
                entry.science.sha256,
                entry.pdf_sha256,
            ):
                raise CatalogError(
                    f"Stale paper/PDF binding on exclusion {exclusion.id}."
                )
            exclusion_ids.add(exclusion.id)
            expected_nodes.remove(exclusion.node)
    if covered_nodes != expected_nodes:
        raise CatalogError("Catalog lost or duplicated source star records.")

    expected_counts = CatalogCounts(
        papers=len(papers),
        stars=len(stars),
        source_records=len(expected_nodes),
        values=total_values,
    )
    if manifest.counts != expected_counts:
        raise CatalogError("Manifest counts disagree with verified catalog contents.")

    return manifest


# --- Source-Record-Based Catalog Comparison ---


def _star_members(star: StarRecord) -> frozenset[str]:
    return frozenset(
        f"{pkey}#{rec}" for pkey, src in star.sources.items() for rec in src.records
    )


def _content_counter(
    stars: Sequence[StarRecord], *, with_attribution: bool = False
) -> Counter[tuple[str, str, str, str | None]]:
    counts: Counter[tuple[str, str, str, str | None]] = Counter()
    for star in stars:
        for ident in star.identifiers:
            content = ident.model_dump(
                mode="json", exclude_none=True, exclude={"correction"}
            )
            counts[
                (ident.source, "identifier", json.dumps(content, sort_keys=True), None)
            ] += 1
        for qty in star.quantities:
            for val in qty.values:
                content = val.model_dump(
                    mode="json", exclude_none=True, exclude=_VALUE_ANNOTATIONS
                )
                attr = val.attribution if with_attribution else None
                counts[
                    (
                        val.source,
                        qty.quantity,
                        json.dumps(content, sort_keys=True),
                        attr,
                    )
                ] += 1
    return counts


def _simbad_sig(star: StarRecord) -> list[str | None]:
    return [
        star.simbad.status,
        star.simbad.method,
        star.simbad.selected.main_id if star.simbad.selected is not None else None,
    ]


def _diff_counters(
    old: Counter[tuple[str, str, str, str | None]],
    new: Counter[tuple[str, str, str, str | None]],
    *,
    limit: int = 20,
) -> dict[str, Any]:
    removed = old - new
    added = new - old
    changes_by_paper_quantity: Counter[str] = Counter()
    for key, cnt in removed.items():
        changes_by_paper_quantity[f"{key[0]} {key[1]} removed"] += cnt
    for key, cnt in added.items():
        changes_by_paper_quantity[f"{key[0]} {key[1]} added"] += cnt
    return {
        "removed": sum(removed.values()),
        "added": sum(added.values()),
        "by_paper_quantity": dict(sorted(changes_by_paper_quantity.items())),
        "removed_sample": [list(k) for k in sorted(removed.elements())][:limit],
        "added_sample": [list(k) for k in sorted(added.elements())][:limit],
    }


def _diff_attributions(
    old: Counter[tuple[str, str, str, str | None]],
    new: Counter[tuple[str, str, str, str | None]],
) -> dict[str, Any]:
    by_content: dict[tuple[str, str, str], dict[str, Counter[str | None]]] = {}
    for side, items in (("old", old), ("new", new)):
        for (paper, qty, payload, attr), cnt in items.items():
            bucket = by_content.setdefault(
                (paper, qty, payload), {"old": Counter(), "new": Counter()}
            )
            bucket[side][attr] += cnt
    changes: Counter[str] = Counter()
    for (paper, qty, _), sides in by_content.items():
        if sides["old"] and sides["new"] and sides["old"] != sides["new"]:
            rem = sides["old"] - sides["new"]
            add = sides["new"] - sides["old"]
            for a, b in zip(
                sorted(rem.elements(), key=str),
                sorted(add.elements(), key=str),
                strict=False,
            ):
                changes[f"{paper} {qty} {a}->{b}"] += 1
    return {
        "changed": sum(changes.values()),
        "by_paper_quantity": dict(sorted(changes.items())),
    }


def compare_catalogs(old_dir: Path, new_dir: Path) -> dict[str, Any]:
    """Compare two verified Released Catalogs strictly by source-record membership."""
    old_manifest, _, _, _, old_stars_map, _ = _read_verified_catalog(old_dir)
    new_manifest, _, _, _, new_stars_map, new_prov_map = _read_verified_catalog(new_dir)
    old_stars = list(old_stars_map.values())
    new_stars = list(new_stars_map.values())

    old_by_members = {_star_members(s): s for s in old_stars}
    new_by_members = {_star_members(s): s for s in new_stars}
    old_owner = {node: members for members in old_by_members for node in members}
    all_new_nodes = {node for members in new_by_members for node in members}

    regrouped = []
    for members, star in sorted(new_by_members.items(), key=lambda pair: pair[1].slug):
        if members in old_by_members:
            continue
        before = sorted({old_owner[n] for n in members if n in old_owner}, key=sorted)
        regrouped.append(
            {
                "new": [star.slug, star.display_name],
                "old": [
                    [old_by_members[m].slug, old_by_members[m].display_name]
                    for m in before
                ],
                "added_records": sorted(n for n in members if n not in old_owner),
            }
        )

    kept = [
        (old_by_members[m], new_by_members[m])
        for m in old_by_members
        if m in new_by_members
    ]
    correction_ids = {
        dec.id
        for prov in new_prov_map.values()
        for dec in prov.review_decisions
        if dec.type == "correct"
    }
    return {
        "counts": {
            "old": {
                "papers": old_manifest.counts.papers,
                "stars": old_manifest.counts.stars,
            },
            "new": {
                "papers": new_manifest.counts.papers,
                "stars": new_manifest.counts.stars,
            },
        },
        "unchanged_groups": len(kept),
        "regrouped": regrouped,
        "removed_records": sorted(
            n for members in old_by_members for n in members if n not in all_new_nodes
        ),
        "display_names": [
            [b.slug, a.display_name, b.display_name]
            for a, b in kept
            if a.display_name != b.display_name
        ],
        "simbad": [
            [b.slug, b.display_name, _simbad_sig(a), _simbad_sig(b)]
            for a, b in kept
            if _simbad_sig(a) != _simbad_sig(b)
        ],
        "content": _diff_counters(
            _content_counter(old_stars), _content_counter(new_stars)
        ),
        "attributions": _diff_attributions(
            _content_counter(old_stars, with_attribution=True),
            _content_counter(new_stars, with_attribution=True),
        ),
        "corrections": len(correction_ids),
    }
