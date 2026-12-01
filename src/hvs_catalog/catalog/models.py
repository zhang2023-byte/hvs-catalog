"""Strict format_version=1 data models and deterministic JSON helpers for hvs_catalog.catalog."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..science import (
    ARXIV_ID_PATTERN,
    ARXIV_VERSION_PATTERN,
    SHA256_PATTERN,
    ArtifactRef,
    EvidenceList,
    LiteratureIdentifier,
    LiteratureValue,
    NonEmptyText,
    QuantityId,
    RulesFingerprint,
)

CATALOG_FORMAT_VERSION = 1
SELECTION_FORMAT_VERSION = 1
REVIEW_FORMAT_VERSION = 1
SIMBAD_CACHE_FORMAT_VERSION = 1
QUEUE_FORMAT_VERSION = 1

Digest = Annotated[str, Field(pattern=SHA256_PATTERN)]
PaperKey = Annotated[str, Field(pattern=r"^.+v[1-9][0-9]*$")]
SourceNode = Annotated[str, Field(pattern=r"^.+v[1-9][0-9]*#/stars/(0|[1-9][0-9]*)$")]
ValuePath = Annotated[
    str, Field(pattern=r"^/stars/[0-9]+/quantities/[0-9]+/values/[0-9]+$")
]
CorrectionPath = Annotated[
    str,
    Field(
        pattern=r"^.+v[1-9][0-9]*#/stars/[0-9]+/(identifiers/[0-9]+|quantities/[0-9]+/values/[0-9]+)$"
    ),
]
Approval = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2} \S")]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]


class CatalogError(ValueError):
    """Raised when catalog input, review, SIMBAD cache, build, or verification fails."""


class CatalogModel(BaseModel):
    """Base strict model for catalog contracts."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def canonical_sha256(value: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", exclude_none=True)
    raw = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value: Any) -> bytes:
    """Serialize a JSON-compatible payload deterministically as UTF-8 bytes."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", exclude_none=True)
    return (
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write bytes atomically via a sibling temp file and os.replace, refusing symlinks."""
    if target.is_symlink():
        raise CatalogError(f"Symbolic link is forbidden: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def paper_of_node(node: str) -> str:
    """Return the versioned paper key (`<arxiv_id><version>`) from a source node or path."""
    return node.split("#", 1)[0]


def source_node_of_item(paper_key: str, path: str) -> str:
    """Get the object containing a paper-relative identifier or value path."""
    _, index, _ = path.removeprefix("/").split("/", 2)
    return f"{paper_key}#/stars/{int(index)}"


def parse_source_node(node: str) -> tuple[str, int]:
    """Split `<paper_key>#/stars/<index>` into `(paper_key, star_index)`."""
    paper_key, idx_str = node.split("#/stars/", 1)
    return paper_key, int(idx_str)


def format_compact_json(value: Any, indent: int = 0, width: int = 100) -> str:
    """Format valid JSON keeping scalar-only records compact on one line."""
    inline = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if not isinstance(value, (dict, list)) or not value:
        return inline
    children = value.values() if isinstance(value, dict) else value
    if len(inline) + indent <= width or all(
        not isinstance(child, (dict, list)) for child in children
    ):
        return inline
    pad = " " * (indent + 2)
    if isinstance(value, dict):
        lines = [
            f"{pad}{json.dumps(k, ensure_ascii=False)}: "
            f"{format_compact_json(v, indent + 2, width)}"
            for k, v in value.items()
        ]
        return "{\n" + ",\n".join(lines) + "\n" + (" " * indent) + "}"
    lines = [f"{pad}{format_compact_json(v, indent + 2, width)}" for v in value]
    return "[\n" + ",\n".join(lines) + "\n" + (" " * indent) + "]"


# --- Selection ---


class SelectedPaper(CatalogModel):
    """Frozen reference to one verified FinalLiteratureResult paper folder."""

    folder: NonEmptyText
    arxiv_id: str = Field(pattern=ARXIV_ID_PATTERN)
    arxiv_version: str = Field(pattern=ARXIV_VERSION_PATTERN)
    completion: Literal["complete", "partial"]
    run_sha256: Digest
    science_sha256: Digest
    audit_sha256: Digest
    pdf_sha256: Digest


class CatalogSelection(CatalogModel):
    """Immutable list of paper results selected for a catalog build."""

    format_version: Literal[1] = SELECTION_FORMAT_VERSION
    results_root: NonEmptyText
    papers: list[SelectedPaper] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_arxiv_ids(self) -> Self:
        ids = [p.arxiv_id for p in self.papers]
        if len(ids) != len(set(ids)):
            raise ValueError("Select at most one version per bare arXiv ID.")
        return self


# --- Units & Coordinates ---


class StandardValue(CatalogModel):
    """Deterministic standard-unit derivation preserving reported decimal precision."""

    unit: Literal["km/s", "kpc", "deg", "mas", "mas/yr", "1"]
    value: str | None = None
    error: str | None = None
    lower_error: str | None = None
    upper_error: str | None = None
    lower_bound: str | None = None
    upper_bound: str | None = None
    lower_inclusive: bool | None = None
    upper_inclusive: bool | None = None
    approximate: bool = False


class SkyPosition(CatalogModel):
    """Parsed celestial coordinate in a known or explicitly marked reference frame."""

    ra_deg: float = Field(ge=0.0, lt=360.0)
    dec_deg: float = Field(ge=-90.0, le=90.0)
    frame: Literal["icrs", "fk5", "fk4"] = "icrs"
    equinox: Literal["J2000", "B1950"] | None = None


# --- Four-File Human Review (`catalog-review/`) ---


class PaperBinding(CatalogModel):
    """Uniform SHA-256 anchor for one versioned paper."""

    paper: PaperKey
    science_sha256: Digest | None = None
    pdf_sha256: Digest | None = None


class ReviewBindings(CatalogModel):
    """`bindings.json`: hash anchor table shared across all review files."""

    format_version: Literal[1] = REVIEW_FORMAT_VERSION
    papers: list[PaperBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_papers(self) -> Self:
        keys = [p.paper for p in self.papers]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate paper entry in bindings.json.")
        return self


class ValueException(CatalogModel):
    """One non-`own` value attribution exception tied to its original index path."""

    path: ValuePath
    attribution: Literal["cited", "mismatch"]
    reason: NonEmptyText


class AttributionPaper(CatalogModel):
    """Approved value decisions with explicit whole-paper or partial coverage."""

    paper: PaperKey
    approved: Approval | None = None
    note: NonEmptyText | None = None
    exceptions: list[ValueException] = Field(default_factory=list)
    complete: bool = Field(default=True, strict=True, exclude_if=lambda value: value)
    reviewed_own: dict[ValuePath, NonEmptyText] = Field(
        default_factory=dict, exclude_if=lambda paths: not paths
    )

    @model_validator(mode="after")
    def _unique_paths(self) -> Self:
        paths = [e.path for e in self.exceptions]
        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate value exception path in attributions.json.")
        if self.reviewed_own.keys() & set(paths):
            raise ValueError("A reviewed own value cannot also have an exception.")
        return self


class ReviewAttributions(CatalogModel):
    """`attributions.json`: pure value attribution review."""

    format_version: Literal[1] = REVIEW_FORMAT_VERSION
    method: NonEmptyText
    approved: Approval
    papers: list[AttributionPaper] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_papers(self) -> Self:
        keys = [p.paper for p in self.papers]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate paper entry in attributions.json.")
        return self


class ReviewEvidence(CatalogModel):
    """Evidence citation supporting an identity decision."""

    paper: PaperKey
    location: NonEmptyText
    quote: NonEmptyText | None = None


class IdentityDecision(CatalogModel):
    """One human identity decision (`merge`, `separate`, `name`, or `simbad`)."""

    id: NonEmptyText
    type: Literal["merge", "separate", "name", "simbad"]
    label: NonEmptyText | None = None
    groups: list[list[SourceNode]] = Field(min_length=1)
    display_name: NonEmptyText | None = None
    aliases: list[NonEmptyText] = Field(default_factory=list)
    action: Literal["approve", "reject"] | None = None
    main_id: NonEmptyText | None = None
    unresolved: bool = False
    responses: dict[Digest, Digest] = Field(default_factory=dict)
    reason: NonEmptyText
    evidence: list[ReviewEvidence] = Field(min_length=1)
    approved: Approval

    @model_validator(mode="after")
    def _check_coherent(self) -> Self:
        nodes = [n for g in self.groups for n in g]
        if any(not g for g in self.groups) or len(nodes) != len(set(nodes)):
            raise ValueError("Decision groups must be non-empty and disjoint.")
        affected_papers = {n.split("#", 1)[0] for n in nodes}
        if any(e.paper not in affected_papers for e in self.evidence):
            raise ValueError("Decision evidence must cite an affected paper version.")
        if self.type in {"merge", "separate"} and len(self.groups) < 2:
            raise ValueError(
                "Merge and separate decisions require at least two groups."
            )
        if self.type in {"name", "simbad"} and len(self.groups) != 1:
            raise ValueError("Name and SIMBAD decisions target exactly one group.")
        if self.type == "name":
            if not self.display_name or not self.display_name.strip():
                raise ValueError("Name decision requires a non-empty display_name.")
            if len(set(self.aliases)) != len(self.aliases):
                raise ValueError("Display aliases must be unique.")
        else:
            if self.display_name is not None or self.aliases:
                raise ValueError("Only name decisions may set display_name or aliases.")
        if self.type == "simbad":
            if self.action is None:
                raise ValueError(
                    "SIMBAD decision requires action='approve' or 'reject'."
                )
            if self.action == "approve":
                if self.main_id is None:
                    raise ValueError("SIMBAD approve decision requires main_id.")
                if self.unresolved:
                    raise ValueError("SIMBAD approve decision cannot be unresolved.")
            else:
                if self.main_id is not None:
                    raise ValueError("SIMBAD reject decision must not set main_id.")
        else:
            if self.action is not None or self.main_id is not None or self.responses:
                raise ValueError(
                    "Only SIMBAD decisions may set action, main_id, or responses."
                )
        if self.unresolved and self.type not in {"separate", "simbad"}:
            raise ValueError(
                "Only separate or SIMBAD reject decisions may set unresolved."
            )
        return self


class ReviewIdentity(CatalogModel):
    """`identity.json`: manual grouping, naming, and SIMBAD decisions."""

    format_version: Literal[1] = REVIEW_FORMAT_VERSION
    decisions: list[IdentityDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [d.id for d in self.decisions]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate decision id in identity.json.")
        return self


class CorrectionEvidence(CatalogModel):
    """Fixed-PDF citation supporting a transcription correction or withdrawal."""

    page: int = Field(ge=1)
    location: NonEmptyText
    quote: NonEmptyText


class CorrectionDecision(CatalogModel):
    """One fixed-PDF transcription edit or hallucinated value withdrawal."""

    id: NonEmptyText
    label: NonEmptyText | None = None
    path: CorrectionPath
    action: Literal["edit", "withdraw"]
    allow_coordinate_matching: bool = Field(
        default=True, strict=True, exclude_if=lambda enabled: enabled
    )
    change: dict[str, list[Any]] | None = None
    evidence: list[CorrectionEvidence] = Field(min_length=1)
    reason: NonEmptyText
    approved: Approval

    @model_validator(mode="after")
    def _check_action(self) -> Self:
        if self.action == "edit":
            if not self.change and self.allow_coordinate_matching:
                raise ValueError("Correction edit requires a non-empty change map.")
            for field, pair in (self.change or {}).items():
                if (
                    field in {"evidence", "source"}
                    or len(pair) != 2
                    or pair[0] == pair[1]
                ):
                    raise ValueError(
                        "Each change entry must be a differing [extracted, corrected] pair "
                        "and cannot modify evidence or source."
                    )
        else:
            if self.change is not None:
                raise ValueError("Correction withdraw must not include a change map.")
            if "/identifiers/" in self.path:
                raise ValueError(
                    "Only a quantity value can be withdrawn, not an identifier."
                )
        return self


class ObjectExclusion(CatalogModel):
    """A fixed-PDF decision to omit one extracted object from the catalog."""

    id: NonEmptyText
    node: SourceNode
    reason: NonEmptyText
    evidence: list[CorrectionEvidence] = Field(min_length=1)
    approved: Approval


class BoundObjectExclusion(ObjectExclusion):
    """Exclusion provenance retained in the published paper index."""

    science_sha256: Digest
    pdf_sha256: Digest


class ReviewCorrections(CatalogModel):
    """`corrections.json`: fixed-PDF transcription corrections."""

    format_version: Literal[1] = REVIEW_FORMAT_VERSION
    corrections: list[CorrectionDecision] = Field(default_factory=list)
    excluded_objects: list[ObjectExclusion] = Field(
        default_factory=list, exclude_if=lambda exclusions: not exclusions
    )

    @model_validator(mode="after")
    def _unique_ids_and_paths(self) -> Self:
        ids = [c.id for c in self.corrections] + [e.id for e in self.excluded_objects]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate correction id in corrections.json.")
        nodes = {e.node for e in self.excluded_objects}
        if len(nodes) != len(self.excluded_objects):
            raise ValueError("Multiple exclusions target the same source object.")
        paths = [c.path for c in self.corrections]
        correction_nodes = {source_node_of_item(*path.split("#", 1)) for path in paths}
        if nodes & correction_nodes:
            raise ValueError("A correction targets an excluded source object.")
        if len(paths) != len(set(paths)):
            raise ValueError("Conflicting corrections targeting the same source path.")
        return self


class AppliedCorrection(CatalogModel):
    """Marker placed on a corrected stellar identifier or quantity value."""

    decision: NonEmptyText
    evidence: list[CorrectionEvidence] = Field(min_length=1)


# --- SIMBAD Cache & Presentation ---


class SimbadQuery(CatalogModel):
    """One reusable SIMBAD TAP query (identifier or 5-arcsec cone search)."""

    method: Literal["identifier", "coordinates"]
    identifier: NonEmptyText | None = None
    position: SkyPosition | None = None
    radius_arcsec: float | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if self.method == "identifier":
            if (
                self.identifier is None
                or self.position is not None
                or self.radius_arcsec is not None
            ):
                raise ValueError("Identifier query requires identifier only.")
        else:
            if self.position is None or self.identifier is not None:
                raise ValueError("Coordinate query requires position only.")
            if self.radius_arcsec is None:
                self.radius_arcsec = 5.0
            elif self.radius_arcsec != 5.0:
                raise ValueError("Coordinate search radius must be 5.0 arcsec.")
        return self


class SimbadCandidate(CatalogModel):
    """One parsed SIMBAD object returned by TAP basic + ids + flux tables."""

    main_id: NonEmptyText
    aliases: list[str] = Field(default_factory=list)
    position: SkyPosition | None = None
    fields: dict[str, dict[str, Any]] = Field(default_factory=dict)
    photometry: list[dict[str, Any]] = Field(default_factory=list)


class SimbadResponse(CatalogModel):
    """Frozen response stored inside `simbad-cache/<query_key>.json`."""

    query: SimbadQuery
    queried_at: NonEmptyText
    client_version: NonEmptyText
    service_version: str | None = None
    candidates: list[SimbadCandidate] = Field(default_factory=list)
    raw_response: list[str] | str = Field(default_factory=list)
    error: str | None = None


class CachedSimbadFile(CatalogModel):
    """On-disk envelope for a cached SIMBAD response."""

    format_version: Literal[1] = SIMBAD_CACHE_FORMAT_VERSION
    sha256: Digest
    response: SimbadResponse


class SimbadValue(CatalogModel):
    value: Any = None
    unit: str | None = None


class SimbadEllipse(CatalogModel):
    major: SimbadValue | None = None
    minor: SimbadValue | None = None
    angle: SimbadValue | None = None


class SimbadMeasurement(CatalogModel):
    value: Any = None
    unit: str | None = None
    error: Any = None
    error_unit: str | None = None
    quality: str | None = None
    bibcode: str | None = None
    wavelength: str | None = None


class SimbadCoordinates(CatalogModel):
    ra: SimbadValue | None = None
    dec: SimbadValue | None = None
    frame: str | None = None
    equinox: str | None = None
    error_ellipse: SimbadEllipse | None = None
    quality: str | None = None
    bibcode: str | None = None
    wavelength: str | None = None


class SimbadProperMotion(CatalogModel):
    ra_cosdec: SimbadValue | None = None
    dec: SimbadValue | None = None
    error_ellipse: SimbadEllipse | None = None
    quality: str | None = None
    bibcode: str | None = None
    wavelength: str | None = None


class SimbadVelocity(CatalogModel):
    radial_velocity: SimbadValue | None = None
    redshift: SimbadValue | None = None
    reported_as: str | None = None
    error: SimbadValue | None = None
    nature: str | None = None
    quality: str | None = None
    bibcode: str | None = None
    wavelength: str | None = None


class SimbadPhotometry(SimbadMeasurement):
    band: NonEmptyText
    system: str | None = None
    additional_fields: dict[str, Any] | None = None


class SimbadScience(CatalogModel):
    """Structured SIMBAD science projection without rounding or unit conversion."""

    main_id: NonEmptyText
    aliases: list[str] | None = None
    object_type: str | None = None
    coordinates: SimbadCoordinates | None = None
    proper_motion: SimbadProperMotion | None = None
    parallax: SimbadMeasurement | None = None
    velocity: SimbadVelocity | None = None
    spectral_type: SimbadMeasurement | None = None
    photometry: list[SimbadPhotometry] | None = None
    additional_fields: dict[str, Any] | None = None


class SimbadCoordinateMatch(CatalogModel):
    source_record: SourceNode
    separation_arcsec: float
    radius_arcsec: float = 5.0
    candidate_count: int | None = None
    assumed_frame: str | None = None


class SimbadMatchSummary(CatalogModel):
    identifiers: list[str] | None = None
    coordinates: list[SimbadCoordinateMatch] | None = None
    candidates: list[str] | None = None


SimbadStatus = Literal[
    "not_queried", "matched", "not_found", "ambiguous", "conflict", "failed"
]
SimbadMethod = Literal["identifier", "coordinates", "review"]


class SimbadSummary(CatalogModel):
    """Compact SIMBAD summary stored inside `stars/<slug>.json`."""

    status: SimbadStatus
    method: SimbadMethod | None = None
    selected: SimbadScience | None = None
    reason: str | None = None
    match: SimbadMatchSummary | None = None
    last_queried_at: str | None = None


class PublishedSimbad(CatalogModel):
    """Complete SIMBAD trace stored inside `provenance/<slug>_provenance.json`."""

    status: SimbadStatus
    method: SimbadMethod | None = None
    selected: SimbadCandidate | None = None
    reason: str | None = None
    queries: list[dict[str, Any]] = Field(default_factory=list)
    matches: list[dict[str, Any]] = Field(default_factory=list)
    alternatives: list[SimbadCandidate] = Field(default_factory=list)
    bindings: list[dict[str, Any]] = Field(default_factory=list)


# --- Released Catalog (`format_version: 1`) ---


class CatalogCounts(CatalogModel):
    papers: int = Field(ge=0)
    stars: int = Field(ge=0)
    source_records: int = Field(ge=0)
    values: int = Field(ge=0)


class CatalogManifest(CatalogModel):
    """`manifest.json` (`format_version: 1`)."""

    format_version: Literal[1] = CATALOG_FORMAT_VERSION
    data_version: NonEmptyText
    software_version: NonEmptyText
    rules: RulesFingerprint
    counts: CatalogCounts
    input_fingerprint: Digest
    simbad_fingerprint: Digest
    papers: ArtifactRef
    stars: ArtifactRef


class PaperEntry(CatalogModel):
    """One paper entry in `papers/index.json`."""

    science: ArtifactRef
    audit: ArtifactRef
    original_audit_sha256: Digest
    pdf_url: NonEmptyText
    pdf_sha256: Digest
    pdf_origin: dict[str, Any]
    incomplete: dict[str, Any] | None = None
    excluded_objects: list[BoundObjectExclusion] = Field(
        default_factory=list, exclude_if=lambda exclusions: not exclusions
    )


class PaperIndex(CatalogModel):
    """`papers/index.json` (`format_version: 1`)."""

    format_version: Literal[1] = CATALOG_FORMAT_VERSION
    papers: dict[PaperKey, PaperEntry]


class StarEntry(CatalogModel):
    """One star entry in `stars/index.json` (no sequential catalog_id)."""

    slug: Slug
    display_name: NonEmptyText
    file: ArtifactRef


class StarIndex(CatalogModel):
    """`stars/index.json` (`format_version: 1`)."""

    format_version: Literal[1] = CATALOG_FORMAT_VERSION
    stars: list[StarEntry]


class StarSource(CatalogModel):
    """Embedded source paper metadata and record pointers inside `stars/<slug>.json`."""

    title: NonEmptyText
    authors: list[NonEmptyText]
    pdf_url: NonEmptyText
    records: list[str] = Field(min_length=1)


class CatalogIdentifier(CatalogModel):
    value: NonEmptyText
    evidence: EvidenceList
    source: PaperKey
    correction: AppliedCorrection | None = None


class CatalogContributionType(CatalogModel):
    value: Literal["candidates_found", "follow_up"]
    evidence: EvidenceList
    source: PaperKey


class CatalogValue(CatalogModel):
    value: str | None = None
    error: str | None = None
    lower_error: str | None = None
    upper_error: str | None = None
    lower_bound: str | None = None
    upper_bound: str | None = None
    lower_inclusive: bool | None = None
    upper_inclusive: bool | None = None
    unit: str | None = None
    condition: str | None = None
    evidence: EvidenceList
    source: PaperKey
    correction: AppliedCorrection | None = None
    attribution: Literal["own", "cited", "mismatch"] = "own"
    attribution_reason: str | None = None
    standard: StandardValue | None = None


class CatalogQuantity(CatalogModel):
    quantity: QuantityId
    values: list[CatalogValue] = Field(min_length=1)


class StarRecord(CatalogModel):
    """Published `stars/<slug>.json` (`format_version: 1`)."""

    format_version: Literal[1] = CATALOG_FORMAT_VERSION
    data_version: NonEmptyText
    slug: Slug
    display_name: NonEmptyText
    aliases: list[NonEmptyText] = Field(default_factory=list)
    sources: dict[PaperKey, StarSource]
    identifiers: list[CatalogIdentifier] = Field(min_length=1)
    contribution_types: list[CatalogContributionType] = Field(min_length=1)
    quantities: list[CatalogQuantity] = Field(default_factory=list)
    simbad: SimbadSummary
    provenance: ArtifactRef
    warnings: list[str] = Field(default_factory=list)


class IdentifierAssociation(CatalogModel):
    method: Literal["identifier"] = "identifier"
    identifier: NonEmptyText
    nodes: list[SourceNode] = Field(min_length=2)
    accepted: Literal[True] = True


class IdentityLink(CatalogModel):
    method: Literal["identifier", "coordinates", "review"]
    left: SourceNode
    right: str
    accepted: bool = True
    details: dict[str, Any] = Field(default_factory=dict)


class AppliedIdentityDecision(CatalogModel):
    """Bound identity decision preserved verbatim in `provenance/<slug>_provenance.json`."""

    id: NonEmptyText
    type: Literal["merge", "separate", "name", "simbad"]
    groups: list[list[SourceNode]] = Field(min_length=1)
    papers: dict[PaperKey, Digest]
    responses: dict[Digest, Digest] = Field(default_factory=dict)
    display_name: str | None = None
    aliases: list[str] = Field(default_factory=list)
    action: Literal["approve", "reject"] | None = None
    main_id: str | None = None
    unresolved: bool = False
    reason: NonEmptyText
    evidence: list[ReviewEvidence] = Field(min_length=1)
    approved_by: NonEmptyText
    approved_on: date


class AppliedCorrectionDecision(CatalogModel):
    """Bound PDF correction with full original and replacement items in provenance."""

    id: NonEmptyText
    type: Literal["correct"] = "correct"
    action: Literal["edit", "withdraw"]
    allow_coordinate_matching: bool = Field(
        default=True, strict=True, exclude_if=lambda enabled: enabled
    )
    paper: PaperKey
    science_sha256: Digest
    pdf_sha256: Digest
    path: str
    original: dict[str, Any]
    replacement: dict[str, Any] | None = None
    evidence: list[CorrectionEvidence] = Field(min_length=1)
    reason: NonEmptyText
    approved_by: NonEmptyText
    approved_on: date

    @model_validator(mode="after")
    def _validate_items(self) -> Self:
        model = (
            LiteratureIdentifier if "/identifiers/" in self.path else LiteratureValue
        )
        model.model_validate(self.original)
        if self.replacement is not None:
            model.model_validate(self.replacement)
        return self


ProvenanceDecision = Annotated[
    AppliedIdentityDecision | AppliedCorrectionDecision,
    Field(discriminator="type"),
]


class StarProvenance(CatalogModel):
    """Published `provenance/<slug>_provenance.json` (`format_version: 1`)."""

    format_version: Literal[1] = CATALOG_FORMAT_VERSION
    data_version: NonEmptyText
    slug: Slug
    associations: list[IdentifierAssociation | IdentityLink] = Field(
        default_factory=list
    )
    review_decisions: list[ProvenanceDecision] = Field(default_factory=list)
    simbad: PublishedSimbad


# --- Review Queue (`<output>.queue.json`) ---


class QueueCounts(CatalogModel):
    pending: int = Field(ge=0)
    unresolved: int = Field(ge=0)
    resolved: int = Field(ge=0)


class UnstandardizedValue(CatalogModel):
    paper: PaperKey
    path: ValuePath
    quantity: QuantityId
    value: str | None = None
    unit: str | None = None
    reason: NonEmptyText


class QueueDiagnostics(CatalogModel):
    unstandardized_values: list[UnstandardizedValue] = Field(default_factory=list)


class ReviewQueue(CatalogModel):
    """Working review queue written beside the published catalog, never inside it."""

    format_version: Literal[1] = QUEUE_FORMAT_VERSION
    review_fingerprint: Digest
    counts: QueueCounts
    items: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: QueueDiagnostics = Field(default_factory=QueueDiagnostics)


__all__ = [
    "CATALOG_FORMAT_VERSION",
    "QUEUE_FORMAT_VERSION",
    "REVIEW_FORMAT_VERSION",
    "SELECTION_FORMAT_VERSION",
    "SIMBAD_CACHE_FORMAT_VERSION",
    "AppliedCorrection",
    "AppliedCorrectionDecision",
    "AppliedIdentityDecision",
    "AttributionPaper",
    "CachedSimbadFile",
    "CatalogContributionType",
    "CatalogCounts",
    "CatalogError",
    "CatalogIdentifier",
    "CatalogManifest",
    "CatalogModel",
    "CatalogQuantity",
    "CatalogSelection",
    "CatalogValue",
    "CorrectionDecision",
    "CorrectionEvidence",
    "IdentifierAssociation",
    "IdentityDecision",
    "IdentityLink",
    "PaperBinding",
    "PaperEntry",
    "PaperIndex",
    "ProvenanceDecision",
    "PublishedSimbad",
    "QueueCounts",
    "QueueDiagnostics",
    "ReviewAttributions",
    "ReviewBindings",
    "ReviewCorrections",
    "ReviewEvidence",
    "ReviewIdentity",
    "ReviewQueue",
    "SelectedPaper",
    "SimbadCandidate",
    "SimbadCoordinateMatch",
    "SimbadCoordinates",
    "SimbadEllipse",
    "SimbadMatchSummary",
    "SimbadMeasurement",
    "SimbadMethod",
    "SimbadPhotometry",
    "SimbadProperMotion",
    "SimbadQuery",
    "SimbadResponse",
    "SimbadScience",
    "SimbadStatus",
    "SimbadSummary",
    "SimbadValue",
    "SimbadVelocity",
    "SkyPosition",
    "StandardValue",
    "StarEntry",
    "StarIndex",
    "StarProvenance",
    "StarRecord",
    "StarSource",
    "UnstandardizedValue",
    "ValueException",
    "atomic_write_bytes",
    "canonical_sha256",
    "format_compact_json",
    "json_bytes",
    "paper_of_node",
    "parse_source_node",
]
