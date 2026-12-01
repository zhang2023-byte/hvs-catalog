"""Four-file human review (`catalog-review/`), corrections, bind-review, and review queue."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from itertools import combinations, pairwise, product
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..science import LiteratureContribution, LiteratureIdentifier, LiteratureValue
from .association import Groups
from .identity import extract_coordinate, gaia_conflicts, normalized_name, star_names
from .inputs import LoadedPaper, load_papers
from .models import (
    AppliedCorrectionDecision,
    AppliedIdentityDecision,
    AttributionPaper,
    BoundObjectExclusion,
    CatalogError,
    CatalogSelection,
    CorrectionDecision,
    IdentityDecision,
    ObjectExclusion,
    PaperBinding,
    QueueCounts,
    QueueDiagnostics,
    ReviewAttributions,
    ReviewBindings,
    ReviewCorrections,
    ReviewIdentity,
    ReviewQueue,
    SimbadCandidate,
    SimbadQuery,
    SimbadResponse,
    StarRecord,
    UnstandardizedValue,
    atomic_write_bytes,
    canonical_sha256,
    format_compact_json,
    paper_of_node,
    parse_source_node,
    source_node_of_item,
)
from .simbad import (
    SIMBAD_AUTO_COORDINATE_ARCSEC,
    SimbadCache,
    SimbadResolution,
    queries_for_group,
    query_key,
)
from .units import StandardizedPaper, standardize_paper

REVIEW_FILES: dict[str, type] = {
    "bindings.json": ReviewBindings,
    "attributions.json": ReviewAttributions,
    "identity.json": ReviewIdentity,
    "corrections.json": ReviewCorrections,
}


@dataclass
class ReviewParts:
    """Loaded contents of the 4-file `catalog-review/` directory."""

    bindings: ReviewBindings | None = None
    attributions: ReviewAttributions | None = None
    identity: ReviewIdentity | None = None
    corrections: ReviewCorrections | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "bindings.json": self.bindings,
            "attributions.json": self.attributions,
            "identity.json": self.identity,
            "corrections.json": self.corrections,
        }


def load_review_dir(review_dir: Path | None) -> ReviewParts:
    """Load the 4-file review directory strictly rejecting unexpected JSON files."""
    if review_dir is None:
        return ReviewParts()
    root = Path(review_dir)
    if root.is_symlink() or not root.is_dir():
        raise CatalogError(
            "Review input must be a directory containing bindings.json, "
            "attributions.json, identity.json, and/or corrections.json."
        )
    json_files = {p.name for p in root.glob("*.json")}
    unexpected = json_files - set(REVIEW_FILES)
    if unexpected:
        raise CatalogError(
            "Unexpected review file(s): " + ", ".join(sorted(unexpected))
        )
    loaded: dict[str, Any] = {}
    for filename, model_cls in REVIEW_FILES.items():
        path = root / filename
        if not path.exists():
            loaded[filename] = None
            continue
        if path.is_symlink() or not path.is_file():
            raise CatalogError(f"Symbolic link is forbidden: {path}")
        try:
            loaded[filename] = model_cls.model_validate_json(path.read_bytes())
        except ValidationError as exc:
            raise CatalogError(f"Invalid review file {filename}: {exc}") from exc
    parts = ReviewParts(
        bindings=loaded["bindings.json"],
        attributions=loaded["attributions.json"],
        identity=loaded["identity.json"],
        corrections=loaded["corrections.json"],
    )
    if parts.identity is not None and parts.corrections is not None:
        id_ids = {d.id for d in parts.identity.decisions}
        corr_ids = {c.id for c in parts.corrections.corrections}
        corr_ids.update(e.id for e in parts.corrections.excluded_objects)
        overlap = sorted(id_ids & corr_ids)
        if overlap:
            raise CatalogError(
                f"Duplicate review decision id across identity.json and corrections.json: {overlap}"
            )
    return parts


def write_review_dir(review_dir: Path, parts: ReviewParts) -> None:
    """Atomically write all present review files in canonical one-record-per-line JSON."""
    root = Path(review_dir)
    if root.is_symlink():
        raise CatalogError(f"Symbolic link is forbidden: {root}")
    root.mkdir(parents=True, exist_ok=True)
    for filename, model in parts.as_dict().items():
        if model is None:
            continue
        target = root / filename
        raw_dict = model.model_dump(mode="json", exclude_none=True)
        # Drop default False/empty optional noise in human-edited files.
        _prune_review_defaults(filename, raw_dict)
        atomic_write_bytes(
            target, (format_compact_json(raw_dict) + "\n").encode("utf-8")
        )


def _prune_review_defaults(filename: str, payload: dict[str, Any]) -> None:
    if filename == "attributions.json":
        for paper in payload.get("papers", []):
            if not paper.get("exceptions"):
                paper.pop("exceptions", None)
    elif filename == "identity.json":
        for dec in payload.get("decisions", []):
            if not dec.get("aliases"):
                dec.pop("aliases", None)
            if not dec.get("unresolved"):
                dec.pop("unresolved", None)
            if not dec.get("responses"):
                dec.pop("responses", None)


def review_fingerprint(parts: ReviewParts) -> str:
    return canonical_sha256(
        {
            name: model.model_dump(mode="json", exclude_none=True)
            if model is not None
            else None
            for name, model in sorted(parts.as_dict().items())
        }
    )


def _split_approval(text: str) -> tuple[date, str]:
    approved_on_str, approved_by = text.split(" ", 1)
    return date.fromisoformat(approved_on_str), approved_by


def _at_path(document: Any, path: str) -> Any:
    current = document
    for part in path.strip("/").split("/"):
        current = current[int(part)] if isinstance(current, list) else current[part]
    return current


def _value_paths(contribution: LiteratureContribution) -> set[str]:
    return {
        f"/stars/{i}/quantities/{j}/values/{k}"
        for i, star in enumerate(contribution.stars)
        for j, qty in enumerate(star.quantities)
        for k in range(len(qty.values))
    }


def apply_corrections_in_memory(
    contributions: Mapping[str, LiteratureContribution],
    corrections: Sequence[AppliedCorrectionDecision],
) -> tuple[
    dict[str, LiteratureContribution],
    dict[tuple[str, int, int, int], tuple[int, int] | None],
]:
    """Apply validated corrections to a disposable in-memory scientific view.

    Also returns a mapping from `(paper_key, star_idx, orig_qty_idx, orig_val_idx)`
    to `(eff_qty_idx, eff_val_idx)` (or `None` if withdrawn) so Step-1 standardized
    values can be looked up accurately by original index.
    """
    raw = {
        key: contrib.model_dump(mode="json", exclude_none=True)
        for key, contrib in contributions.items()
    }
    result = deepcopy(raw)
    withdrawn_paths: set[tuple[str, str]] = set()
    withdrawals: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str]] = set()

    for decision in corrections:
        target = (decision.paper, decision.path)
        if target in seen:
            raise CatalogError(
                f"Conflicting corrections for {decision.paper}#{decision.path}."
            )
        seen.add(target)
        try:
            original = _at_path(raw[decision.paper], decision.path)
        except (KeyError, IndexError, TypeError) as exc:
            raise CatalogError(
                f"Correction path does not exist: {decision.id}"
            ) from exc
        if original != decision.original:
            raise CatalogError(
                f"Correction {decision.id} original disagrees with fixed extraction."
            )
        parent_path, idx_str = decision.path.rsplit("/", 1)
        idx = int(idx_str)
        if decision.action == "withdraw":
            withdrawn_paths.add(target)
            withdrawals.append((decision.paper, parent_path, idx))
        else:
            assert decision.replacement is not None
            parent = _at_path(result[decision.paper], parent_path)
            parent[idx] = deepcopy(decision.replacement)

    for paper_key, parent_path, idx in sorted(withdrawals, reverse=True):
        del _at_path(result[paper_key], parent_path)[idx]

    index_map: dict[tuple[str, int, int, int], tuple[int, int] | None] = {}
    for paper_key, contrib in contributions.items():
        for star_idx, star in enumerate(contrib.stars):
            eff_q = 0
            for orig_q, qty in enumerate(star.quantities):
                eff_v = 0
                kept_any = False
                for orig_v in range(len(qty.values)):
                    path = f"/stars/{star_idx}/quantities/{orig_q}/values/{orig_v}"
                    if (paper_key, path) in withdrawn_paths:
                        index_map[(paper_key, star_idx, orig_q, orig_v)] = None
                    else:
                        index_map[(paper_key, star_idx, orig_q, orig_v)] = (
                            eff_q,
                            eff_v,
                        )
                        eff_v += 1
                        kept_any = True
                if kept_any:
                    eff_q += 1

    for paper_dict in result.values():
        for star_dict in paper_dict["stars"]:
            star_dict["quantities"] = [
                q for q in star_dict["quantities"] if q["values"]
            ]

    effective = {
        key: LiteratureContribution.model_validate(payload)
        for key, payload in result.items()
    }
    return effective, index_map


def _review_queries(
    nodes: Sequence[str],
    effective: Mapping[str, LiteratureContribution],
    disabled: set[str],
    standardized: dict[str, StandardizedPaper],
) -> list[SimbadQuery]:
    star_nodes = []
    coords = {}
    for node in nodes:
        paper, index = parse_source_node(node)
        star = effective[paper].stars[index]
        star_nodes.append((node, star))
        if paper not in standardized:
            standardized[paper] = standardize_paper(paper, effective[paper])
        parsed = extract_coordinate(
            star,
            standardized[paper].values,
            star_index=index,
            allow_coordinate_matching=node not in disabled,
        )
        if parsed is not None:
            coords[node] = parsed
    return queries_for_group(star_nodes, coords)


class ReviewEngine:
    """Validates bindings/staleness, applies Step-0 corrections, and derives ReviewQueue."""

    def __init__(
        self,
        review_dir: Path | None,
        papers: Mapping[str, LoadedPaper],
        simbad_cache: SimbadCache | None = None,
    ) -> None:
        self.parts = load_review_dir(review_dir)
        self.fingerprint = review_fingerprint(self.parts)
        self.papers = papers
        self.simbad_cache = simbad_cache or SimbadCache(None)
        self.bindings: dict[str, PaperBinding] = (
            {p.paper: p for p in self.parts.bindings.papers}
            if self.parts.bindings is not None
            else {}
        )
        self.excluded_objects: dict[str, BoundObjectExclusion] = {}
        self.valid_identity: list[AppliedIdentityDecision] = []
        self.coordinate_matching_disabled: set[str] = set()
        self.valid_corrections: list[AppliedCorrectionDecision] = []
        self.corrections_by_path: dict[tuple[str, str], AppliedCorrectionDecision] = {}
        self.attributions: dict[str, dict[str, Any]] = {}
        self.invalid: list[dict[str, Any]] = []
        self.applied: dict[
            str, AppliedIdentityDecision | AppliedCorrectionDecision
        ] = {}
        self._simbad_responses: dict[str, tuple[SimbadResponse, str]] = {}

        all_nodes = {
            f"{paper_key}#/stars/{i}"
            for paper_key, paper in papers.items()
            for i in range(len(paper.contribution.stars))
        }

        # 1. Validate & expand corrections (Step 0).
        if self.parts.corrections is not None:
            for exclusion in self.parts.corrections.excluded_objects:
                self._load_exclusion(exclusion, all_nodes)
            for corr in self.parts.corrections.corrections:
                self._load_correction(corr)

        # 2. Build Step-0 effective in-memory scientific view.
        self.effective, self._value_index_map = apply_corrections_in_memory(
            {k: p.contribution for k, p in papers.items()},
            self.valid_corrections,
        )

        # 3. Validate & expand identity decisions.
        if self.parts.identity is not None:
            for dec in self.parts.identity.decisions:
                self._load_identity(dec, all_nodes)

        # 4. Validate attributions.json.
        if self.parts.attributions is not None:
            for entry in self.parts.attributions.papers:
                self._load_attribution(entry)

    def _require_binding(self, paper_key: str, *, context: str) -> PaperBinding:
        entry = self.bindings.get(paper_key)
        if entry is None or entry.science_sha256 is None or entry.pdf_sha256 is None:
            raise CatalogError(
                f"{context} references paper {paper_key} without complete science/PDF "
                "bindings in bindings.json; run catalog bind-review."
            )
        return entry

    def _check_paper_binding(self, paper_key: str, binding: PaperBinding) -> str | None:
        paper = self.papers.get(paper_key)
        if paper is None:
            return "Paper version is missing from selection."
        if paper.science_sha256 != binding.science_sha256:
            return "Paper science hash changed."
        if paper.pdf_sha256 != binding.pdf_sha256:
            return "Fixed PDF hash changed."
        return None

    def _load_exclusion(self, exclusion: ObjectExclusion, all_nodes: set[str]) -> None:
        paper = paper_of_node(exclusion.node)
        binding = self._require_binding(
            paper, context=f"Object exclusion {exclusion.id}"
        )
        reason = self._check_paper_binding(paper, binding)
        if reason is None and exclusion.node not in all_nodes:
            reason = "Source record no longer exists."
        if reason:
            self.invalid.append(
                {
                    "kind": "stale_decision",
                    "id": exclusion.id,
                    "groups": [[exclusion.node]],
                    "reason": reason,
                    "status": "pending",
                }
            )
            return
        self.excluded_objects[exclusion.node] = BoundObjectExclusion(
            **exclusion.model_dump(),
            science_sha256=binding.science_sha256,
            pdf_sha256=binding.pdf_sha256,
        )

    def _load_correction(self, corr: CorrectionDecision) -> None:
        paper_key, inner_path = corr.path.split("#", 1)
        binding = self._require_binding(paper_key, context=f"Correction {corr.id}")
        stale_reason = self._check_paper_binding(paper_key, binding)
        if stale_reason is not None:
            self.invalid.append(
                {
                    "kind": "stale_decision",
                    "id": corr.id,
                    "groups": [[source_node_of_item(paper_key, inner_path)]],
                    "reason": stale_reason,
                    "status": "pending",
                }
            )
            return

        raw_doc = self.papers[paper_key].contribution.model_dump(
            mode="json", exclude_none=True
        )
        try:
            original = _at_path(raw_doc, inner_path)
        except (KeyError, IndexError, TypeError) as exc:
            raise CatalogError(f"Correction path does not exist: {corr.id}") from exc

        if not corr.allow_coordinate_matching:
            if (
                corr.action != "edit"
                or "/quantities/" not in inner_path
                or _at_path(raw_doc, inner_path.split("/values/")[0])["quantity"]
                not in {"ra", "dec"}
            ):
                raise CatalogError(
                    f"Coordinate matching requires an RA or Dec edit: {corr.id}"
                )
            self.coordinate_matching_disabled.add(
                source_node_of_item(paper_key, inner_path)
            )

        replacement: dict[str, Any] | None = None
        if corr.action == "edit":
            replacement = dict(original)
            for field_name, (extracted, corrected) in (corr.change or {}).items():
                if original.get(field_name) != extracted:
                    raise CatalogError(
                        f"Correction {corr.id} differs from the fixed extraction in {field_name}."
                    )
                if corrected is None:
                    replacement.pop(field_name, None)
                else:
                    replacement[field_name] = corrected
            model_cls = (
                LiteratureIdentifier
                if "/identifiers/" in inner_path
                else LiteratureValue
            )
            try:
                model_cls.model_validate(replacement)
            except ValidationError as exc:
                raise CatalogError(
                    f"Correction {corr.id} produces an invalid scientific item: {exc}"
                ) from exc

        approved_on, approved_by = _split_approval(corr.approved)
        assert binding.science_sha256 is not None and binding.pdf_sha256 is not None
        applied = AppliedCorrectionDecision(
            id=corr.id,
            action=corr.action,
            allow_coordinate_matching=corr.allow_coordinate_matching,
            paper=paper_key,
            science_sha256=binding.science_sha256,
            pdf_sha256=binding.pdf_sha256,
            path=inner_path,
            original=original,
            replacement=replacement,
            evidence=corr.evidence,
            reason=corr.reason,
            approved_by=approved_by,
            approved_on=approved_on,
        )
        self.valid_corrections.append(applied)
        self.corrections_by_path[(paper_key, inner_path)] = applied
        self.applied[applied.id] = applied

    def _load_identity(self, dec: IdentityDecision, all_nodes: set[str]) -> None:
        paper_keys = sorted({n.split("#", 1)[0] for g in dec.groups for n in g})
        bound_papers: dict[str, str] = {}
        stale_reason: str | None = None
        for pkey in paper_keys:
            binding = self._require_binding(pkey, context=f"Identity decision {dec.id}")
            assert binding.science_sha256 is not None
            bound_papers[pkey] = binding.science_sha256
            if stale_reason is None:
                stale_reason = self._check_paper_binding(pkey, binding)

        nodes = {n for g in dec.groups for n in g}
        if stale_reason is None and nodes & self.excluded_objects.keys():
            stale_reason = "An identity decision references an excluded source object."
        if stale_reason is None and not nodes <= all_nodes:
            stale_reason = "Source record no longer exists."

        if stale_reason is None and dec.type == "simbad" and not dec.responses:
            raise CatalogError(
                f"SIMBAD decision {dec.id} lacks response bindings; run catalog bind-review."
            )

        if stale_reason is None and dec.responses:
            eligible_queries = None
            if nodes & self.coordinate_matching_disabled:
                eligible_queries = {
                    query_key(query)
                    for query in _review_queries(
                        dec.groups[0],
                        self.effective,
                        self.coordinate_matching_disabled,
                        {},
                    )
                }
            for q_key, expected_sha in dec.responses.items():
                found = self.simbad_cache.read_by_key(q_key)
                if found is None or found[1] != expected_sha:
                    stale_reason = "Cached SIMBAD response changed or is missing."
                    break
                if eligible_queries is not None and q_key not in eligible_queries:
                    stale_reason = (
                        "The bound SIMBAD query is no longer eligible for this group."
                    )
                    break
                self._simbad_responses[q_key] = found

        if stale_reason is not None:
            self.invalid.append(
                {
                    "kind": "stale_decision",
                    "id": dec.id,
                    "groups": dec.groups,
                    "reason": stale_reason,
                    "status": "pending",
                }
            )
            return

        approved_on, approved_by = _split_approval(dec.approved)
        self.valid_identity.append(
            AppliedIdentityDecision(
                id=dec.id,
                type=dec.type,
                groups=dec.groups,
                papers=bound_papers,
                responses=dec.responses,
                display_name=dec.display_name,
                aliases=dec.aliases,
                action=dec.action,
                main_id=dec.main_id,
                unresolved=dec.unresolved,
                reason=dec.reason,
                evidence=dec.evidence,
                approved_by=approved_by,
                approved_on=approved_on,
            )
        )

    def _load_attribution(self, entry: AttributionPaper) -> None:
        binding = self._require_binding(
            entry.paper, context=f"Attribution review for {entry.paper}"
        )
        stale_reason = self._check_paper_binding(entry.paper, binding)
        if stale_reason is None:
            valid_paths = _value_paths(self.papers[entry.paper].contribution)
            reviewed_paths = entry.reviewed_own.keys() | {
                e.path for e in entry.exceptions
            }
            if not reviewed_paths <= valid_paths:
                stale_reason = "Reviewed value path no longer exists."
        if stale_reason is not None:
            self.invalid.append(
                {
                    "kind": "stale_attribution",
                    "id": entry.paper,
                    "reason": stale_reason,
                    "status": "pending",
                }
            )
            return
        self.attributions[entry.paper] = {
            "entry": entry,
            "exceptions": {exc.path: exc for exc in entry.exceptions},
        }

    def _separation_decisions_by_pair(
        self,
    ) -> dict[tuple[str, str], list[AppliedIdentityDecision]]:
        pairs: dict[tuple[str, str], list[AppliedIdentityDecision]] = {}
        for dec in self.valid_identity:
            if dec.type != "separate":
                continue
            for left_grp, right_grp in combinations(dec.groups, 2):
                for left, right in product(left_grp, right_grp):
                    pair = (left, right) if left < right else (right, left)
                    pairs.setdefault(pair, []).append(dec)
        return pairs

    def separation_pairs(self) -> dict[tuple[str, str], list[str]]:
        by_pair = self._separation_decisions_by_pair()
        for decs in by_pair.values():
            for dec in decs:
                self.applied[dec.id] = dec
        return {pair: [d.id for d in decs] for pair, decs in by_pair.items()}

    def apply_merges(self, groups: Groups) -> None:
        for dec in self.valid_identity:
            if dec.type != "merge":
                continue
            nodes = sorted(n for g in dec.groups for n in g)
            for left, right in pairwise(nodes):
                ok = groups.join(
                    left,
                    right,
                    "review",
                    {"decision_id": dec.id, "reason": dec.reason},
                    allow_same_paper_close=True,
                )
                if not ok:
                    raise CatalogError(
                        f"Review merge {dec.id} conflicts with separation or Gaia identity."
                    )
            self.applied[dec.id] = dec

    def _single_group_decision(
        self, members: Sequence[str], kind: str
    ) -> AppliedIdentityDecision | None:
        member_set = set(members)
        matches: list[AppliedIdentityDecision] = []
        for dec in self.valid_identity:
            if dec.type != kind:
                continue
            target = set(dec.groups[0])
            if target == member_set:
                matches.append(dec)
            elif target & member_set:
                issue = {
                    "kind": "stale_decision",
                    "id": dec.id,
                    "groups": dec.groups,
                    "reason": "Final object membership changed.",
                    "status": "pending",
                }
                if issue not in self.invalid:
                    self.invalid.append(issue)
        if len(matches) > 1:
            raise CatalogError(
                f"Conflicting {kind} review decisions targeting the same star group."
            )
        if matches:
            self.applied[matches[0].id] = matches[0]
            return matches[0]
        return None

    def name_decision_for(
        self, members: Sequence[str]
    ) -> AppliedIdentityDecision | None:
        return self._single_group_decision(members, "name")

    @classmethod
    def effective_for_binding(
        cls,
        papers: Mapping[str, LoadedPaper],
        bindings: Mapping[str, PaperBinding],
        corrections: ReviewCorrections | None,
        simbad_cache: SimbadCache,
    ) -> tuple[dict[str, LiteratureContribution], set[str]]:
        """Compute Step-0 effective paper views using in-memory bindings for bind_review."""
        engine = cls(None, papers, simbad_cache)
        engine.bindings = dict(bindings)
        if corrections is not None:
            for corr in corrections.corrections:
                engine._load_correction(corr)
        effective, _ = apply_corrections_in_memory(
            {k: p.contribution for k, p in papers.items()},
            engine.valid_corrections,
        )
        return effective, engine.coordinate_matching_disabled

    def apply_simbad_decision(
        self,
        members: Sequence[str],
        star_nodes: Sequence[tuple[str, Any]],
        resolution: SimbadResolution,
    ) -> SimbadResolution:
        dec = self._single_group_decision(members, "simbad")
        if dec is None:
            return resolution
        result = deepcopy(resolution)
        if dec.action == "reject":
            result.status = "ambiguous" if dec.unresolved else "not_found"
            result.method = None
            result.selected = None
            result.bindings = [
                {**binding, "accepted": False} for binding in result.bindings
            ]
            result.warnings = [
                w
                for w in result.warnings
                if w
                != "SIMBAD association is based on coordinates only; no epoch propagation."
            ]
            result.reason = (
                f"SIMBAD correspondence rejected by review {dec.id}: {dec.reason}"
            )
            return result

        # action == "approve"
        assert dec.main_id is not None
        candidates: list[SimbadCandidate] = [
            cand
            for q_key in dec.responses
            for cand in self._simbad_responses[q_key][0].candidates
            if cand.main_id == dec.main_id
        ]
        unique = {
            canonical_sha256(c.model_dump(mode="json", exclude_none=True)): c
            for c in candidates
        }
        if len(unique) != 1:
            raise CatalogError(
                f"Approved SIMBAD decision {dec.id} must identify one unique cached candidate."
            )
        chosen = next(iter(unique.values()))
        reported = [name for _, star in star_nodes for name in star_names(star)]
        if gaia_conflicts([chosen.main_id, *chosen.aliases, *reported]):
            raise CatalogError(
                f"Approved SIMBAD decision {dec.id} conflicts with reported Gaia identities."
            )
        for q_key, resp_sha in dec.responses.items():
            response = self._simbad_responses[q_key][0]
            q_entry = {
                "query": response.query.model_dump(mode="json", exclude_none=True),
                "response_sha256": resp_sha,
                "queried_at": response.queried_at,
                "client_version": response.client_version,
                "service_version": response.service_version,
                "error": response.error,
            }
            if not any(q["query"] == q_entry["query"] for q in result.queries):
                result.queries.append(q_entry)
        result.status = "matched"
        result.method = "review"
        result.selected = chosen
        result.reason = (
            f"SIMBAD correspondence approved by review {dec.id}: {dec.reason}"
        )
        return result

    def star_items(
        self,
        paper_key: str,
        star_idx: int,
        standardized_paper: StandardizedPaper,
    ) -> Iterator[tuple[str, str | None, dict[str, Any]]]:
        """Yield identifiers and values for one star preserving original attribution paths."""
        raw_star = self.papers[paper_key].contribution.stars[star_idx]
        paper_attr = self.attributions.get(paper_key)
        exceptions = paper_attr["exceptions"] if paper_attr else {}
        reviewed_own = paper_attr["entry"].reviewed_own if paper_attr else {}

        for ident_idx, ident in enumerate(raw_star.identifiers):
            path = f"/stars/{star_idx}/identifiers/{ident_idx}"
            corr = self.corrections_by_path.get((paper_key, path))
            if corr is None:
                payload = ident.model_dump(mode="json", exclude_none=True)
            else:
                assert corr.replacement is not None
                payload = dict(corr.replacement)
                payload["correction"] = {
                    "decision": corr.id,
                    "evidence": [e.model_dump(mode="json") for e in corr.evidence],
                }
            payload["source"] = paper_key
            yield ("identifier", None, payload)

        for orig_q, qty in enumerate(raw_star.quantities):
            for orig_v, val in enumerate(qty.values):
                path = f"/stars/{star_idx}/quantities/{orig_q}/values/{orig_v}"
                corr = self.corrections_by_path.get((paper_key, path))
                if corr is not None and corr.action == "withdraw":
                    continue
                if corr is None:
                    payload = val.model_dump(mode="json", exclude_none=True)
                else:
                    assert corr.replacement is not None
                    payload = dict(corr.replacement)
                    payload["correction"] = {
                        "decision": corr.id,
                        "evidence": [e.model_dump(mode="json") for e in corr.evidence],
                    }
                payload["source"] = paper_key
                exc = exceptions.get(path)
                payload["attribution"] = exc.attribution if exc else "own"
                if exc is not None:
                    payload["attribution_reason"] = exc.reason
                elif path in reviewed_own:
                    payload["attribution_reason"] = reviewed_own[path]
                eff_pos = self._value_index_map[(paper_key, star_idx, orig_q, orig_v)]
                if eff_pos is not None:
                    std = standardized_paper.values.get(
                        (star_idx, eff_pos[0], eff_pos[1])
                    )
                    if std is not None:
                        payload["standard"] = std.model_dump(
                            mode="json", exclude_none=True
                        )
                yield ("value", qty.quantity, payload)

    def decisions_for(
        self, members: Sequence[str]
    ) -> list[AppliedIdentityDecision | AppliedCorrectionDecision]:
        member_set = set(members)
        out: list[AppliedIdentityDecision | AppliedCorrectionDecision] = []
        for _, dec in sorted(self.applied.items()):
            if isinstance(dec, AppliedCorrectionDecision):
                if source_node_of_item(dec.paper, dec.path) in member_set:
                    out.append(dec)
            else:
                if member_set & {n for g in dec.groups for n in g}:
                    out.append(dec)
        return out

    def build_queue(
        self,
        groups: Groups,
        stars: Sequence[tuple[StarRecord, list[str], SimbadResolution]],
        standardized: Mapping[str, StandardizedPaper],
    ) -> ReviewQueue:
        """Derive the complete ReviewQueue (blocking items + non-blocking diagnostics)."""
        node_to_slug: dict[str, str] = {}
        members_by_slug: dict[str, list[str]] = {}
        for star, members, _ in stars:
            members_by_slug[star.slug] = list(members)
            for node in members:
                node_to_slug[node] = star.slug

        pair_reasons: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

        # 1a. Shared normalized identifier across distinct stars (`same_name`).
        by_label: dict[str, set[str]] = defaultdict(set)
        for node_key in sorted(groups.nodes):
            for name in star_names(groups.nodes[node_key].star):
                norm = normalized_name(name)
                if norm:
                    by_label[norm].add(node_to_slug[node_key])
        for norm, slugs in sorted(by_label.items()):
            for a, b in combinations(sorted(slugs), 2):
                pair_reasons[(a, b)].append({"kind": "same_name", "name": norm})

        # 1b. Cross-paper 1.0" < d <= 5.0" (`near_coordinates`).
        for pair in groups.near_coordinate_pairs:
            a, b = sorted((node_to_slug[pair.left], node_to_slug[pair.right]))
            if a != b:
                pair_reasons[(a, b)].append(
                    {
                        "kind": "near_coordinates",
                        "left": pair.left,
                        "right": pair.right,
                        "separation_arcsec": pair.separation_arcsec,
                    }
                )

        # 1c. Same-paper <= 5.0" (`same_paper_close_coordinates`).
        for pair in groups.same_paper_close_pairs:
            a, b = sorted((node_to_slug[pair.left], node_to_slug[pair.right]))
            if a != b:
                pair_reasons[(a, b)].append(
                    {
                        "kind": "same_paper_close_coordinates",
                        "left": pair.left,
                        "right": pair.right,
                        "separation_arcsec": pair.separation_arcsec,
                    }
                )

        # 1d. Rejected association edges (`rejected_association`).
        for edge in groups.edges:
            if edge.accepted:
                continue
            if edge.left not in node_to_slug or edge.right not in node_to_slug:
                continue
            a, b = sorted((node_to_slug[edge.left], node_to_slug[edge.right]))
            if a != b:
                pair_reasons[(a, b)].append(
                    {
                        "kind": "rejected_association",
                        "method": edge.method,
                        "left": edge.left,
                        "right": edge.right,
                        "details": edge.details,
                    }
                )

        # 1e. Duplicate normalized display names (`duplicate_display_name`).
        by_display: dict[str, list[str]] = defaultdict(list)
        for star, _, _ in stars:
            by_display[normalized_name(star.display_name)].append(star.slug)
        for norm, slugs in sorted(by_display.items()):
            for a, b in combinations(sorted(slugs), 2):
                pair_reasons[(a, b)].append(
                    {"kind": "duplicate_display_name", "name": norm}
                )

        # 1f. Distinct stars matching the same SIMBAD main_id (`same_simbad_object`).
        by_simbad: dict[str, list[str]] = defaultdict(list)
        for star, _, _ in stars:
            if star.simbad.status == "matched" and star.simbad.selected is not None:
                by_simbad[star.simbad.selected.main_id].append(star.slug)
        for main_id, slugs in sorted(by_simbad.items()):
            for a, b in combinations(sorted(slugs), 2):
                pair_reasons[(a, b)].append(
                    {"kind": "same_simbad_object", "main_id": main_id}
                )

        items: list[dict[str, Any]] = []
        sep_map = self._separation_decisions_by_pair()
        for (a, b), reasons in sorted(pair_reasons.items()):
            covered: dict[str, AppliedIdentityDecision] = {}
            for x, y in product(members_by_slug[a], members_by_slug[b]):
                pair_key = (x, y) if x < y else (y, x)
                for dec in sep_map.get(pair_key, []):
                    covered[dec.id] = dec
            if not covered:
                status = "pending"
            elif any(d.unresolved for d in covered.values()):
                status = "unresolved"
            else:
                status = "resolved"
            target = [members_by_slug[a], members_by_slug[b]]
            items.append(
                {
                    "id": "identity-" + canonical_sha256(target)[:16],
                    "kind": "identity",
                    "groups": target,
                    "slugs": [a, b],
                    "reasons": reasons,
                    "status": status,
                    "decisions": sorted(covered),
                }
            )

        # 2. SIMBAD per-star review items (`simbad_distance` > 1.0" and `conflict`/`ambiguous`).
        for star, members, resolution in stars:
            recorded_simbad = [
                d
                for d in self.decisions_for(members)
                if isinstance(d, AppliedIdentityDecision) and d.type == "simbad"
            ]
            if resolution.status == "matched" and resolution.selected is not None:
                selected_id = resolution.selected.main_id
                ident_match = any(
                    m.get("method") == "identifier" and m.get("main_id") == selected_id
                    for m in resolution.matches
                )
                distant = [
                    m
                    for m in resolution.matches
                    if m.get("method") == "coordinates"
                    and m.get("main_id") == selected_id
                    and m.get("separation_arcsec", 0.0)
                    > SIMBAD_AUTO_COORDINATE_ARCSEC + 1e-9
                ]
                if distant and not ident_match:
                    items.append(
                        {
                            "id": "simbad-distance-" + canonical_sha256(members)[:16],
                            "kind": "simbad",
                            "groups": [members],
                            "slugs": [star.slug],
                            "reason": "Coordinate-only SIMBAD match exceeds 1.0 arcsec.",
                            "main_id": selected_id,
                            "separations_arcsec": sorted(
                                {m["separation_arcsec"] for m in distant}
                            ),
                            "status": "resolved" if recorded_simbad else "pending",
                            "decisions": [d.id for d in recorded_simbad],
                        }
                    )
            elif resolution.status in {"conflict", "ambiguous"}:
                unresolved_rec = [d for d in recorded_simbad if d.unresolved]
                items.append(
                    {
                        "id": "simbad-" + canonical_sha256(members)[:16],
                        "kind": "simbad",
                        "groups": [members],
                        "slugs": [star.slug],
                        "reason": resolution.reason,
                        "status": "unresolved" if unresolved_rec else "pending",
                        "decisions": [d.id for d in unresolved_rec],
                    }
                )

        # 3. Retained sources with outstanding paper-level attribution review.
        retained_papers = {paper_of_node(node) for node in groups.nodes}
        withdrawn_paths = {
            (c.paper, c.path) for c in self.valid_corrections if c.action == "withdraw"
        }
        for paper_key, paper in sorted(self.papers.items()):
            review = self.attributions.get(paper_key)
            if paper_key not in retained_papers or (
                review and review["entry"].complete
            ):
                continue
            item = {
                "id": paper_key,
                "kind": "unreviewed_paper",
                "science_sha256": paper.science_sha256,
                "status": "pending",
            }
            if review:
                published_paths = {
                    path
                    for path in _value_paths(paper.contribution)
                    if source_node_of_item(paper_key, path) in groups.nodes
                    and (paper_key, path) not in withdrawn_paths
                }
                decided = (
                    review["entry"].reviewed_own.keys() | review["exceptions"].keys()
                )
                remaining = sorted(published_paths - decided)
                item.update(
                    review_state="partial",
                    reviewed_values=len(published_paths) - len(remaining),
                    remaining_values=len(remaining),
                    remaining_paths=remaining,
                )
            items.append(item)

        # 4. Stale review decisions & stale attributions.
        items.extend(self.invalid)

        # 5. Non-blocking diagnostics (`unstandardized_values`).
        unstandardized: list[UnstandardizedValue] = [
            item
            for key in sorted(standardized)
            for item in standardized[key].unstandardized
            if source_node_of_item(key, item.path) not in self.excluded_objects
        ]

        counts = QueueCounts(
            pending=sum(i["status"] == "pending" for i in items),
            unresolved=sum(i["status"] == "unresolved" for i in items),
            resolved=sum(i["status"] == "resolved" for i in items),
        )
        return ReviewQueue(
            review_fingerprint=self.fingerprint,
            counts=counts,
            items=items,
            diagnostics=QueueDiagnostics(unstandardized_values=unstandardized),
        )


def bind_review(
    review_dir: Path,
    selection: CatalogSelection,
    *,
    simbad_cache: Path | None = None,
    refresh_papers: Sequence[str] = (),
    refresh_decisions: Sequence[str] = (),
) -> dict[str, int]:
    """Fill missing paper/SIMBAD bindings without silently overwriting existing hashes.

    Explicitly named `refresh_papers` or `refresh_decisions` refresh only those entries.
    """
    parts = load_review_dir(review_dir)
    papers = {p.key: p for p in load_papers(selection)}
    if parts.bindings is None:
        parts.bindings = ReviewBindings(papers=[])

    table: dict[str, PaperBinding] = {p.paper: p for p in parts.bindings.papers}
    referenced: set[str] = set()
    if parts.attributions is not None:
        referenced |= {p.paper for p in parts.attributions.papers}
    if parts.identity is not None:
        referenced |= {
            paper_of_node(n)
            for d in parts.identity.decisions
            for g in d.groups
            for n in g
        }
    if parts.corrections is not None:
        referenced |= {paper_of_node(c.path) for c in parts.corrections.corrections}
        referenced |= {
            paper_of_node(e.node) for e in parts.corrections.excluded_objects
        }

    filled = {
        "papers": 0,
        "science": 0,
        "pdf": 0,
        "responses": 0,
        "refreshed_papers": 0,
        "refreshed_decisions": 0,
    }
    refresh_paper_set = set(refresh_papers)
    refresh_decision_set = set(refresh_decisions)

    for unknown in sorted(refresh_paper_set - (set(table) | referenced)):
        raise CatalogError(f"Cannot refresh unknown review paper: {unknown}")

    for key in sorted(referenced - set(table)):
        entry = PaperBinding(paper=key)
        table[key] = entry
        parts.bindings.papers.append(entry)
        filled["papers"] += 1

    for key, entry in sorted(table.items()):
        if key not in papers:
            if (
                entry.science_sha256 is None
                or entry.pdf_sha256 is None
                or key in refresh_paper_set
            ):
                raise CatalogError(f"Review paper {key} is not in the selection.")
            continue
        paper = papers[key]
        if key in refresh_paper_set:
            entry.science_sha256 = paper.science_sha256
            entry.pdf_sha256 = paper.pdf_sha256
            filled["refreshed_papers"] += 1
        else:
            if entry.science_sha256 is None:
                entry.science_sha256 = paper.science_sha256
                filled["science"] += 1
            if entry.pdf_sha256 is None:
                entry.pdf_sha256 = paper.pdf_sha256
                filled["pdf"] += 1

    parts.bindings.papers.sort(key=lambda p: p.paper)

    # Bind SIMBAD decision responses when missing or explicitly refreshed.
    identity_decisions = parts.identity.decisions if parts.identity is not None else []
    known_simbad_ids = {d.id for d in identity_decisions if d.type == "simbad"}
    for unknown in sorted(refresh_decision_set - known_simbad_ids):
        raise CatalogError(f"Cannot refresh unknown SIMBAD decision: {unknown}")

    excluded_nodes = (
        {entry.node for entry in parts.corrections.excluded_objects}
        if parts.corrections is not None
        else set()
    )
    targets = [
        d
        for d in identity_decisions
        if d.type == "simbad"
        and (not d.responses or d.id in refresh_decision_set)
        and excluded_nodes.isdisjoint(d.groups[0])
    ]
    if targets:
        if simbad_cache is None:
            raise CatalogError(
                "SIMBAD decisions require simbad_cache to bind cached responses."
            )
        cache = SimbadCache(simbad_cache)
        effective, disabled = ReviewEngine.effective_for_binding(
            papers, table, parts.corrections, cache
        )
        standardized: dict[str, StandardizedPaper] = {}
        for dec in targets:
            bound_responses: dict[str, str] = {}
            for query in _review_queries(
                dec.groups[0], effective, disabled, standardized
            ):
                found = cache.read(query)
                if found is not None:
                    bound_responses[query_key(query)] = found[1]
            if not bound_responses:
                raise CatalogError(f"No cached SIMBAD response exists for {dec.id}.")
            was_refresh = bool(dec.responses) and dec.id in refresh_decision_set
            dec.responses = dict(sorted(bound_responses.items()))
            if was_refresh:
                filled["refreshed_decisions"] += 1
            else:
                filled["responses"] += 1

    write_review_dir(review_dir, parts)
    return filled
