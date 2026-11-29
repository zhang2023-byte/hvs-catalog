"""FinalLiteratureResult (extract -> catalog / evaluate) folder contract and safe I/O."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import Field, ValidationError, field_validator, model_validator

from ..science import (
    ARXIV_ID_PATTERN,
    ARXIV_VERSION_PATTERN,
    SHA256_PATTERN,
    ArtifactRef,
    EvidenceAudit,
    LiteratureContribution,
    NonEmptyText,
    RulesFingerprint,
    ScientificModel,
    dump_contribution,
    parse_contribution,
)
from ._fs import (
    StorageError,
    atomic_publish_dir,
    json_bytes,
    read_checked_bytes,
    reject_tree_symlinks,
    safe_paper_dirname,
    sha256_hex,
)

FINAL_RESULT_FORMAT_VERSION = 1

_RUN_FILE = "run.json"
_SCIENCE_FILE = "literature_contribution.json"
_AUDIT_FILE = "evidence_audit.json"

CompletionStatus = Literal["complete", "partial", "failed"]


class PdfProvenance(ScientificModel):
    """Fixed PDF digest and retrieval provenance for one paper delivery."""

    sha256: str = Field(pattern=SHA256_PATTERN)
    origin: dict[str, Any]


class RosterDiagnostics(ScientificModel):
    """Roster completion status and non-fatal diagnostics."""

    status: CompletionStatus
    issues: list[dict[str, Any]]
    rejected: dict[str, list[dict[str, Any]]]


class StarDiagnostics(ScientificModel):
    """Per-star extraction completion status and non-fatal diagnostics."""

    roster_index: int = Field(ge=0)
    result_index: int = Field(ge=0)
    status: CompletionStatus
    issues: list[dict[str, Any]]
    rejected: dict[str, list[dict[str, Any]]]


class FinalRun(ScientificModel):
    """Self-sufficient delivery manifest (`run.json`, format version 1)."""

    format_version: Literal[1] = FINAL_RESULT_FORMAT_VERSION
    arxiv_id: str = Field(pattern=ARXIV_ID_PATTERN)
    arxiv_version: str = Field(pattern=ARXIV_VERSION_PATTERN)
    completion: CompletionStatus
    software_version: NonEmptyText
    rules: RulesFingerprint
    pdf: PdfProvenance
    roster: RosterDiagnostics
    stars: list[StarDiagnostics]
    result_ref: ArtifactRef | None = None
    evidence_audit_ref: ArtifactRef | None = None
    error: NonEmptyText | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _reject_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit absent fields instead of using null.")
        return value

    @model_validator(mode="after")
    def _check_completion_shape(self) -> Self:
        if self.completion == "failed":
            if self.result_ref is not None or self.evidence_audit_ref is not None:
                raise ValueError(
                    "Failed deliveries must not include result_ref or evidence_audit_ref."
                )
            if self.stars:
                raise ValueError("Failed deliveries must have an empty stars list.")
            if self.error is None:
                raise ValueError(
                    "Failed deliveries must include a non-empty error summary."
                )
        else:
            if self.result_ref is None or self.evidence_audit_ref is None:
                raise ValueError(
                    "Complete or partial deliveries require result_ref and evidence_audit_ref."
                )
            if (self.result_ref.path, self.evidence_audit_ref.path) != (
                _SCIENCE_FILE,
                _AUDIT_FILE,
            ):
                raise ValueError(
                    "Delivery references must name sibling literature_contribution.json and evidence_audit.json."
                )
            if self.error is not None:
                raise ValueError(
                    "Complete or partial deliveries must not set the top-level error field."
                )
        return self


@dataclass(frozen=True)
class LoadedFinalResult:
    """Verified FinalLiteratureResult handle returned by read/write operations."""

    folder: Path
    run: FinalRun
    contribution: LiteratureContribution | None
    audit: EvidenceAudit | None
    science_bytes: bytes | None
    audit_bytes: bytes | None


def final_result_dir(root: Path, arxiv_id: str) -> Path:
    """Compute the per-paper delivery folder path under a results root."""
    return Path(root) / safe_paper_dirname(arxiv_id)


def _check_cross_file_agreement(
    run: FinalRun,
    contribution: LiteratureContribution,
    audit: EvidenceAudit,
) -> None:
    if (
        contribution.metadata.arxiv_id != run.arxiv_id
        or contribution.metadata.version != run.arxiv_version
        or audit.metadata.arxiv_id != run.arxiv_id
        or audit.metadata.arxiv_version != run.arxiv_version
        or audit.metadata.result_ref != run.result_ref
    ):
        raise StorageError(
            "Final literature_contribution.json or evidence_audit.json disagrees with run.json."
        )


def write_final_result(
    folder: Path,
    *,
    arxiv_id: str,
    arxiv_version: str,
    completion: CompletionStatus,
    software_version: str,
    rules: RulesFingerprint,
    pdf: PdfProvenance,
    roster: RosterDiagnostics,
    stars: list[StarDiagnostics],
    contribution: LiteratureContribution | None = None,
    audit: EvidenceAudit | None = None,
    error: str | None = None,
) -> LoadedFinalResult:
    """Validate one paper's final extraction delivery and publish it atomically."""
    science_bytes: bytes | None = None
    audit_bytes: bytes | None = None
    result_ref: ArtifactRef | None = None
    audit_ref: ArtifactRef | None = None

    if completion == "failed":
        if contribution is not None or audit is not None:
            raise StorageError(
                "Failed deliveries must not include contribution or audit documents."
            )
    else:
        if contribution is None or audit is None:
            raise StorageError(
                "Complete or partial deliveries require both contribution and audit documents."
            )
        try:
            science_bytes = dump_contribution(contribution).encode("utf-8")
            validated_audit = EvidenceAudit.model_validate(
                audit.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise StorageError(f"Invalid scientific or audit payload: {exc}") from exc
        audit_bytes = json_bytes(validated_audit.model_dump(mode="json"))
        result_ref = ArtifactRef(path=_SCIENCE_FILE, sha256=sha256_hex(science_bytes))
        audit_ref = ArtifactRef(path=_AUDIT_FILE, sha256=sha256_hex(audit_bytes))
        audit = validated_audit

    run_fields: dict[str, Any] = {
        "format_version": FINAL_RESULT_FORMAT_VERSION,
        "arxiv_id": arxiv_id,
        "arxiv_version": arxiv_version,
        "completion": completion,
        "software_version": software_version,
        "rules": rules,
        "pdf": pdf,
        "roster": roster,
        "stars": stars,
    }
    if result_ref is not None:
        run_fields["result_ref"] = result_ref
    if audit_ref is not None:
        run_fields["evidence_audit_ref"] = audit_ref
    if error is not None:
        run_fields["error"] = error

    try:
        run = FinalRun(**run_fields)
    except ValidationError as exc:
        raise StorageError(f"Invalid FinalRun metadata: {exc}") from exc

    if contribution is not None and audit is not None:
        _check_cross_file_agreement(run, contribution, audit)

    run_bytes = json_bytes(run.model_dump(mode="json", exclude_none=True))
    target = Path(folder)

    def _populate(staging: Path) -> None:
        if science_bytes is not None and audit_bytes is not None:
            (staging / _SCIENCE_FILE).write_bytes(science_bytes)
            (staging / _AUDIT_FILE).write_bytes(audit_bytes)
        (staging / _RUN_FILE).write_bytes(run_bytes)

    atomic_publish_dir(target, _populate)
    return LoadedFinalResult(
        folder=target,
        run=run,
        contribution=contribution,
        audit=audit,
        science_bytes=science_bytes,
        audit_bytes=audit_bytes,
    )


def read_final_result(folder: Path, *, allow_failed: bool = True) -> LoadedFinalResult:
    """Read and fully verify a FinalLiteratureResult folder from disk."""
    target = Path(folder)
    reject_tree_symlinks(target)

    entries = {entry.name for entry in target.iterdir()}
    if _RUN_FILE not in entries:
        raise StorageError(f"Missing required {_RUN_FILE} in {target}")
    if not (target / _RUN_FILE).is_file():
        raise StorageError(f"Expected a regular file for {_RUN_FILE} in {target}")

    try:
        run = FinalRun.model_validate_json((target / _RUN_FILE).read_bytes())
    except ValidationError as exc:
        raise StorageError(f"Invalid {_RUN_FILE}: {exc}") from exc

    if run.completion == "failed":
        if entries != {_RUN_FILE}:
            raise StorageError(
                "A failed delivery directory must contain only run.json."
            )
        if not allow_failed:
            raise StorageError(
                f"Paper {run.arxiv_id} has completion='failed' and cannot be consumed here."
            )
        return LoadedFinalResult(
            folder=target,
            run=run,
            contribution=None,
            audit=None,
            science_bytes=None,
            audit_bytes=None,
        )

    expected_files = {_RUN_FILE, _SCIENCE_FILE, _AUDIT_FILE}
    if entries != expected_files:
        raise StorageError(
            "A complete or partial delivery directory must contain exactly run.json, "
            "literature_contribution.json, and evidence_audit.json."
        )
    assert run.result_ref is not None and run.evidence_audit_ref is not None

    science_bytes = read_checked_bytes(
        target / _SCIENCE_FILE, run.result_ref.sha256, _SCIENCE_FILE
    )
    audit_bytes = read_checked_bytes(
        target / _AUDIT_FILE, run.evidence_audit_ref.sha256, _AUDIT_FILE
    )

    try:
        contribution = parse_contribution(science_bytes)
        audit = EvidenceAudit.model_validate_json(audit_bytes)
    except ValidationError as exc:
        raise StorageError(f"Invalid delivery payload: {exc}") from exc

    _check_cross_file_agreement(run, contribution, audit)
    return LoadedFinalResult(
        folder=target,
        run=run,
        contribution=contribution,
        audit=audit,
        science_bytes=science_bytes,
        audit_bytes=audit_bytes,
    )
