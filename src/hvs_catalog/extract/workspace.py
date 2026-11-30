"""Pure-filesystem extraction workspace, resumable per-paper staging, and concurrent scheduler."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..science import (
    ArtifactRef,
    AuditMetadata,
    EvidenceAudit,
    LiteratureMetadata,
    LiteratureQuantity,
    audit_quotes,
    dump_contribution,
    load_rules,
)
from ..storage import (
    CompletionStatus,
    LoadedFinalResult,
    LoadedPreparedPaper,
    PdfProvenance,
    RosterDiagnostics,
    StarDiagnostics,
    StorageError,
    final_result_dir,
    prepared_paper_dir,
    read_final_result,
    read_prepared_paper,
    safe_paper_dirname,
    write_final_result,
)
from ._io import (
    atomic_write_bytes,
    atomic_write_json,
    sha256_bytes,
    try_lock_file,
    unlock_file,
)
from .config import (
    ExtractionConfig,
    StepName,
    resolve_credential,
)
from .prompts import (
    PaperMaterial,
    PreparedStageRequest,
    build_paper_material,
    build_stage_request,
    prompts_sha256,
)
from .rate_limit import Clock, LlmRateLimiter, SystemClock
from .schemas import RosterStar
from .transport import (
    LlmTransport,
    OpenAIChatTransport,
    TransportOutcome,
    is_auth_circuit_break,
    is_proven_unsent,
    network_retry_allowed,
)
from .validation import (
    FORMAT_ERRORS,
    SubmissionCheck,
    assemble_contribution,
    build_correction_messages,
    check_quantities_message,
    check_roster_message,
    select_quantities_partial,
    select_roster_partial,
)

ExtractionScope = Literal["full", "roster"]

_REQUEST_FILE_RE = re.compile(r"^r(\d+)-a(\d{2})\.request\.json$")
_STAGE_RECORD_RE = re.compile(
    r"r\d+(?:-a\d+\.(?:request\.json|response\.json|raw)|\.validation\.json)"
)
_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "total_tokens",
)


class ExtractError(RuntimeError):
    """Base error for extraction workspace operations."""


class ExtractLockError(ExtractError):
    """Raised when the extraction workspace lock is already held by another writer."""


class ExtractStateError(ExtractError):
    """Raised when frozen extraction state disagrees with inputs or rules."""


@dataclass(frozen=True)
class PaperExtractionReport:
    """Summary returned for each paper processed by ExtractionWorkspace."""

    arxiv_id: str
    arxiv_version: str
    outcome: Literal[
        "skipped_existing",
        "complete",
        "partial",
        "failed",
        "roster_only",
        "completion_unknown",
        "stopped_auth",
    ]
    closed: bool
    extraction_dir: Path | None
    result_dir: Path | None
    roster_status: str | None
    stars_total: int
    stars_complete: int
    completion_unknown_stages: tuple[str, ...] = ()
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def _default_software_version() -> str:
    try:
        return importlib.metadata.version("hvs-catalog")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _stage_dir(paper_dir: Path, step: StepName, roster_index: int | None) -> Path:
    if step == "roster":
        return paper_dir / "roster"
    assert roster_index is not None
    return paper_dir / "stars" / f"{roster_index:03d}"


def _attempt_files(stage_dir: Path, round_num: int) -> list[tuple[int, Path, Path]]:
    """Return sorted (attempt_num, request_path, response_path) for one round."""
    if not stage_dir.is_dir():
        return []
    found: list[tuple[int, Path, Path]] = []
    for entry in stage_dir.iterdir():
        m = _REQUEST_FILE_RE.match(entry.name)
        if m and int(m.group(1)) == round_num:
            attempt = int(m.group(2))
            found.append(
                (
                    attempt,
                    entry,
                    stage_dir / f"r{round_num}-a{attempt:02d}.response.json",
                )
            )
    found.sort(key=lambda item: item[0])
    return found


def _all_attempts(stage_dir: Path) -> list[tuple[int, int, Path, Path]]:
    """Return sorted (round_num, attempt_num, request_path, response_path) across all rounds."""
    if not stage_dir.is_dir():
        return []
    found: list[tuple[int, int, Path, Path]] = []
    for entry in stage_dir.iterdir():
        m = _REQUEST_FILE_RE.match(entry.name)
        if m:
            r_num, a_num = int(m.group(1)), int(m.group(2))
            found.append(
                (
                    r_num,
                    a_num,
                    entry,
                    stage_dir / f"r{r_num}-a{a_num:02d}.response.json",
                )
            )
    found.sort(key=lambda item: (item[0], item[1]))
    return found


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _retry_history(stage_dir: Path) -> list[Path]:
    history = stage_dir / "history"
    if not history.is_dir():
        return []
    return sorted(
        (p for p in history.iterdir() if p.is_dir() and p.name.isdecimal()),
        key=lambda p: int(p.name),
    )


def _archive_failed_stage(stage_dir: Path, archive: Path) -> None:
    archive.mkdir(parents=True, exist_ok=True)
    for entry in stage_dir.iterdir():
        if _STAGE_RECORD_RE.fullmatch(entry.name):
            entry.rename(archive / entry.name)
    # Move the snapshot last so hydration can finish an interrupted archive.
    (stage_dir / "snapshot.json").rename(archive / "snapshot.json")


def _recover_retry_history(stage_dir: Path) -> list[Path]:
    history = _retry_history(stage_dir)
    if history and not (history[-1] / "snapshot.json").is_file():
        _archive_failed_stage(stage_dir, history[-1])
    return history


def _stage_has_pending_without_response(stage_dir: Path) -> bool:
    return any(not resp.exists() for _, _, _, resp in _all_attempts(stage_dir))


def _is_archived_completion_unknown(
    stage_dir: Path, runtime_cfg: ExtractionConfig | None = None
) -> bool:
    """Return True when a stage has an unresponded pending call or non-retryable uncertain archive."""
    if _stage_has_pending_without_response(stage_dir):
        return True
    if (stage_dir / "snapshot.json").is_file():
        return False
    attempts = _all_attempts(stage_dir)
    if not attempts:
        return False
    _, _, _, last_resp = attempts[-1]
    if not last_resp.is_file():
        return True
    resp = _read_json(last_resp)
    if resp.get("status_code") in {401, 403}:
        return False
    if not resp.get("uncertain"):
        return False
    if runtime_cfg is None:
        return True
    outcome = TransportOutcome(
        status_code=resp.get("status_code"),
        headers=resp.get("headers") or {},
        body=None,
        message=resp.get("message"),
        effective_message=None,
        finish_reason=resp.get("finish_reason"),
        returned_model=resp.get("returned_model"),
        service_request_id=resp.get("service_request_id"),
        usage=resp.get("usage") or {},
        error=resp.get("error"),
        uncertain=bool(resp.get("uncertain")),
        retryable=bool(resp.get("retryable")),
        retry_after=resp.get("retry_after"),
        normalization=resp.get("normalization"),
        transport=resp.get("transport") or {},
    )
    return not network_retry_allowed(outcome, runtime_cfg.runtime)


def _stage_dirs(paper_dir: Path) -> Iterator[Path]:
    yield paper_dir / "roster"
    stars_root = paper_dir / "stars"
    if stars_root.is_dir():
        yield from sorted(p for p in stars_root.iterdir() if p.is_dir())


def _compute_usage(paper_dir: Path) -> dict[str, Any]:
    req_count = 0
    resp_records: list[dict[str, Any]] = []
    for sdir in (
        path
        for stage in _stage_dirs(paper_dir)
        for path in (stage, *_retry_history(stage))
    ):
        for _, _, _, resp_path in _all_attempts(sdir):
            req_count += 1
            if resp_path.is_file():
                resp_records.append(_read_json(resp_path))

    usage: dict[str, Any] = {"attempts": req_count}
    all_answered = req_count == len(resp_records)
    for field_name in _USAGE_FIELDS:
        values = [(rec.get("usage") or {}).get(field_name) for rec in resp_records]
        known = sum(v for v in values if type(v) is int)
        usage[f"known_{field_name}"] = known
        usage[field_name] = (
            known if all_answered and all(type(v) is int for v in values) else None
        )
    return usage


@dataclass
class _StageRunner:
    """In-memory coordinator state for one paper's roster or single star's quantities."""

    arxiv_id: str
    step: StepName
    roster_index: int | None
    identifiers: list[str] | None
    stage_dir: Path
    config: ExtractionConfig
    material: PaperMaterial
    max_rounds: int
    retry_budget_start_attempt: int | None = None
    retry_failed_only: bool = False
    retry_archive: Path | None = None
    # Accumulated correction messages across rounds 0..current_round
    correction_messages: list[dict[str, Any]] = field(default_factory=list)
    rounds: list[tuple[int, str, SubmissionCheck]] = field(default_factory=list)
    current_round: int = 0
    attempts_used_in_round: int = 0
    done: bool = False
    completion_unknown: bool = False
    in_flight: bool = False
    pending_request: PreparedStageRequest | None = None
    pending_attempt_num: int | None = None
    pending_request_file: str | None = None

    @property
    def label(self) -> str:
        return "roster" if self.step == "roster" else f"star:{self.roster_index}"

    @property
    def channel(self) -> str:
        return self.config.stage_model(self.step).channel

    def _check_message(
        self,
        message: Any,
        req: PreparedStageRequest,
        *,
        protocol_error: str | None = None,
    ) -> SubmissionCheck:
        if self.step == "roster":
            return check_roster_message(
                message,
                req.allowed_text_locations,
                req.allowed_image_locations,
                protocol_error=protocol_error,
            )
        return check_quantities_message(
            message,
            req.allowed_text_locations,
            req.allowed_image_locations,
            protocol_error=protocol_error,
        )

    def hydrate_from_disk(self) -> None:
        """Reconstruct prior validated rounds and detect unconfirmed pending calls."""
        snapshot_path = self.stage_dir / "snapshot.json"
        history = _recover_retry_history(self.stage_dir)

        if self.retry_failed_only:
            self.done = True
            if snapshot_path.is_file():
                if _read_json(snapshot_path)["status"] != "failed":
                    return
                attempts = _all_attempts(self.stage_dir)
                if any(not response.is_file() for _, _, _, response in attempts):
                    self.completion_unknown = True
                    return
                last_response = _read_json(attempts[-1][3]) if attempts else {}
                if is_proven_unsent(last_response):
                    return
                self.completion_unknown = bool(last_response.get("uncertain"))
                if self.completion_unknown:
                    return
                generation = int(history[-1].name) + 1 if history else 1
                self.retry_archive = self.stage_dir / "history" / str(generation)
                self.done = False
            elif history and not _all_attempts(self.stage_dir):
                # Retry was interrupted after archiving and before recording a request.
                self.done = False
            else:
                self.completion_unknown = _is_archived_completion_unknown(
                    self.stage_dir, self.config
                )
            return

        if snapshot_path.is_file():
            self.done = True
            return

        if _is_archived_completion_unknown(self.stage_dir, self.config):
            self.completion_unknown = True
            self.done = True
            return

        stage_model = self.config.stage_model(self.step)
        tool_name: Literal["submit_roster", "submit_quantities"] = (
            "submit_roster" if self.step == "roster" else "submit_quantities"
        )

        # Replay already-validated rounds verbatim so we never re-send them.
        for r_num in range(self.max_rounds):
            val_path = self.stage_dir / f"r{r_num}.validation.json"
            if not val_path.is_file():
                self.current_round = r_num
                existing_attempts = _attempt_files(self.stage_dir, r_num)
                if existing_attempts:
                    last_a, _, last_resp_path = existing_attempts[-1]
                    last_resp = _read_json(last_resp_path)
                    if last_resp.get("status_code") in {401, 403}:
                        # Previous run halted on auth circuit breaker; resume after key fix gets fresh attempts.
                        self.attempts_used_in_round = 0
                    elif self.retry_budget_start_attempt is not None:
                        # Explicit network retry grants fresh attempts starting after prior ones.
                        self.attempts_used_in_round = max(
                            0, last_a - self.retry_budget_start_attempt
                        )
                    else:
                        # Normal resume does not auto-retry an already-failed logical call.
                        self.attempts_used_in_round = self.config.runtime.max_attempts
                        self._finalize_snapshot(
                            failure=last_resp.get("error") or "previous_attempt_failed"
                        )
                return

            val_doc = _read_json(val_path)
            resp_file = val_doc["response_file"]
            resp_doc = _read_json(self.stage_dir / resp_file)
            req = build_stage_request(
                self.material,
                stage_model,
                step=self.step,
                identifiers=self.identifiers,
                correction_messages=list(self.correction_messages),
            )
            eff_msg = _effective_message_from_record(resp_doc)
            check = self._check_message(
                eff_msg, req, protocol_error=resp_doc.get("error")
            )
            self.rounds.append((r_num, resp_file, check))
            if check.passed:
                self._finalize_snapshot(failure=None)
                return
            if r_num + 1 < self.max_rounds:
                raw_msg = resp_doc.get("message") or {}
                self.correction_messages.extend(
                    build_correction_messages(
                        raw_msg,
                        check.issues,
                        tool=tool_name,
                        effective_prior=eff_msg,
                    )
                )

        # All rounds already validated on disk without snapshot.
        self._finalize_snapshot(failure=None)

    def prepare_next_attempt(self, credential: str) -> tuple[PreparedStageRequest, int]:
        """Build and atomically persist the next immutable r{round}-a{attempt}.request.json."""
        stage_model = self.config.stage_model(self.step)
        req = build_stage_request(
            self.material,
            stage_model,
            step=self.step,
            identifiers=self.identifiers,
            correction_messages=list(self.correction_messages),
        )
        if credential and credential.encode("utf-8") in req.wire_bytes:
            raise ExtractError("Credential value must not appear in model request.")

        if self.retry_archive is not None:
            _archive_failed_stage(self.stage_dir, self.retry_archive)
            self.retry_archive = None

        existing = _attempt_files(self.stage_dir, self.current_round)
        next_attempt = (existing[-1][0] + 1) if existing else 1
        req_name = f"r{self.current_round}-a{next_attempt:02d}.request.json"
        profile = stage_model.profile()
        channel_name = stage_model.channel
        manifest = profile.parameter_manifest(stage_model.parameters or {})
        request_doc: dict[str, Any] = {
            "step": self.step,
            "round": self.current_round,
            "attempt": next_attempt,
            "started_at": _utc_now(),
            "channel": channel_name,
            "model": stage_model.model,
            "provider": stage_model.provider,
            "base_url": self.config.effective_base_url(channel_name),
            "input_mode": stage_model.input_mode,
            "stream": stage_model.stream,
            "response_policy": req.response_policy,
            "parameters": {
                "specified": manifest["specified"],
                "omitted": manifest["omitted"],
            },
            "system_prompt_sha256": req.system_prompt_sha256,
            "manuscript_sha256": req.manuscript_sha256,
            "selected_images": [img.manifest() for img in req.selected_images],
            "correction_messages": list(self.correction_messages),
            "wire_bytes": len(req.wire_bytes),
            "wire_sha256": req.wire_sha256,
        }
        if self.step == "quantities":
            request_doc["roster_index"] = self.roster_index
            request_doc["identifiers"] = list(self.identifiers or [])

        atomic_write_json(self.stage_dir / req_name, request_doc)
        self.pending_request = req
        self.pending_attempt_num = next_attempt
        self.pending_request_file = req_name
        self.in_flight = True
        return req, next_attempt

    def handle_outcome(self, outcome: TransportOutcome) -> None:
        """Archive response/raw, validate or retry, and advance round or finalize snapshot."""
        assert self.pending_request is not None
        assert self.pending_attempt_num is not None
        req = self.pending_request
        attempt = self.pending_attempt_num
        r_num = self.current_round
        self.in_flight = False
        self.pending_request = None
        self.pending_attempt_num = None
        self.pending_request_file = None

        raw_name: str | None = None
        if outcome.raw_bytes:
            raw_name = f"r{r_num}-a{attempt:02d}.raw"
            atomic_write_bytes(self.stage_dir / raw_name, outcome.raw_bytes)

        resp_name = f"r{r_num}-a{attempt:02d}.response.json"
        resp_doc: dict[str, Any] = {
            "finished_at": _utc_now(),
            "request_wire_sha256": req.wire_sha256,
            "status_code": outcome.status_code,
            "headers": outcome.headers,
            "error": outcome.error,
            "uncertain": outcome.uncertain,
            "retryable": outcome.retryable,
            "retry_after": outcome.retry_after,
            "returned_model": outcome.returned_model,
            "service_request_id": outcome.service_request_id,
            "finish_reason": outcome.finish_reason,
            "usage": outcome.usage,
            "message": outcome.message,
            "normalization": outcome.normalization,
            "raw_response_file": raw_name,
            "transport": outcome.transport,
        }
        atomic_write_json(self.stage_dir / resp_name, resp_doc)
        self.attempts_used_in_round += 1

        # Auth circuit break stops without writing a permanent failed snapshot so user can fix key and resume.
        if is_auth_circuit_break(outcome):
            self.done = True
            return

        # Format errors and successful 200 responses proceed to outer validation / correction.
        if outcome.error is None or outcome.error in FORMAT_ERRORS:
            eff_msg = (
                outcome.effective_message
                if outcome.effective_message is not None
                else outcome.message
            )
            check = self._check_message(eff_msg, req, protocol_error=outcome.error)
            val_doc = {
                "step": self.step,
                "round": r_num,
                "response_file": resp_name,
                "readable": check.readable,
                "passed": check.passed,
                "issues": [i.to_dict() for i in check.issues],
                "warnings": [w.model_dump(mode="json") for w in check.warnings],
            }
            atomic_write_json(self.stage_dir / f"r{r_num}.validation.json", val_doc)
            self.rounds.append((r_num, resp_name, check))
            if check.passed:
                self._finalize_snapshot(failure=None)
                return
            if r_num + 1 < self.max_rounds:
                tool_name: Literal["submit_roster", "submit_quantities"] = (
                    "submit_roster" if self.step == "roster" else "submit_quantities"
                )
                self.correction_messages.extend(
                    build_correction_messages(
                        outcome.message or {},
                        check.issues,
                        tool=tool_name,
                        effective_prior=eff_msg,
                    )
                )
                self.current_round = r_num + 1
                self.attempts_used_in_round = 0
                self.retry_budget_start_attempt = None
                return
            self._finalize_snapshot(failure=None)
            return

        # Network / transport error: check if automatic inner retry is permitted.
        if (
            network_retry_allowed(outcome, self.config.runtime)
            and self.attempts_used_in_round < self.config.runtime.max_attempts
        ):
            return

        if outcome.uncertain and not network_retry_allowed(
            outcome, self.config.runtime
        ):
            self.completion_unknown = True
            self.done = True
            return

        self._finalize_snapshot(failure=outcome.error)

    def _finalize_snapshot(self, *, failure: str | None) -> None:
        selected = next((row for row in reversed(self.rounds) if row[2].readable), None)
        stage_model = self.config.stage_model(self.step)
        req = build_stage_request(
            self.material,
            stage_model,
            step=self.step,
            identifiers=self.identifiers,
        )
        if selected is not None:
            r_num, resp_name, check = selected
            if self.step == "roster":
                items, indices, rejected_map, notes = select_roster_partial(
                    check, req.allowed_text_locations, req.allowed_image_locations
                )
                serialized_items = [s.model_dump(mode="json") for s in items]
            else:
                items, indices, rejected_map, notes = select_quantities_partial(
                    check, req.allowed_text_locations, req.allowed_image_locations
                )
                serialized_items = [q.model_dump(mode="json") for q in items]
            issues = [i.to_dict() for i in check.issues]
            rejected = {k: [i.to_dict() for i in v] for k, v in rejected_map.items()}
            status: CompletionStatus = (
                "complete"
                if check.passed and failure is None
                else ("partial" if serialized_items else "failed")
            )
            fallback = (r_num != self.rounds[-1][0]) or (
                failure is not None and self.current_round > r_num
            )
        else:
            r_num, resp_name, check = (
                self.rounds[-1] if self.rounds else (None, None, None)
            )
            serialized_items = []
            indices = []
            rejected = {}
            notes = check.notes if check else None
            issues = [i.to_dict() for i in check.issues] if check else []
            status = "failed"
            fallback = False

        if failure:
            issues.append({"path": "/response", "message": failure})

        snapshot: dict[str, Any] = {
            "step": self.step,
            "status": status,
            "source_round": r_num,
            "response_file": resp_name,
            "fallback": fallback,
            "notes": notes,
            "issues": issues,
            "rejected": rejected,
            "failure": failure,
        }
        if self.step == "roster":
            snapshot["stars"] = serialized_items
            snapshot["source_indices"] = indices
        else:
            snapshot["roster_index"] = self.roster_index
            snapshot["quantities"] = serialized_items
            snapshot["source_paths"] = indices

        atomic_write_json(self.stage_dir / "snapshot.json", snapshot)
        self.done = True


def _effective_message_from_record(resp_doc: dict[str, Any]) -> dict[str, Any] | None:
    msg = resp_doc.get("message")
    if not isinstance(msg, dict):
        return None
    norm = resp_doc.get("normalization")
    if isinstance(norm, dict) and isinstance(norm.get("effective_arguments"), str):
        eff = json.loads(json.dumps(msg))
        calls = eff.get("tool_calls")
        if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict):
            fn = calls[0].get("function")
            if isinstance(fn, dict):
                fn["arguments"] = norm["effective_arguments"]
        return eff
    return msg


@dataclass
class _PaperJob:
    """Coordinator-side state for one paper in a single extract/resume batch."""

    arxiv_id: str
    paper: LoadedPreparedPaper
    material: PaperMaterial
    extraction_dir: Path
    result_dir: Path
    config: ExtractionConfig
    scope: ExtractionScope
    roster_runner: _StageRunner
    star_runners: dict[int, _StageRunner] = field(default_factory=dict)
    stars_spawned: bool = False
    retry_star_budgets: dict[int, int] = field(default_factory=dict)
    retry_failed_stars_only: bool = False
    completed: bool = False


class ExtractionWorkspace:
    """Pure-filesystem orchestrator from PreparedPaper -> extraction/ -> FinalLiteratureResult."""

    def __init__(
        self,
        root: Path,
        *,
        prepared_root: Path | None = None,
        extraction_root: Path | None = None,
        results_root: Path | None = None,
        transport: LlmTransport | None = None,
        rate_limiter: LlmRateLimiter | None = None,
        clock: Clock | None = None,
        software_version: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.prepared_root = (
            Path(prepared_root) if prepared_root is not None else self.root / "prepared"
        )
        self.extraction_root = (
            Path(extraction_root)
            if extraction_root is not None
            else self.root / "extraction"
        )
        self.results_root = (
            Path(results_root) if results_root is not None else self.root / "results"
        )
        self.transport: LlmTransport = (
            transport if transport is not None else OpenAIChatTransport()
        )
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.rate_limiter: LlmRateLimiter = (
            rate_limiter
            if rate_limiter is not None
            else LlmRateLimiter(clock=self.clock)
        )
        self.software_version = software_version or _default_software_version()

    def extraction_dir(self, arxiv_id: str) -> Path:
        return self.extraction_root / safe_paper_dirname(arxiv_id)

    def result_dir(self, arxiv_id: str) -> Path:
        return final_result_dir(self.results_root, arxiv_id)

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        self.extraction_root.mkdir(parents=True, exist_ok=True)
        lock_path = self.extraction_root / ".lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if not try_lock_file(fd):
                raise ExtractLockError(
                    f"Extraction workspace is busy (lock held at {lock_path})."
                )
            yield
        finally:
            try:
                unlock_file(fd)
            finally:
                os.close(fd)

    def _discover_paper_dirs(
        self,
        *,
        paper_dirs: Sequence[Path] | None = None,
        arxiv_ids: Sequence[str] | None = None,
        resume_only: bool = False,
    ) -> list[Path]:
        if paper_dirs is not None:
            return [Path(p) for p in paper_dirs]
        if arxiv_ids is not None:
            return [prepared_paper_dir(self.prepared_root, aid) for aid in arxiv_ids]
        if resume_only:
            if not self.extraction_root.is_dir():
                return []
            found: list[Path] = []
            for entry in sorted(self.extraction_root.iterdir()):
                state_path = entry / "state.json"
                if entry.is_dir() and state_path.is_file():
                    state = _read_json(state_path)
                    if not state.get("closed"):
                        found.append(
                            prepared_paper_dir(self.prepared_root, state["arxiv_id"])
                        )
            return found
        if not self.prepared_root.is_dir():
            return []
        return sorted(
            p
            for p in self.prepared_root.iterdir()
            if p.is_dir()
            and not p.name.startswith(".")
            and not p.name.endswith(".staging")
        )

    def _init_or_verify_state(
        self,
        paper: LoadedPreparedPaper,
        config: ExtractionConfig,
        *,
        scope: ExtractionScope | None,
        resume_only: bool,
    ) -> tuple[dict[str, Any], ExtractionConfig]:
        edir = self.extraction_dir(paper.metadata.arxiv_id)
        state_path = edir / "state.json"
        prepared_json_sha = sha256_bytes((paper.folder / "prepared.json").read_bytes())
        rules_fp = load_rules().fingerprint.model_dump(mode="json")
        current_prompts_sha = prompts_sha256()

        if state_path.is_file():
            state = _read_json(state_path)
            if (
                state.get("arxiv_id") != paper.metadata.arxiv_id
                or state.get("arxiv_version") != paper.metadata.arxiv_version
            ):
                raise ExtractStateError(
                    f"Frozen extraction state identity disagrees with PreparedPaper {paper.metadata.arxiv_id}."
                )
            pfp = state.get("prepared_fingerprint") or {}
            if (
                pfp.get("pdf_sha256") != paper.metadata.pdf_sha256
                or pfp.get("prepared_json_sha256") != prepared_json_sha
            ):
                raise ExtractStateError(
                    f"PreparedPaper {paper.metadata.arxiv_id} changed since extraction started."
                )
            if state.get("rules") != rules_fp:
                raise ExtractStateError(
                    f"Science rules changed since extraction started for {paper.metadata.arxiv_id}."
                )
            if state.get("prompts_sha256") != current_prompts_sha:
                raise ExtractStateError(
                    f"Prompts changed since extraction started for {paper.metadata.arxiv_id}."
                )
            frozen_config = ExtractionConfig.model_validate(state["config"])
            if scope == "full" and state.get("scope") == "roster":
                state["scope"] = "full"
                state["updated_at"] = _utc_now()
                atomic_write_json(state_path, state)
            return state, frozen_config

        if resume_only:
            raise ExtractStateError(
                f"No existing extraction state found for {paper.metadata.arxiv_id} at {edir}."
            )

        now = _utc_now()
        state = {
            "arxiv_id": paper.metadata.arxiv_id,
            "arxiv_version": paper.metadata.arxiv_version,
            "scope": scope or "full",
            "status": "open",
            "closed": False,
            "created_at": now,
            "updated_at": now,
            "prepared_fingerprint": {
                "pdf_sha256": paper.metadata.pdf_sha256,
                "prepared_json_sha256": prepared_json_sha,
            },
            "rules": rules_fp,
            "prompts_sha256": current_prompts_sha,
            "config": config.model_dump(mode="json"),
            "usage": _compute_usage(edir),
        }
        atomic_write_json(state_path, state)
        return state, config

    def _update_state_usage(
        self, edir: Path, *, closed: bool | None = None
    ) -> dict[str, Any]:
        state_path = edir / "state.json"
        state = _read_json(state_path)
        state["usage"] = _compute_usage(edir)
        state["updated_at"] = _utc_now()
        if closed is not None:
            state["closed"] = closed
            state["status"] = "closed" if closed else "open"
            if closed:
                state["closed_at"] = _utc_now()
        atomic_write_json(state_path, state)
        return state

    def extract(
        self,
        *,
        config: ExtractionConfig | None = None,
        paper_dirs: Sequence[Path] | None = None,
        arxiv_ids: Sequence[str] | None = None,
        scope: ExtractionScope = "full",
        credentials: Mapping[str, str] | None = None,
        env_file: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> list[PaperExtractionReport]:
        """Extract one or more PreparedPapers concurrently; skips papers with verified results."""
        cfg = config if config is not None else ExtractionConfig()
        return self._run_batch(
            config=cfg,
            paper_dirs=paper_dirs,
            arxiv_ids=arxiv_ids,
            scope=scope,
            resume_only=False,
            retry_unsent=False,
            credentials=credentials,
            env_file=env_file,
            environ=environ,
        )

    def resume(
        self,
        *,
        paper_dirs: Sequence[Path] | None = None,
        arxiv_ids: Sequence[str] | None = None,
        scope: ExtractionScope | None = None,
        credentials: Mapping[str, str] | None = None,
        env_file: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> list[PaperExtractionReport]:
        """Resume unfinished extractions using their frozen configs; never auto-retries failed stages."""
        return self._run_batch(
            config=ExtractionConfig(),
            paper_dirs=paper_dirs,
            arxiv_ids=arxiv_ids,
            scope=scope,
            resume_only=True,
            retry_unsent=False,
            credentials=credentials,
            env_file=env_file,
            environ=environ,
        )

    def retry_network_failures(
        self,
        *,
        paper_dirs: Sequence[Path] | None = None,
        arxiv_ids: Sequence[str] | None = None,
        credentials: Mapping[str, str] | None = None,
        env_file: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> list[PaperExtractionReport]:
        """Reopen and retry only proven-unsent network failures (connection_failed / 429)."""
        return self._run_batch(
            config=ExtractionConfig(),
            paper_dirs=paper_dirs,
            arxiv_ids=arxiv_ids,
            scope=None,
            resume_only=True,
            retry_unsent=True,
            credentials=credentials,
            env_file=env_file,
            environ=environ,
        )

    def retry_failed(
        self,
        *,
        arxiv_ids: Sequence[str] | None = None,
        credentials: Mapping[str, str] | None = None,
        env_file: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> list[PaperExtractionReport]:
        """Retry failed stages in open extractions with their frozen configuration."""
        return self._run_batch(
            config=ExtractionConfig(),
            paper_dirs=None,
            arxiv_ids=arxiv_ids,
            scope=None,
            resume_only=True,
            retry_unsent=False,
            retry_failed=True,
            credentials=credentials,
            env_file=env_file,
            environ=environ,
        )

    def _prepare_proven_unsent_retry(
        self, edir: Path
    ) -> tuple[int | None, dict[int, int]]:
        """Clear snapshots ONLY for stages whose latest response proves an unsent failure."""
        roster_budget_start: int | None = None
        star_budgets: dict[int, int] = {}

        def _maybe_reopen(sdir: Path) -> int | None:
            _recover_retry_history(sdir)
            snap_path = sdir / "snapshot.json"
            if not snap_path.is_file():
                return None
            snap = _read_json(snap_path)
            if snap.get("status") == "complete":
                return None
            if _stage_has_pending_without_response(sdir):
                return None
            attempts = _all_attempts(sdir)
            if not attempts:
                return None
            _, last_a, _, last_resp = attempts[-1]
            if not last_resp.is_file():
                return None
            resp_doc = _read_json(last_resp)
            if not is_proven_unsent(resp_doc):
                return None
            snap_path.unlink()
            return last_a

        r_start = _maybe_reopen(edir / "roster")
        if r_start is not None:
            roster_budget_start = r_start
        stars_root = edir / "stars"
        if stars_root.is_dir():
            for child in sorted(stars_root.iterdir()):
                if child.is_dir() and child.name.isdigit():
                    s_start = _maybe_reopen(child)
                    if s_start is not None:
                        star_budgets[int(child.name)] = s_start
        return roster_budget_start, star_budgets

    def _run_batch(
        self,
        *,
        config: ExtractionConfig,
        paper_dirs: Sequence[Path] | None,
        arxiv_ids: Sequence[str] | None,
        scope: ExtractionScope | None,
        resume_only: bool,
        retry_unsent: bool,
        credentials: Mapping[str, str] | None,
        env_file: Path | None,
        environ: Mapping[str, str] | None,
        retry_failed: bool = False,
    ) -> list[PaperExtractionReport]:
        targets = self._discover_paper_dirs(
            paper_dirs=paper_dirs, arxiv_ids=arxiv_ids, resume_only=resume_only
        )
        if not targets:
            return []

        reports: dict[str, PaperExtractionReport] = {}
        ordered_ids: list[str] = []
        jobs: list[_PaperJob] = []

        with self._exclusive_lock():
            for pdir in targets:
                paper = read_prepared_paper(pdir)
                aid = paper.metadata.arxiv_id
                if retry_failed and pdir.name != safe_paper_dirname(aid):
                    raise ExtractStateError(
                        f"PreparedPaper {aid} disagrees with its selected directory {pdir}."
                    )
                if aid in ordered_ids:
                    raise ExtractError(f"Duplicate paper in extraction batch: {aid}")
                ordered_ids.append(aid)

                rdir = self.result_dir(aid)
                if rdir.exists() or (retry_failed and rdir.is_symlink()):
                    if retry_failed:
                        raise ExtractStateError(
                            f"Extraction {aid} already has a result at {rdir}."
                        )
                    existing = read_final_result(rdir, allow_failed=True)
                    if (
                        existing.run.arxiv_id != aid
                        or existing.run.arxiv_version != paper.metadata.arxiv_version
                        or existing.run.pdf.sha256 != paper.metadata.pdf_sha256
                    ):
                        raise ExtractStateError(
                            f"Existing result directory {rdir} disagrees with PreparedPaper {aid} version or PDF digest."
                        )
                    reports[aid] = PaperExtractionReport(
                        arxiv_id=aid,
                        arxiv_version=existing.run.arxiv_version,
                        outcome="skipped_existing",
                        closed=True,
                        extraction_dir=(
                            self.extraction_dir(aid)
                            if self.extraction_dir(aid).is_dir()
                            else None
                        ),
                        result_dir=rdir,
                        roster_status=existing.run.roster.status,
                        stars_total=len(existing.run.stars),
                        stars_complete=sum(
                            1 for s in existing.run.stars if s.status == "complete"
                        ),
                        usage=(
                            _compute_usage(self.extraction_dir(aid))
                            if self.extraction_dir(aid).is_dir()
                            else {}
                        ),
                    )
                    continue

                edir = self.extraction_dir(aid)
                state, effective_cfg = self._init_or_verify_state(
                    paper, config, scope=scope, resume_only=resume_only
                )
                if state.get("closed"):
                    raise ExtractStateError(
                        f"Extraction {aid} is already closed; no further requests may be sent."
                    )

                roster_retry_start: int | None = None
                star_retry_budgets: dict[int, int] = {}
                if retry_unsent:
                    roster_retry_start, star_retry_budgets = (
                        self._prepare_proven_unsent_retry(edir)
                    )

                material = build_paper_material(paper)
                effective_scope: ExtractionScope = (
                    "full" if state.get("scope") == "full" else "roster"
                )
                roster_runner = _StageRunner(
                    arxiv_id=aid,
                    step="roster",
                    roster_index=None,
                    identifiers=None,
                    stage_dir=_stage_dir(edir, "roster", None),
                    config=effective_cfg,
                    material=material,
                    max_rounds=effective_cfg.max_format_corrections + 1,
                    retry_budget_start_attempt=roster_retry_start,
                    retry_failed_only=retry_failed,
                )
                roster_runner.hydrate_from_disk()
                stars_dir = edir / "stars"
                if (
                    retry_failed
                    and not roster_runner.done
                    and stars_dir.is_dir()
                    and any(stars_dir.iterdir())
                ):
                    raise ExtractStateError(
                        f"Cannot retry the roster for {aid} with existing star records."
                    )
                job = _PaperJob(
                    arxiv_id=aid,
                    paper=paper,
                    material=material,
                    extraction_dir=edir,
                    result_dir=rdir,
                    config=effective_cfg,
                    scope=effective_scope,
                    roster_runner=roster_runner,
                    retry_star_budgets=star_retry_budgets,
                    retry_failed_stars_only=retry_failed and roster_runner.done,
                )
                self._maybe_spawn_stars(job)
                jobs.append(job)

            # Pre-resolve credentials for all channels needed by pending work before dispatching any call.
            resolved_creds: dict[str, str] = {}

            def _credential_for(job_cfg: ExtractionConfig, channel: str) -> str:
                cred_env = job_cfg.effective_credential_env(channel)
                if cred_env in resolved_creds:
                    return resolved_creds[cred_env]
                explicit = None
                if credentials is not None:
                    explicit = credentials.get(channel) or credentials.get(cred_env)
                secret = resolve_credential(
                    cred_env, explicit=explicit, env_file=env_file, environ=environ
                )
                resolved_creds[cred_env] = secret
                return secret

            for job in jobs:
                if not job.roster_runner.done:
                    _credential_for(job.config, job.roster_runner.channel)
                    if job.scope == "full":
                        _credential_for(
                            job.config, job.config.stage_model("quantities").channel
                        )
                elif job.scope == "full" and any(
                    not r.done for r in job.star_runners.values()
                ):
                    _credential_for(
                        job.config, job.config.stage_model("quantities").channel
                    )

            # Single-coordinator + worker-pool concurrent execution across all papers & stars.
            max_workers = self._pool_size(jobs)
            in_flight_futures: dict[
                Future[TransportOutcome], tuple[_PaperJob, _StageRunner]
            ] = {}
            in_flight_per_channel: dict[str, int] = {}
            auth_stopped_reason: str | None = None

            def _collect_completed(done_futs: set[Future[TransportOutcome]]) -> None:
                nonlocal auth_stopped_reason
                for fut in done_futs:
                    job, runner = in_flight_futures.pop(fut)
                    ch = runner.channel
                    in_flight_per_channel[ch] = max(
                        0, in_flight_per_channel.get(ch, 1) - 1
                    )
                    try:
                        outcome = fut.result()
                    except Exception as exc:  # noqa: BLE001 - preserve uncertain completion
                        outcome = TransportOutcome(
                            status_code=None,
                            headers={},
                            body=None,
                            message=None,
                            effective_message=None,
                            finish_reason=None,
                            returned_model=None,
                            service_request_id=None,
                            usage={k: None for k in _USAGE_FIELDS},
                            error=f"worker_failure:{type(exc).__name__}",
                            uncertain=True,
                            retryable=False,
                            retry_after=None,
                            normalization=None,
                            transport={"phase": "worker"},
                        )
                    if is_auth_circuit_break(outcome):
                        auth_stopped_reason = f"http_{outcome.status_code}"
                    runner.handle_outcome(outcome)
                    self._maybe_spawn_stars(job)
                    self._update_state_usage(job.extraction_dir)

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                try:
                    while True:
                        if auth_stopped_reason is None:
                            for job in jobs:
                                self._maybe_spawn_stars(job)
                                for runner in self._active_runners(job):
                                    if runner.done or runner.in_flight:
                                        continue
                                    ch = runner.channel
                                    cap = job.config.effective_concurrency(ch)
                                    if in_flight_per_channel.get(ch, 0) >= cap:
                                        continue
                                    secret = _credential_for(job.config, ch)
                                    req, _ = runner.prepare_next_attempt(secret)
                                    fut = pool.submit(
                                        self._worker_call,
                                        job.config,
                                        ch,
                                        req,
                                        secret,
                                    )
                                    in_flight_futures[fut] = (job, runner)
                                    in_flight_per_channel[ch] = (
                                        in_flight_per_channel.get(ch, 0) + 1
                                    )

                        if not in_flight_futures:
                            break

                        done_futs, _ = wait(
                            list(in_flight_futures.keys()), return_when=FIRST_COMPLETED
                        )
                        _collect_completed(done_futs)
                finally:
                    # Always drain and archive any in-flight futures so no call becomes an orphaned pending file.
                    while in_flight_futures:
                        done_futs, _ = wait(
                            list(in_flight_futures.keys()), return_when=FIRST_COMPLETED
                        )
                        _collect_completed(done_futs)

            # Build reports and auto-publish complete papers to results/.
            for job in jobs:
                reports[job.arxiv_id] = self._finish_job(
                    job, auth_stopped_reason=auth_stopped_reason
                )

        return [reports[aid] for aid in ordered_ids]

    def _pool_size(self, jobs: Sequence[_PaperJob]) -> int:
        if not jobs:
            return 1
        channel_caps: dict[str, int] = {}
        for job in jobs:
            for step in ("roster", "quantities"):
                ch = job.config.stage_model(step).channel
                channel_caps[ch] = max(
                    channel_caps.get(ch, 0), job.config.effective_concurrency(ch)
                )
        return max(1, sum(channel_caps.values()))

    def _active_runners(self, job: _PaperJob) -> list[_StageRunner]:
        if not job.roster_runner.done:
            return [job.roster_runner]
        if job.scope == "roster":
            return []
        return [job.star_runners[idx] for idx in sorted(job.star_runners)]

    def _maybe_spawn_stars(self, job: _PaperJob) -> None:
        if job.stars_spawned or not job.roster_runner.done or job.scope == "roster":
            return
        snap_path = job.roster_runner.stage_dir / "snapshot.json"
        if not snap_path.is_file():
            return
        snap = _read_json(snap_path)
        if snap.get("status") == "failed":
            job.stars_spawned = True
            return
        stars = snap.get("stars") or []
        indices = snap.get("source_indices") or []
        for idx, raw_star in zip(indices, stars, strict=True):
            star = RosterStar.model_validate(raw_star)
            runner = _StageRunner(
                arxiv_id=job.arxiv_id,
                step="quantities",
                roster_index=idx,
                identifiers=[ident.value for ident in star.identifiers],
                stage_dir=_stage_dir(job.extraction_dir, "quantities", idx),
                config=job.config,
                material=job.material,
                max_rounds=job.config.max_format_corrections + 1,
                retry_budget_start_attempt=job.retry_star_budgets.get(idx),
                retry_failed_only=job.retry_failed_stars_only,
            )
            runner.hydrate_from_disk()
            job.star_runners[idx] = runner
        job.stars_spawned = True

    def _worker_call(
        self,
        config: ExtractionConfig,
        channel: str,
        req: PreparedStageRequest,
        credential: str,
    ) -> TransportOutcome:
        group = config.effective_quota_group(channel)
        concurrency = config.effective_concurrency(channel)
        rpm = config.effective_rpm(channel)
        rt = config.runtime
        try:
            lease = self.rate_limiter.acquire(
                group,
                concurrency=concurrency,
                rpm=rpm,
                lease_ttl=rt.total_timeout + 30.0,
                wait_timeout=rt.total_timeout,
            )
        except TimeoutError:
            return TransportOutcome(
                status_code=None,
                headers={},
                body=None,
                message=None,
                effective_message=None,
                finish_reason=None,
                returned_model=None,
                service_request_id=None,
                usage={k: None for k in _USAGE_FIELDS},
                error="quota_wait_expired",
                uncertain=False,
                retryable=False,
                retry_after=None,
                normalization=None,
                transport={"phase": "quota"},
            )
        try:
            outcome = self.transport.send(
                base_url=config.effective_base_url(channel),
                allowed_base_url=req.stage_model.channel_profile().base_url,
                wire_bytes=req.wire_bytes,
                stream=req.stage_model.stream,
                expected_tool=f"submit_{req.step}",
                response_policy=req.response_policy,
                runtime=rt,
                credential=credential,
            )
            if network_retry_allowed(outcome, rt):
                delay = outcome.retry_after if outcome.retry_after is not None else 1.0
                self.rate_limiter.cooldown(group, delay)
            return outcome
        finally:
            self.rate_limiter.release(group, lease)

    def _finish_job(
        self, job: _PaperJob, *, auth_stopped_reason: str | None
    ) -> PaperExtractionReport:
        usage = self._update_state_usage(job.extraction_dir)["usage"]
        unknown_stages = [
            r.label
            for r in (job.roster_runner, *job.star_runners.values())
            if r.completion_unknown
        ]
        roster_snap_path = job.roster_runner.stage_dir / "snapshot.json"
        roster_snap = (
            _read_json(roster_snap_path) if roster_snap_path.is_file() else None
        )
        roster_status = roster_snap["status"] if roster_snap else None

        if auth_stopped_reason is not None and (
            not job.roster_runner.done
            or any(not r.done for r in job.star_runners.values())
            or roster_snap is None
            or any(
                not (r.stage_dir / "snapshot.json").is_file()
                for r in job.star_runners.values()
            )
        ):
            return PaperExtractionReport(
                arxiv_id=job.arxiv_id,
                arxiv_version=job.paper.metadata.arxiv_version,
                outcome="stopped_auth",
                closed=False,
                extraction_dir=job.extraction_dir,
                result_dir=None,
                roster_status=roster_status,
                stars_total=len(job.star_runners),
                stars_complete=self._count_complete_stars(job.star_runners),
                completion_unknown_stages=tuple(unknown_stages),
                error=auth_stopped_reason,
                usage=usage,
            )

        if unknown_stages:
            return PaperExtractionReport(
                arxiv_id=job.arxiv_id,
                arxiv_version=job.paper.metadata.arxiv_version,
                outcome="completion_unknown",
                closed=False,
                extraction_dir=job.extraction_dir,
                result_dir=None,
                roster_status=roster_status,
                stars_total=len(job.star_runners),
                stars_complete=self._count_complete_stars(job.star_runners),
                completion_unknown_stages=tuple(unknown_stages),
                error="completion_unknown",
                usage=usage,
            )

        if job.scope == "roster" and not (
            job.roster_runner.retry_failed_only and roster_status in {None, "failed"}
        ):
            return PaperExtractionReport(
                arxiv_id=job.arxiv_id,
                arxiv_version=job.paper.metadata.arxiv_version,
                outcome="roster_only",
                closed=False,
                extraction_dir=job.extraction_dir,
                result_dir=None,
                roster_status=roster_status,
                stars_total=len((roster_snap or {}).get("stars") or []),
                stars_complete=0,
                usage=usage,
            )

        if roster_status == "failed":
            assert roster_snap is not None
            return PaperExtractionReport(
                arxiv_id=job.arxiv_id,
                arxiv_version=job.paper.metadata.arxiv_version,
                outcome="partial" if job.roster_runner.retry_failed_only else "failed",
                closed=False,
                extraction_dir=job.extraction_dir,
                result_dir=None,
                roster_status="failed",
                stars_total=0,
                stars_complete=0,
                error=roster_snap.get("failure") or "roster_failed",
                usage=usage,
            )

        star_snaps = {
            idx: _read_json(snapshot)
            for idx, runner in job.star_runners.items()
            if (snapshot := runner.stage_dir / "snapshot.json").is_file()
        }
        all_complete = (
            roster_status == "complete"
            and len(star_snaps) == len(job.star_runners)
            and all(s["status"] == "complete" for s in star_snaps.values())
        )
        if all_complete:
            self._publish_final_result(
                job.paper, job.extraction_dir, job.result_dir, completion="complete"
            )
            self._update_state_usage(job.extraction_dir, closed=True)
            return PaperExtractionReport(
                arxiv_id=job.arxiv_id,
                arxiv_version=job.paper.metadata.arxiv_version,
                outcome="complete",
                closed=True,
                extraction_dir=job.extraction_dir,
                result_dir=job.result_dir,
                roster_status="complete",
                stars_total=len(star_snaps),
                stars_complete=len(star_snaps),
                usage=usage,
            )

        return PaperExtractionReport(
            arxiv_id=job.arxiv_id,
            arxiv_version=job.paper.metadata.arxiv_version,
            outcome="partial",
            closed=False,
            extraction_dir=job.extraction_dir,
            result_dir=None,
            roster_status=roster_status,
            stars_total=len(job.star_runners),
            stars_complete=sum(
                1 for s in star_snaps.values() if s["status"] == "complete"
            ),
            usage=usage,
        )

    def _count_complete_stars(self, runners: Mapping[int, _StageRunner]) -> int:
        count = 0
        for r in runners.values():
            sp = r.stage_dir / "snapshot.json"
            if sp.is_file() and _read_json(sp).get("status") == "complete":
                count += 1
        return count

    def _publish_final_result(
        self,
        paper: LoadedPreparedPaper,
        edir: Path,
        rdir: Path,
        *,
        completion: CompletionStatus,
        error_summary: str | None = None,
    ) -> LoadedFinalResult:
        state = _read_json(edir / "state.json")
        rules_fp = load_rules().fingerprint
        if rules_fp.model_dump(mode="json") != state.get("rules"):
            raise ExtractStateError(
                f"Science rules disagree with frozen extraction state for {paper.metadata.arxiv_id}."
            )
        pdf = PdfProvenance(
            sha256=paper.metadata.pdf_sha256,
            origin=dict(paper.metadata.origin),
        )
        roster_snap_path = edir / "roster" / "snapshot.json"
        if roster_snap_path.is_file():
            roster_snap = _read_json(roster_snap_path)
            roster_diag = RosterDiagnostics(
                status=roster_snap["status"],
                issues=list(roster_snap.get("issues") or []),
                rejected=dict(roster_snap.get("rejected") or {}),
            )
        else:
            roster_snap = None
            roster_diag = RosterDiagnostics(
                status="failed",
                issues=[
                    {
                        "path": "/response",
                        "message": error_summary or "completion_unknown",
                    }
                ],
                rejected={},
            )

        if completion == "failed":
            return write_final_result(
                rdir,
                arxiv_id=paper.metadata.arxiv_id,
                arxiv_version=paper.metadata.arxiv_version,
                completion="failed",
                software_version=self.software_version,
                rules=rules_fp,
                pdf=pdf,
                roster=roster_diag,
                stars=[],
                error=error_summary
                or (roster_snap or {}).get("failure")
                or "roster_failed",
            )

        assert roster_snap is not None
        roster_stars = [
            RosterStar.model_validate(s) for s in (roster_snap.get("stars") or [])
        ]
        roster_indices: list[int] = list(roster_snap.get("source_indices") or [])
        quantities_by_index: dict[int, tuple[list[LiteratureQuantity], str | None]] = {}
        star_diags: list[StarDiagnostics] = []

        for result_idx, r_idx in enumerate(roster_indices):
            s_path = edir / "stars" / f"{r_idx:03d}" / "snapshot.json"
            if s_path.is_file():
                s_snap = _read_json(s_path)
                q_objs = [
                    LiteratureQuantity.model_validate(q)
                    for q in (s_snap.get("quantities") or [])
                ]
                quantities_by_index[r_idx] = (q_objs, s_snap.get("notes"))
                star_diags.append(
                    StarDiagnostics(
                        roster_index=r_idx,
                        result_index=result_idx,
                        status=s_snap["status"],
                        issues=list(s_snap.get("issues") or []),
                        rejected=dict(s_snap.get("rejected") or {}),
                    )
                )
            else:
                quantities_by_index[r_idx] = ([], None)
                star_diags.append(
                    StarDiagnostics(
                        roster_index=r_idx,
                        result_index=result_idx,
                        status="failed",
                        issues=[
                            {
                                "path": "/response",
                                "message": "completion_unknown",
                            }
                        ],
                        rejected={},
                    )
                )

        meta = LiteratureMetadata(
            arxiv_id=paper.metadata.arxiv_id,
            version=paper.metadata.arxiv_version,
            title=paper.metadata.title,
            authors=list(paper.metadata.authors),
        )
        contribution = assemble_contribution(
            meta,
            roster_stars=roster_stars,
            roster_indices=roster_indices,
            roster_notes=roster_snap.get("notes"),
            quantities_by_index=quantities_by_index,
        )
        science_bytes = dump_contribution(contribution).encode("utf-8")
        result_ref = ArtifactRef(
            path="literature_contribution.json", sha256=sha256_bytes(science_bytes)
        )
        mismatches = audit_quotes(contribution, paper.text_blocks())
        audit = EvidenceAudit(
            metadata=AuditMetadata(
                arxiv_id=paper.metadata.arxiv_id,
                arxiv_version=paper.metadata.arxiv_version,
                result_ref=result_ref,
            ),
            quote_mismatches=mismatches,
        )
        return write_final_result(
            rdir,
            arxiv_id=paper.metadata.arxiv_id,
            arxiv_version=paper.metadata.arxiv_version,
            completion=completion,
            software_version=self.software_version,
            rules=rules_fp,
            pdf=pdf,
            roster=roster_diag,
            stars=star_diags,
            contribution=contribution,
            audit=audit,
        )

    def finalize(
        self,
        arxiv_id: str,
        *,
        paper_dir: Path | None = None,
    ) -> LoadedFinalResult:
        """Explicitly close and publish an open extraction (partial, failed, or completion_unknown) to results/."""
        with self._exclusive_lock():
            rdir = self.result_dir(arxiv_id)
            if rdir.exists():
                return read_final_result(rdir, allow_failed=True)
            edir = self.extraction_dir(arxiv_id)
            state_path = edir / "state.json"
            if not state_path.is_file():
                raise ExtractStateError(
                    f"No extraction state found for {arxiv_id} at {edir}."
                )
            pdir = (
                Path(paper_dir)
                if paper_dir is not None
                else prepared_paper_dir(self.prepared_root, arxiv_id)
            )
            paper = read_prepared_paper(pdir)
            state, _ = self._init_or_verify_state(
                paper, ExtractionConfig(), scope=None, resume_only=True
            )
            for stage_dir in _stage_dirs(edir):
                _recover_retry_history(stage_dir)
            roster_snap_path = edir / "roster" / "snapshot.json"
            if not roster_snap_path.is_file():
                loaded = self._publish_final_result(
                    paper,
                    edir,
                    rdir,
                    completion="failed",
                    error_summary="completion_unknown",
                )
                self._update_state_usage(edir, closed=True)
                return loaded

            roster_snap = _read_json(roster_snap_path)
            if roster_snap["status"] == "failed":
                loaded = self._publish_final_result(
                    paper,
                    edir,
                    rdir,
                    completion="failed",
                    error_summary=roster_snap.get("failure") or "roster_failed",
                )
                self._update_state_usage(edir, closed=True)
                return loaded

            if state.get("scope") == "roster":
                raise ExtractStateError(
                    f"Cannot finalize roster-only extraction {arxiv_id}; run extract/resume with scope='full' first."
                )

            indices: list[int] = list(roster_snap.get("source_indices") or [])
            all_stars_complete = True
            for r_idx in indices:
                sp = edir / "stars" / f"{r_idx:03d}" / "snapshot.json"
                if not sp.is_file() or _read_json(sp).get("status") != "complete":
                    all_stars_complete = False
                    break
            completion: CompletionStatus = (
                "complete"
                if roster_snap["status"] == "complete" and all_stars_complete
                else "partial"
            )
            loaded = self._publish_final_result(
                paper, edir, rdir, completion=completion
            )
            self._update_state_usage(edir, closed=True)
            return loaded

    def status(self, arxiv_id: str) -> dict[str, Any]:
        """Read-only status summary for one paper without touching the network or acquiring locks."""
        edir = self.extraction_dir(arxiv_id)
        rdir = self.result_dir(arxiv_id)
        state_path = edir / "state.json"
        state = _read_json(state_path) if state_path.is_file() else None
        result_completion: str | None = None
        if rdir.exists():
            try:
                result_completion = read_final_result(
                    rdir, allow_failed=True
                ).run.completion
            except StorageError as exc:
                raise ExtractStateError(
                    f"Corrupted final result directory {rdir}: {exc}"
                ) from exc

        roster_dir = edir / "roster"
        roster_snap_path = roster_dir / "snapshot.json"
        roster_snap = (
            _read_json(roster_snap_path) if roster_snap_path.is_file() else None
        )
        frozen_cfg = (
            ExtractionConfig.model_validate(state["config"])
            if state and "config" in state
            else None
        )
        unknown_stages: list[str] = []
        if roster_dir.is_dir() and _is_archived_completion_unknown(
            roster_dir, frozen_cfg
        ):
            unknown_stages.append("roster")
        stars_summary: list[dict[str, Any]] = []
        stars_root = edir / "stars"
        if stars_root.is_dir():
            for child in sorted(stars_root.iterdir()):
                if child.is_dir() and child.name.isdigit():
                    idx = int(child.name)
                    if _is_archived_completion_unknown(child, frozen_cfg):
                        unknown_stages.append(f"star:{idx}")
                    sp = child / "snapshot.json"
                    snap = _read_json(sp) if sp.is_file() else None
                    stars_summary.append(
                        {
                            "roster_index": idx,
                            "status": snap["status"] if snap else "open",
                        }
                    )
        return {
            "arxiv_id": arxiv_id,
            "has_extraction": state is not None,
            "closed": bool(state.get("closed"))
            if state
            else (result_completion is not None),
            "scope": state.get("scope") if state else None,
            "result_delivered": result_completion is not None,
            "result_completion": result_completion,
            "roster_status": roster_snap["status"] if roster_snap else None,
            "stars": stars_summary,
            "completion_unknown_stages": unknown_stages,
            "usage": _compute_usage(edir) if edir.is_dir() else {},
        }
