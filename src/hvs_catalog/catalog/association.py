"""Deterministic paper-to-paper association with symmetric 1"/5" coordinate gate."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from astropy.coordinates import SkyCoord

from ..science import LiteratureContribution, LiteratureStar
from .identity import (
    ParsedCoordinate,
    extract_coordinate,
    gaia_conflicts,
    star_identifier_keys,
    star_names,
    to_skycoord,
)
from .inputs import LoadedPaper
from .models import IdentityLink
from .units import StandardizedPaper

AUTO_COORDINATE_RADIUS_ARCSEC = 1.0
REVIEW_COORDINATE_RADIUS_ARCSEC = 5.0
_EPS = 1e-9


@dataclass(frozen=True)
class SourceRecordNode:
    """One star record in one versioned paper."""

    key: str  # `<paper_key>#/stars/<index>`
    paper_key: str
    star_index: int
    star: LiteratureStar
    coordinate: ParsedCoordinate | None


@dataclass(frozen=True)
class NearCoordinatePair:
    """Cross-paper pair with 1.0" < separation <= 5.0" routed to review queue."""

    left: str
    right: str
    separation_arcsec: float


@dataclass(frozen=True)
class SamePaperClosePair:
    """Same-paper pair with separation <= 5.0" blocked from auto-merging."""

    left: str
    right: str
    separation_arcsec: float


class Groups:
    """Union-Find over source record nodes with component-wide safety guards."""

    def __init__(
        self,
        nodes: Sequence[SourceRecordNode],
        *,
        separations: Mapping[tuple[str, str], list[str]] | None = None,
    ) -> None:
        self.nodes: dict[str, SourceRecordNode] = {n.key: n for n in nodes}
        self.parent: dict[str, str] = {n.key: n.key for n in nodes}
        self.members: dict[str, set[str]] = {n.key: {n.key} for n in nodes}
        self.edges: list[IdentityLink] = []
        self.separations: dict[tuple[str, str], list[str]] = dict(separations or {})
        self.near_coordinate_pairs: list[NearCoordinatePair] = []
        self.same_paper_close_pairs: list[SamePaperClosePair] = []
        self._same_paper_blocked: set[tuple[str, str]] = set()

    def find(self, key: str) -> str:
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def register_same_paper_close(
        self, left: str, right: str, separation: float
    ) -> None:
        pair = (left, right) if left < right else (right, left)
        if pair not in self._same_paper_blocked:
            self._same_paper_blocked.add(pair)
            self.same_paper_close_pairs.append(
                SamePaperClosePair(
                    left=pair[0], right=pair[1], separation_arcsec=separation
                )
            )

    def join(
        self,
        left: str,
        right: str,
        method: str,
        details: dict[str, Any],
        *,
        allow_same_paper_close: bool = False,
    ) -> bool:
        a, b = self.find(left), self.find(right)
        merged = self.members[a] | self.members[b]
        reason: str | None = None
        enriched = dict(details)

        excluded_ids = sorted(
            {
                decision_id
                for pair, ids in self.separations.items()
                if set(pair) <= merged
                for decision_id in ids
            }
        )
        if excluded_ids:
            reason = "Separated by approved review: " + ", ".join(excluded_ids)
            enriched["review_decisions"] = excluded_ids

        if not allow_same_paper_close:
            blocked_pairs = [
                pair for pair in self._same_paper_blocked if set(pair) <= merged
            ]
            if blocked_pairs:
                reason = (
                    "Same-paper records within 5.0 arcsec require explicit review "
                    "before merging."
                )
                enriched["same_paper_close_pairs"] = [
                    list(p) for p in sorted(blocked_pairs)
                ]

        group_names = [
            name
            for node_key in merged
            for name in star_names(self.nodes[node_key].star)
        ]
        if gaia_conflicts(group_names):
            reason = "Conflicting Gaia identifiers within one release."

        if reason is not None:
            enriched["reason"] = reason

        self.edges.append(
            IdentityLink(
                method=method,  # type: ignore[arg-type]
                left=left,
                right=right,
                accepted=reason is None,
                details=enriched,
            )
        )
        if reason is None and a != b:
            root, child = sorted((a, b))
            self.parent[child] = root
            self.members[root] = merged
            del self.members[child]
        return reason is None

    def groups(self) -> list[list[str]]:
        return [sorted(members) for _, members in sorted(self.members.items())]

    def star_nodes(self, members: Sequence[str]) -> list[tuple[str, LiteratureStar]]:
        return [(key, self.nodes[key].star) for key in members]


def associate_papers(
    papers: Mapping[str, LoadedPaper],
    standardized: Mapping[str, StandardizedPaper],
    *,
    effective_contributions: Mapping[str, LiteratureContribution] | None = None,
    coordinate_matching_disabled: Collection[str] = (),
    excluded_nodes: Collection[str] = (),
    separations: Mapping[tuple[str, str], list[str]] | None = None,
) -> Groups:
    """Associate source records across papers using identifiers and <=1.0" coordinates."""
    nodes: list[SourceRecordNode] = []
    for paper_key in sorted(papers):
        contrib = (
            effective_contributions[paper_key]
            if effective_contributions is not None
            else papers[paper_key].contribution
        )
        std_map = standardized[paper_key].values
        for star_idx, star in enumerate(contrib.stars):
            node = f"{paper_key}#/stars/{star_idx}"
            if node in excluded_nodes:
                continue
            coord = extract_coordinate(
                star,
                std_map,
                star_index=star_idx,
                allow_coordinate_matching=node not in coordinate_matching_disabled,
            )
            nodes.append(
                SourceRecordNode(
                    key=node,
                    paper_key=paper_key,
                    star_index=star_idx,
                    star=star,
                    coordinate=coord,
                )
            )

    groups = Groups(nodes, separations=separations)

    # First compute all pairwise coordinate separations <= 5.0" once via vectorized SkyCoord.
    positioned = [n for n in nodes if n.coordinate is not None]
    close_cross_pairs: list[tuple[float, str, str]] = []
    if positioned:
        converted = [
            to_skycoord(n.coordinate.position).icrs for n in positioned if n.coordinate
        ]
        icrs = SkyCoord(
            [p.ra.deg for p in converted],
            [p.dec.deg for p in converted],
            unit="deg",
            frame="icrs",
        )
        for idx, left_node in enumerate(positioned[:-1]):
            distances = icrs[idx].separation(icrs[idx + 1 :]).arcsec
            for right_node, dist in zip(positioned[idx + 1 :], distances, strict=True):
                distance = float(dist)
                if distance > REVIEW_COORDINATE_RADIUS_ARCSEC + _EPS:
                    continue
                if left_node.paper_key == right_node.paper_key:
                    groups.register_same_paper_close(
                        left_node.key, right_node.key, distance
                    )
                else:
                    close_cross_pairs.append((distance, left_node.key, right_node.key))

    # Step 2a: Explicit catalog identifier whitelist exact joins.
    by_identifier: dict[str, list[str]] = {}
    for node in nodes:
        for ident_key in sorted(star_identifier_keys(node.star)):
            by_identifier.setdefault(ident_key, []).append(node.key)
    for ident_key, members in sorted(by_identifier.items()):
        for left, right in combinations(sorted(members), 2):
            groups.join(left, right, "identifier", {"identifier": ident_key})

    # Step 2b: Cross-paper coordinate joins (<= 1.0" auto, 1.0"-5.0" queued as near_coordinates).
    for distance, left, right in sorted(close_cross_pairs):
        if groups.find(left) == groups.find(right):
            continue
        if distance <= AUTO_COORDINATE_RADIUS_ARCSEC + _EPS:
            left_coord = groups.nodes[left].coordinate
            right_coord = groups.nodes[right].coordinate
            assert left_coord is not None and right_coord is not None
            groups.join(
                left,
                right,
                "coordinates",
                {
                    "separation_arcsec": distance,
                    "threshold_arcsec": AUTO_COORDINATE_RADIUS_ARCSEC,
                    "left_position": {
                        **left_coord.position.model_dump(
                            mode="json", exclude_none=True
                        ),
                        "evidence": left_coord.evidence,
                    },
                    "right_position": {
                        **right_coord.position.model_dump(
                            mode="json", exclude_none=True
                        ),
                        "evidence": right_coord.evidence,
                    },
                    "coordinate_interpretations": {
                        "left": left_coord.interpretation(),
                        "right": right_coord.interpretation(),
                    },
                    "epoch_propagation": False,
                },
            )
        else:
            groups.near_coordinate_pairs.append(
                NearCoordinatePair(left=left, right=right, separation_arcsec=distance)
            )

    return groups
