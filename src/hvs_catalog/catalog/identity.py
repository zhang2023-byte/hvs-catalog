"""Explicit catalog identifiers, conservative coordinates, default display names, and slugs."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from astropy import units as u
from astropy.coordinates import SkyCoord

from ..science import LiteratureStar, normalize_catalog_identifier
from .models import SkyPosition, StandardValue, paper_of_node

GAIA_RE = re.compile(r"Gaia\s+(DR[1-3]|EDR3)\s+([0-9]{15,22})", re.IGNORECASE)

# Explicit unambiguous all-sky catalog namespaces (legacy whitelist + approved expansions).
CATALOG_RE = re.compile(
    r"(?P<catalog>"
    r"HD|HIP|HR|TYC|UCAC[2-5]|"
    r"SDSS(?:\s+DR\d+)?|LAMOST(?:\s+DR\d+)?|APOGEE(?:\s+DR\d+)?|"
    r"2MASS|RAVE(?:\s+DR\d+)?|USNO-[AB][12]\.0|"
    r"HE|HS|BD|CD|CPD|GSC|S5|LSPM|NLTT|LP|WD|KIC|TIC|EPIC|"
    r"DESI|ALLWISE|WISEA?|PSO|SMSS|VHS|ULAS|"
    r"GD|PG|PB|LHS|BPS|CS|KPD|FEIGE|TON"
    r")\s*(?P<body>(?:CS\s+)?[0-9J+\-].*)",
    re.IGNORECASE,
)
BRACKETED_RE = re.compile(r"\[[A-Za-z][A-Za-z0-9.+-]*\]\s*\S+.*")
COMPLETE_J_COORD_RE = re.compile(
    r"^J\d{6}(?:\.\d+)?[+\-−–—]\d{6}(?:\.\d+)?$", re.IGNORECASE
)
SURVEY_LOCAL_HVS_RE = re.compile(
    r"^(?:HVS|HV|HiVel|LMST_HVS|SG-HVS|LG-HVS|mpHVS|GLHV)[\s\-_]*\d+[a-z]?$",
    re.IGNORECASE,
)
GENERIC_LOCAL_LABEL_RE = re.compile(
    r"(?:star|object|obj\.?|source|id|no\.?|row|candidate|target)"
    r"\s*[-:#]?\s*(?:\d+[a-z]?|[a-z])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedCoordinate:
    """Resolved unique coordinate for one source record plus interpretation provenance."""

    position: SkyPosition
    frame_basis: str
    frame_assumed: bool
    evidence: list[dict[str, Any]]

    def interpretation(self) -> dict[str, Any]:
        return {
            "frame": self.position.frame,
            "equinox": self.position.equinox,
            "frame_basis": self.frame_basis,
            "frame_assumed": self.frame_assumed,
            "pairing": (
                "Shared evidence location or identical nonempty condition within one "
                "source record; all reported RA/Dec values participate and resolve to one position."
            ),
            "epoch_propagation": False,
        }

    def warnings(self) -> list[str]:
        if self.frame_assumed:
            return [
                "Coordinate reference frame was not reported; ICRS was assumed for matching."
            ]
        return []


def identifier_key(value: str) -> str | None:
    """Return canonical auto-merge key for explicit unambiguous catalog identifiers only."""
    cleaned = normalize_catalog_identifier(" ".join(value.split()))
    dash_norm = cleaned.translate(str.maketrans({"−": "-", "–": "-", "—": "-"}))
    for namespace, body in (
        ("PSR", r"[BJ]\d{4,6}[+-]\d{2,6}"),
        ("RX", r"J\d{4,6}(?:\.\d+)?[+-]\d{4,6}(?:\.\d+)?"),
    ):
        match = re.fullmatch(namespace + r"\s*(" + body + ")", dash_norm, re.IGNORECASE)
        if match:
            return f"{namespace} {match[1].upper()}"
    gaia_match = GAIA_RE.fullmatch(cleaned)
    if gaia_match:
        return f"Gaia {gaia_match[1].upper()} {gaia_match[2]}"
    if cleaned.casefold().startswith("gaia"):
        return None
    cat_match = CATALOG_RE.fullmatch(cleaned)
    if cat_match:
        catalog = cat_match["catalog"].upper()
        body = cat_match["body"]
        # Only BPS accepts an embedded `CS ` sub-prefix (e.g. `BPS CS 22892-052`).
        if body.upper().startswith("CS ") and catalog != "BPS":
            return None
        return f"{catalog} {body}"
    if BRACKETED_RE.fullmatch(cleaned):
        return cleaned
    return None


def sdss_query_identifier(value: str) -> str | None:
    """Derive IAU SDSS query spelling by truncation only (never rounding or auto-merging)."""
    cleaned = " ".join(value.split()).translate(
        str.maketrans({"−": "-", "–": "-", "—": "-"})
    )
    match = re.fullmatch(
        r"SDSS\s*J(\d{6})\.(\d{2,})([+-])(\d{6})\.(\d+)", cleaned, re.IGNORECASE
    )
    if not match:
        return None
    return f"SDSS J{match[1]}.{match[2][:2]}{match[3]}{match[4]}.{match[5][:1]}"


def gaia_conflicts(names_iter: Sequence[str] | list[str]) -> bool:
    """Return True if two distinct source IDs appear within the same Gaia release."""
    releases: dict[str, set[str]] = defaultdict(set)
    for name in names_iter:
        key = identifier_key(name)
        match = GAIA_RE.fullmatch(key) if key else None
        if match:
            releases[match[1]].add(match[2])
    return any(len(values) > 1 for values in releases.values())


def star_names(star: LiteratureStar) -> list[str]:
    return [item.value for item in star.identifiers]


def star_identifier_keys(star: LiteratureStar) -> set[str]:
    return {key for name in star_names(star) if (key := identifier_key(name))}


def normalized_name(value: str) -> str:
    """Normalize only case, whitespace, and dash variants for vote/queue comparison."""
    return re.sub(r"[\s\-‐‑–—−]+", "", value).casefold()


def bare_arxiv_from_node(node: str) -> str:
    """Extract bare arXiv ID (without version suffix) from `paper#/stars/i`."""
    return re.sub(r"v[0-9]+$", "", paper_of_node(node))


def arxiv_sort_key(bare_id: str) -> tuple[int, int, str]:
    """Chronological sort key for old (`archive/YYMMNNN`) and modern (`YYMM.NNNNN`) arXiv IDs."""
    modern = re.fullmatch(r"(\d{2})(\d{2})\.(\d+)", bare_id)
    if modern:
        return (2000 + int(modern[1]), int(modern[2]), bare_id)
    legacy = re.fullmatch(r"[^/]+/(\d{2})(\d{2})\d+", bare_id)
    if legacy:
        yy = int(legacy[1])
        year = 1900 + yy if yy >= 91 else 2000 + yy
        return (year, int(legacy[2]), bare_id)
    return (9999, 99, bare_id)


def _detect_frame(
    values: list[dict[str, Any]],
) -> (
    tuple[Literal["icrs", "fk5", "fk4"], Literal["J2000", "B1950"] | None, str, bool]
    | None
):
    """Apply the 3 frame principles: explicit condition -> quote -> Gaia source -> assumed ICRS."""
    conditions = " ".join(v.get("condition") or "" for v in values)
    gaia_source = all(
        re.search(
            r"(?:^|\bfrom\s+)(?:the\s+)?Gaia\s+(?:DR[1-3]|EDR3)\s+"
            r"(?:equatorial\s+)?(?:right ascension|declination|coordinates)\b",
            v.get("condition") or "",
            re.IGNORECASE,
        )
        for v in values
    )
    epochs = {
        float(match[1])
        for v in values
        for match in re.finditer(
            r"\bepoch\s*[:=]?\s*[BJ]?(\d{4}(?:\.\d+)?)",
            v.get("condition") or "",
            re.IGNORECASE,
        )
    }
    if len(epochs) > 1:
        return None
    quotes = " ".join(
        e.get("quote") or "" for v in values for e in v.get("evidence", [])
    )
    for basis, context in (
        ("coordinate_conditions", conditions),
        ("coordinate_quotes", quotes),
    ):
        tokens = set(
            re.findall(r"\b(?:ICRS|FK[45]|[BJ]\d{4}(?:\.\d+)?)\b", context.upper())
        )
        epoch_labels = set(
            re.findall(
                r"\bepoch\s*[:=]?\s*(J\d{4}(?:\.\d+)?)\b",
                context.upper(),
                re.IGNORECASE,
            )
        )
        if "ICRS" in tokens or gaia_source:
            epoch_labels.update(t for t in tokens if t.startswith("J"))
        if (
            tokens
            - {"ICRS", "FK4", "FK5", "J2000", "J2000.0", "B1950", "B1950.0"}
            - epoch_labels
        ):
            return None
        other_equinoxes = re.findall(
            r"\bequinox\s*[:=]?\s*([BJ]\d{4}(?:\.\d+)?)", context, re.IGNORECASE
        )
        if any(
            eq.upper() not in {"J2000", "J2000.0", "B1950", "B1950.0"}
            for eq in other_equinoxes
        ):
            return None
        if re.search(
            r"\b(?:galactic|ecliptic|supergalactic)\s+(?:reference\s+)?(?:frame|coordinates)\b",
            context,
            re.IGNORECASE,
        ):
            return None
        if re.search(
            r"\b(?:unknown|uncertain|unspecified)\s+(?:reference\s+)?frame\b",
            context,
            re.IGNORECASE,
        ):
            return None
        old = bool(tokens & {"FK4", "B1950", "B1950.0"})
        modern = bool(tokens & {"ICRS", "FK5", "J2000", "J2000.0"})
        if (old and modern) or {"ICRS", "FK5"} <= tokens:
            return None
        if old:
            if not (tokens & {"B1950", "B1950.0"}):
                return None
            return "fk4", "B1950", basis, False
        if "ICRS" in tokens:
            return "icrs", None, basis, False
        if tokens & {"J2000", "J2000.0"}:
            return "fk5", "J2000", basis, False
        if "FK5" in tokens:
            return None
    if gaia_source:
        return "icrs", None, "gaia_coordinate_source", False
    return "icrs", None, "assumed_icrs", True


def _evidence_locations(val: dict[str, Any]) -> set[str]:
    return {e["location"].split(":", 1)[-1] for e in val.get("evidence", [])}


def extract_coordinate(
    star: LiteratureStar,
    standardized: Mapping[tuple[int, int, int], StandardValue],
    *,
    star_index: int,
    allow_coordinate_matching: bool = True,
) -> ParsedCoordinate | None:
    """Pair standardized RA/Dec values for one source record without epoch propagation."""
    if not allow_coordinate_matching:
        return None
    ra_items: list[tuple[dict[str, Any], float]] = []
    dec_items: list[tuple[dict[str, Any], float]] = []

    for qty_idx, qty in enumerate(star.quantities):
        if qty.quantity not in {"ra", "dec"}:
            continue
        for val_idx, val in enumerate(qty.values):
            std = standardized.get((star_index, qty_idx, val_idx))
            if std is None or std.value is None or std.unit != "deg":
                return None
            angle = float(std.value)
            if qty.quantity == "ra":
                if not (0.0 <= angle < 360.0):
                    return None
                ra_items.append((val.model_dump(mode="json", exclude_none=True), angle))
            else:
                if not (-90.0 <= angle <= 90.0):
                    return None
                dec_items.append(
                    (val.model_dump(mode="json", exclude_none=True), angle)
                )

    if not ra_items or not dec_items:
        return None

    ras = [raw for raw, _ in ra_items]
    decs = [raw for raw, _ in dec_items]
    pairs = [
        (ra, dec)
        for ra in ras
        for dec in decs
        if (_evidence_locations(ra) & _evidence_locations(dec))
        or (ra.get("condition") and ra.get("condition") == dec.get("condition"))
    ]
    # Every reported RA and Dec value must participate; never cherry-pick a subset.
    if not pairs or any(
        not any(v is r or v is d for r, d in pairs) for v in [*ras, *decs]
    ):
        return None

    frame_info = _detect_frame([*ras, *decs])
    if frame_info is None:
        return None

    ra_angles = {round(angle, 12) for _, angle in ra_items}
    dec_angles = {round(angle, 12) for _, angle in dec_items}
    if len(ra_angles) != 1 or len(dec_angles) != 1:
        return None

    frame, equinox, basis, assumed = frame_info
    pos = SkyPosition(
        ra_deg=ra_items[0][1],
        dec_deg=dec_items[0][1],
        frame=frame,
        equinox=equinox,
    )
    return ParsedCoordinate(
        position=pos,
        frame_basis=basis,
        frame_assumed=assumed,
        evidence=[*ras, *decs],
    )


def to_skycoord(position: SkyPosition) -> SkyCoord:
    """Construct an Astropy SkyCoord for static frame transformation only."""
    options = {"equinox": position.equinox} if position.equinox else {}
    return SkyCoord(
        position.ra_deg * u.deg,
        position.dec_deg * u.deg,
        frame=position.frame,
        **options,
    )


def separation_arcsec(left: SkyPosition, right: SkyPosition) -> float:
    """Spherical separation in arcsec after static rotation to ICRS (no epoch propagation)."""
    return float(to_skycoord(left).icrs.separation(to_skycoord(right).icrs).arcsec)


def _display_category_rank(label: str) -> int:
    """Rank non-generic display labels by specificity for tie-breaking (lower is better)."""
    if identifier_key(label) is not None or COMPLETE_J_COORD_RE.fullmatch(label):
        return 0
    if SURVEY_LOCAL_HVS_RE.fullmatch(label):
        return 2
    return 1


def choose_display_name(star_nodes: Sequence[tuple[str, LiteratureStar]]) -> str:
    """Select default display_name by per-paper vote count with category tie-breaking."""
    votes: dict[str, set[str]] = defaultdict(set)
    spellings: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    first_fallback: tuple[str, str] | None = None

    for node, star in star_nodes:
        bare = bare_arxiv_from_node(node)
        for name in star_names(star):
            label = " ".join(name.split())
            if not label:
                continue
            if first_fallback is None:
                first_fallback = (label, bare)
            if any(ch.isalpha() for ch in label):
                key = normalized_name(label)
                votes[key].add(bare)
                spellings[key][label].add(bare)

    if not votes:
        assert first_fallback is not None
        earliest_paper = min(
            (bare_arxiv_from_node(n) for n, _ in star_nodes), key=arxiv_sort_key
        )
        return f"{first_fallback[0]} ({earliest_paper})"

    best_spelling = {
        key: min(forms, key=lambda s: (-len(forms[s]), len(s), s))
        for key, forms in spellings.items()
    }
    non_generic = [
        key
        for key, label in best_spelling.items()
        if not GENERIC_LOCAL_LABEL_RE.fullmatch(label)
    ]
    if non_generic:
        winner = min(
            non_generic,
            key=lambda k: (
                -len(votes[k]),
                _display_category_rank(best_spelling[k]),
                len(best_spelling[k]),
                best_spelling[k],
            ),
        )
        return best_spelling[winner]

    # Generic row label fallback appends earliest bare arXiv ID chronologically.
    winner = min(
        votes,
        key=lambda k: (-len(votes[k]), len(best_spelling[k]), best_spelling[k]),
    )
    return f"{best_spelling[winner]} ({min(votes[winner], key=arxiv_sort_key)})"


def slugify_text(text: str) -> str:
    """Convert arbitrary text to a lowercase ASCII filesystem/URL-safe slug."""
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-") or "star"


def assign_slugs(stars: Sequence[tuple[str, Sequence[str]]]) -> list[str]:
    """Assign unique deterministic slugs from `(display_name, member_nodes)` pairs."""
    bases = [slugify_text(display_name) for display_name, _ in stars]
    base_counts: dict[str, int] = defaultdict(int)
    for base in bases:
        base_counts[base] += 1

    candidates: list[str] = []
    for (display_name, members), base in zip(stars, bases, strict=True):
        if base_counts[base] == 1:
            candidates.append(base)
        else:
            earliest = min(
                (bare_arxiv_from_node(m) for m in members), key=arxiv_sort_key
            )
            candidates.append(f"{base}-{slugify_text(earliest)}")

    # Final tie-break if two distinct stars in the exact same paper still collide.
    cand_counts: dict[str, int] = defaultdict(int)
    for cand in candidates:
        cand_counts[cand] += 1
    seen: dict[str, int] = defaultdict(int)
    result: list[str] = []
    for cand in candidates:
        if cand_counts[cand] == 1:
            result.append(cand)
        else:
            seen[cand] += 1
            result.append(cand if seen[cand] == 1 else f"{cand}-{seen[cand]}")
    return result
