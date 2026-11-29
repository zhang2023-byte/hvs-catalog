"""Pure-filesystem preparation workspace (batches, staging, downloads, MinerU, and reports)."""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import os
import re
import shutil
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ..storage import (
    LoadedPreparedPaper,
    PreparedDocument,
    PreparedMetadata,
    StorageError,
    prepared_paper_dir,
    read_prepared_paper,
    safe_paper_dirname,
    write_prepared_paper,
)
from ._io import atomic_write_bytes, atomic_write_json, try_lock_file, unlock_file
from .arxiv import (
    ArxivApiService,
    ArxivAuthError,
    ArxivPaperMeta,
    ArxivSearchRequest,
    parse_arxiv_identifier,
)
from .mineru import (
    MappedMinerUResult,
    MinerUClient,
    MinerUConfig,
    MinerUError,
    MinerUPreviousFailureError,
)
from .pdf import read_validated_pdf_file, validate_pdf_bytes
from .rate_limit import Clock, SystemClock

ProgressCallback = Callable[[dict[str, Any]], None]

_VERSION_STR_PATTERN = re.compile(r"^v([1-9][0-9]*)$")
_CSV_COLUMNS = [
    "arxiv_id",
    "title",
    "first_submitted_utc",
    "matched_terms",
    "observed_version",
    "fixed_pdf_version",
    "download_state",
    "parse_state",
    "materials_complete",
    "prepared_dir",
    "issue",
]


class PrepareError(RuntimeError):
    """Base error for preparation workspace orchestration."""


class PrepareConflictError(PrepareError):
    """Raised on conflicting batch scope, paper version, or PDF bytes."""


class PrepareLockError(PrepareError):
    """Raised when another process already holds the workspace write lock."""


@dataclass(frozen=True)
class _StagedParseItem:
    canonical_id: str
    metadata: PreparedMetadata
    pdf_path: Path
    page_count: int


def _validate_batch_id(batch_id: str) -> str:
    if (
        not isinstance(batch_id, str)
        or not batch_id
        or batch_id != batch_id.strip()
        or batch_id in {".", ".."}
        or "/" in batch_id
        or "\\" in batch_id
        or ".." in batch_id
        or any(ord(ch) < 32 for ch in batch_id)
    ):
        raise PrepareError(
            f"Invalid batch_id (must be a safe single segment): {batch_id!r}"
        )
    return batch_id


def _parse_version_arg(version: int | str | None) -> int | None:
    if version is None:
        return None
    if isinstance(version, bool):
        raise PrepareError(f"version must be a positive integer or 'vN': {version!r}")
    if isinstance(version, int):
        if version < 1:
            raise PrepareError(f"version must be >= 1: {version!r}")
        return version
    if isinstance(version, str):
        match = _VERSION_STR_PATTERN.match(version.strip())
        if match is not None:
            return int(match.group(1))
    raise PrepareError(f"version must be a positive integer or 'vN': {version!r}")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _now_iso(clock: Clock) -> str:
    return datetime.fromtimestamp(float(clock.now()), tz=UTC).isoformat()


def _utc_day(value: str) -> date | None:
    try:
        ts = datetime.fromisoformat(value)
        if ts.tzinfo is None:
            return None
        return ts.astimezone(UTC).date()
    except (TypeError, ValueError):
        return None


def _request_basis(req: ArxivSearchRequest) -> dict[str, Any]:
    return {
        "submitted_from": req.submitted_from.isoformat(),
        "submitted_to": req.submitted_to.isoformat(),
        "terms": req.terms,
        "categories": list(req.categories),
        "sort_by": req.sort_by,
        "sort_order": req.sort_order,
        "page_size": req.page_size,
    }


def discovery_round_id(req: ArxivSearchRequest, round_seq: int = 1) -> str:
    """Compute a deterministic identifier for one (window, term, round_seq) query."""
    basis = {**_request_basis(req), "round_seq": int(round_seq)}
    return f"d{_sha256_json(basis)[:16]}"


def monthly_requests(
    submitted_from: date,
    submitted_to: date,
    terms: Sequence[str],
    *,
    categories: Sequence[str] = (),
) -> Iterator[ArxivSearchRequest]:
    """Split [submitted_from, submitted_to] into calendar months crossed with each term."""
    month = submitted_from.replace(day=1)
    while month <= submitted_to:
        last = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        win_from = max(month, submitted_from)
        win_to = min(last, submitted_to)
        for term in terms:
            yield ArxivSearchRequest(
                win_from, win_to, term, categories=tuple(categories)
            )
        if last >= submitted_to:
            break
        month = (
            date(month.year + 1, 1, 1)
            if month.month == 12
            else date(month.year, month.month + 1, 1)
        )


def _meta_to_dict(meta: ArxivPaperMeta) -> dict[str, Any]:
    return {
        "canonical_id": meta.canonical_id,
        "version": meta.version,
        "api_id_url": meta.api_id_url,
        "published": meta.published,
        "updated": meta.updated,
        "title": meta.title,
        "authors": list(meta.authors),
        "categories": list(meta.categories),
        "primary_category": meta.primary_category,
        "abstract": meta.abstract,
        "doi": meta.doi,
        "journal_ref": meta.journal_ref,
    }


class PrepareWorkspace:
    """Pure-filesystem preparation workspace managing staging/ and prepared/."""

    def __init__(
        self,
        root: Path | str,
        *,
        arxiv: ArxivApiService | None = None,
        mineru: MinerUClient | None = None,
        mineru_config: MinerUConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.root = Path(root)
        self._arxiv = arxiv
        self._mineru = mineru
        self._mineru_config = mineru_config
        self._clock: Clock = clock if clock is not None else SystemClock()

    @property
    def staging_dir(self) -> Path:
        return self.root / "staging"

    @property
    def prepared_dir(self) -> Path:
        return self.root / "prepared"

    @property
    def downloads_dir(self) -> Path:
        return self.staging_dir / "downloads"

    @property
    def mineru_state_dir(self) -> Path:
        return self.staging_dir / "mineru"

    def _batch_dir(self, batch_id: str) -> Path:
        return self.staging_dir / "batches" / _validate_batch_id(batch_id)

    def _batch_file(self, batch_id: str) -> Path:
        return self._batch_dir(batch_id) / "batch.json"

    def _window_file(self, batch_id: str, round_id: str) -> Path:
        return self._batch_dir(batch_id) / "windows" / f"{round_id}.json"

    def _download_paper_dir(self, canonical_id: str) -> Path:
        return self.downloads_dir / safe_paper_dirname(canonical_id)

    def _arxiv_service(self) -> ArxivApiService:
        if self._arxiv is None:
            self._arxiv = ArxivApiService(clock=self._clock)
        return self._arxiv

    def _mineru_client(self) -> MinerUClient:
        if self._mineru is None:
            self._mineru = MinerUClient(
                self.mineru_state_dir,
                config=self._mineru_config,
                clock=self._clock,
            )
        return self._mineru

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        """Acquire a non-blocking exclusive lock on staging/.lock."""
        lock_path = self.staging_dir / ".lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if not try_lock_file(fd):
                raise PrepareLockError(
                    f"Preparation workspace is busy (lock held at {lock_path})."
                )
            try:
                yield
            finally:
                unlock_file(fd)
        finally:
            os.close(fd)

    # ---- Batch state & discovery ----

    def _load_batch(self, batch_id: str) -> dict[str, Any]:
        path = self._batch_file(batch_id)
        if not path.is_file():
            raise PrepareError(f"Batch does not exist: {batch_id!r}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PrepareError(f"Corrupt batch file {path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("batch_id") != batch_id:
            raise PrepareError(f"Batch identity mismatch in {path}")
        return data

    def _save_batch(self, batch: dict[str, Any]) -> None:
        atomic_write_json(self._batch_file(batch["batch_id"]), batch)

    def init_batch(
        self,
        batch_id: str,
        *,
        submitted_from: date,
        submitted_to: date,
        terms: Sequence[str],
        categories: Sequence[str] = (),
        round_seq: int = 1,
    ) -> dict[str, Any]:
        """Offline-initialize a fixed discovery/preparation batch scope (idempotent)."""
        _validate_batch_id(batch_id)
        if (
            isinstance(round_seq, bool)
            or not isinstance(round_seq, int)
            or round_seq < 1
        ):
            raise PrepareError(f"round_seq must be a positive integer: {round_seq!r}")
        normalized_terms: list[str] = []
        for raw_term in terms:
            req = ArxivSearchRequest(
                submitted_from, submitted_to, raw_term, categories=tuple(categories)
            )
            if not req.terms:
                raise PrepareError("Batch search terms must be non-empty.")
            if req.terms not in normalized_terms:
                normalized_terms.append(req.terms)
        if not normalized_terms:
            raise PrepareError("At least one search term is required.")
        normalized_cats = list(
            ArxivSearchRequest(
                submitted_from,
                submitted_to,
                normalized_terms[0],
                categories=tuple(categories),
            ).categories
        )

        wanted_scope = {
            "submitted_from": submitted_from.isoformat(),
            "submitted_to": submitted_to.isoformat(),
            "terms": normalized_terms,
            "categories": normalized_cats,
            "round_seq": round_seq,
        }
        with self.write_lock():
            path = self._batch_file(batch_id)
            if path.is_file():
                existing = self._load_batch(batch_id)
                if existing.get("scope") != wanted_scope:
                    raise PrepareConflictError(
                        f"Batch {batch_id!r} already exists with a different scope."
                    )
                return existing
            batch = {
                "batch_id": batch_id,
                "created_at": _now_iso(self._clock),
                "scope": wanted_scope,
                "selected_versions": {},
                "issues": {},
            }
            self._save_batch(batch)
            self._export_reports_unlocked(batch_id)
            return batch

    def discover(
        self,
        batch_id: str,
        *,
        max_queries: int | None = None,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Run or resume monthly arXiv discovery without downloading or parsing PDFs."""
        if max_queries is not None and (
            isinstance(max_queries, bool) or max_queries < 1
        ):
            raise ValueError(f"max_queries must be a positive integer: {max_queries!r}")
        with self.write_lock():
            batch = self._load_batch(batch_id)
            scope = batch["scope"]
            requests_list = list(
                monthly_requests(
                    date.fromisoformat(scope["submitted_from"]),
                    date.fromisoformat(scope["submitted_to"]),
                    scope["terms"],
                    categories=scope.get("categories", ()),
                )
            )
            round_seq = int(scope["round_seq"])
            advanced = 0
            try:
                for idx, req in enumerate(requests_list, 1):
                    round_id = discovery_round_id(req, round_seq)
                    win_path = self._window_file(batch_id, round_id)
                    existing = (
                        json.loads(win_path.read_text(encoding="utf-8"))
                        if win_path.is_file()
                        else None
                    )
                    if existing is not None and existing.get("state") == "complete":
                        continue
                    event = {
                        "stage": "discover",
                        "current": idx,
                        "total": len(requests_list),
                        "terms": req.terms,
                        "from": req.submitted_from.isoformat(),
                        "to": req.submitted_to.isoformat(),
                        "round_id": round_id,
                    }
                    if progress:
                        progress({**event, "state": "started"})
                    result = self._run_window_discovery(batch_id, req, round_seq)
                    if progress:
                        progress(
                            {
                                **event,
                                "state": result["state"],
                                "papers": sum(
                                    len(p["entries"]) for p in result["pages"]
                                ),
                            }
                        )
                    advanced += 1
                    if result["state"] != "complete" or (
                        max_queries is not None and advanced >= max_queries
                    ):
                        break
            finally:
                manifest = self._export_reports_unlocked(batch_id)[0]
            return manifest

    def _run_window_discovery(
        self, batch_id: str, req: ArxivSearchRequest, round_seq: int
    ) -> dict[str, Any]:
        round_id = discovery_round_id(req, round_seq)
        basis = _request_basis(req)
        win_path = self._window_file(batch_id, round_id)
        if win_path.is_file():
            state = json.loads(win_path.read_text(encoding="utf-8"))
            if state.get("request") != basis:
                raise PrepareConflictError(
                    f"Window {round_id} request does not match saved progress."
                )
            if state.get("state") == "complete":
                return state
            if state.get("reason") == "anomalies":
                raise PrepareError(
                    f"Window {round_id} stopped due to pagination anomalies; narrow the date range."
                )
        else:
            state = {
                "round_id": round_id,
                "request": basis,
                "state": "in_progress",
                "reason": None,
                "next_start": 0,
                "pages": [],
            }
        state["state"] = "in_progress"
        state["reason"] = None
        atomic_write_json(win_path, state)

        api = self._arxiv_service()
        while True:
            start = int(state["next_start"])
            page_req = ArxivSearchRequest(
                submitted_from=req.submitted_from,
                submitted_to=req.submitted_to,
                terms=req.terms,
                categories=req.categories,
                sort_by=req.sort_by,
                sort_order=req.sort_order,
                start=start,
                page_size=req.page_size,
            )
            try:
                page = api.search(page_req)
            except Exception as exc:
                state["state"] = "failed"
                state["reason"] = "service_error"
                state["detail"] = f"{type(exc).__name__}: {exc}"
                atomic_write_json(win_path, state)
                raise
            state["pages"].append(
                {
                    "start": start,
                    "response_url": page.response_url,
                    "fetched_at": page.fetched_at,
                    "total_results": page.total_results,
                    "returned_start_index": page.returned_start_index,
                    "anomalies": [a.value for a in page.anomalies],
                    "entries": [_meta_to_dict(m) for m in page.entries],
                }
            )
            state["next_start"] = start + len(page.entries)
            if page.has_more is False:
                state["state"] = "complete"
                state["reason"] = None
            elif page.has_more is None:
                state["state"] = "incomplete"
                state["reason"] = "anomalies"
            atomic_write_json(win_path, state)
            if state["state"] != "in_progress":
                return state

    # ---- Per-paper inspection & staging helpers ----

    def _read_prepared_if_exists(self, canonical_id: str) -> LoadedPreparedPaper | None:
        folder = prepared_paper_dir(self.prepared_dir, canonical_id)
        if not folder.exists():
            return None
        return read_prepared_paper(folder)

    def _read_staged_download(
        self, canonical_id: str
    ) -> tuple[PreparedMetadata, Path] | None:
        folder = self._download_paper_dir(canonical_id)
        pdf_path = folder / "paper.pdf"
        meta_path = folder / "metadata.json"
        if not folder.exists():
            return None
        if not pdf_path.is_file() or not meta_path.is_file():
            raise PrepareError(f"Incomplete staged download directory: {folder}")
        meta = PreparedMetadata.model_validate_json(meta_path.read_bytes())
        pdf_bytes = pdf_path.read_bytes()
        if hashlib.sha256(pdf_bytes).hexdigest() != meta.pdf_sha256:
            raise PrepareError(f"Staged PDF digest mismatch: {pdf_path}")
        return meta, pdf_path

    def _existing_paper_metadata(
        self, canonical_id: str
    ) -> tuple[str, PreparedMetadata] | None:
        prepared = self._read_prepared_if_exists(canonical_id)
        if prepared is not None:
            return "prepared", prepared.metadata
        staged = self._read_staged_download(canonical_id)
        if staged is not None:
            return "staged", staged[0]
        return None

    def _check_existing_paper_conflict(
        self, canonical_id: str, version_label: str, pdf_sha256: str | None = None
    ) -> PreparedMetadata | None:
        """Verify no conflicting version or bytes exist in prepared/ or staging/downloads/."""
        existing = self._existing_paper_metadata(canonical_id)
        if existing is None:
            return None
        location, meta = existing
        if meta.arxiv_version != version_label:
            raise PrepareConflictError(
                f"Paper {canonical_id} is already {location} as {meta.arxiv_version}; "
                f"cannot replace with {version_label} in the same root."
            )
        if pdf_sha256 is not None and meta.pdf_sha256 != pdf_sha256:
            raise PrepareConflictError(
                f"Paper {canonical_id}{version_label} is already {location} with different PDF bytes."
            )
        return meta

    def _stage_download_unlocked(
        self, pdf_bytes: bytes, metadata: PreparedMetadata
    ) -> PreparedMetadata:
        folder = self._download_paper_dir(metadata.arxiv_id)
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(folder / "paper.pdf", pdf_bytes)
        atomic_write_json(folder / "metadata.json", metadata.model_dump(mode="json"))
        return metadata

    # ---- Standalone metadata, direct download, and offline local PDF import ----

    def lookup_metadata(self, identifier: str) -> ArxivPaperMeta:
        """Explicitly query arXiv metadata for one bare or versioned identifier."""
        ident = parse_arxiv_identifier(identifier)
        result = self._arxiv_service().metadata_by_ids([ident])
        if result.anomalies:
            anomalies = ", ".join(a.value for a in result.anomalies)
            raise PrepareError(
                f"arXiv metadata lookup for {ident.versioned_id} returned anomalies: {anomalies}"
            )
        lookup = next(
            (
                lk
                for lk in result.lookups
                if lk.requested.canonical_id == ident.canonical_id
            ),
            None,
        )
        if (
            lookup is None
            or lookup.status != "found"
            or lookup.meta is None
            or lookup.meta.canonical_id != ident.canonical_id
        ):
            raise PrepareError(
                f"arXiv metadata lookup did not find {ident.versioned_id}."
            )
        return lookup.meta

    def download_paper(self, identifier: str) -> PreparedMetadata:
        """Directly pin (if bare) and download one arXiv PDF into staging/downloads/."""
        ident = parse_arxiv_identifier(identifier)
        with self.write_lock():
            if ident.version is None:
                existing = self._existing_paper_metadata(ident.canonical_id)
                if existing is not None:
                    return existing[1]
            else:
                existing_meta = self._check_existing_paper_conflict(
                    ident.canonical_id, f"v{ident.version}"
                )
                if existing_meta is not None:
                    return existing_meta

            meta_rec = self.lookup_metadata(ident.versioned_id)
            version_label = f"v{meta_rec.version}"
            existing_meta = self._check_existing_paper_conflict(
                meta_rec.canonical_id, version_label
            )
            if existing_meta is not None:
                return existing_meta

            pinned = f"{meta_rec.canonical_id}{version_label}"
            dl = self._arxiv_service().download_pdf(pinned)
            pdf_sha256 = hashlib.sha256(dl.payload).hexdigest()
            self._check_existing_paper_conflict(
                meta_rec.canonical_id, version_label, pdf_sha256
            )
            prepared_meta = PreparedMetadata(
                arxiv_id=meta_rec.canonical_id,
                arxiv_version=version_label,
                title=meta_rec.title,
                authors=list(meta_rec.authors),
                pdf_sha256=pdf_sha256,
                origin={
                    "kind": "arxiv",
                    "url": dl.final_url,
                    "fetched_at": datetime.fromtimestamp(
                        dl.fetched_at, tz=UTC
                    ).isoformat(),
                },
            )
            return self._stage_download_unlocked(dl.payload, prepared_meta)

    def import_local_pdf(
        self,
        path: Path | str,
        *,
        arxiv_id: str,
        version: int | str | None = None,
        title: str,
        authors: Sequence[str],
        provenance: str,
    ) -> PreparedMetadata:
        """100% offline import of a local arXiv PDF with explicit identity and provenance."""
        if not isinstance(provenance, str) or not provenance.strip():
            raise PrepareError(
                "Local PDF import requires a non-empty provenance string."
            )
        if not isinstance(title, str) or not title.strip():
            raise PrepareError("Local PDF import requires a non-empty title.")
        parsed_version = _parse_version_arg(version)
        ident = parse_arxiv_identifier(arxiv_id)
        if parsed_version is None:
            parsed_version = ident.version
        if parsed_version is None:
            raise PrepareError(
                "Local PDF import requires an explicit concrete version."
            )
        if ident.version is not None and ident.version != parsed_version:
            raise PrepareError(
                f"Conflicting versions specified: {ident.versioned_id} vs v{parsed_version}."
            )
        version_label = f"v{parsed_version}"
        author_list = [str(a).strip() for a in authors]
        if not author_list or any(not a for a in author_list):
            raise PrepareError(
                "Local PDF import requires at least one non-empty author name."
            )

        payload, _pages = read_validated_pdf_file(Path(path))
        pdf_sha256 = hashlib.sha256(payload).hexdigest()

        with self.write_lock():
            existing = self._check_existing_paper_conflict(
                ident.canonical_id, version_label, pdf_sha256
            )
            if existing is not None:
                return existing
            meta = PreparedMetadata(
                arxiv_id=ident.canonical_id,
                arxiv_version=version_label,
                title=title.strip(),
                authors=author_list,
                pdf_sha256=pdf_sha256,
                origin={
                    "kind": "local_import",
                    "provenance": provenance.strip(),
                    "imported_at": _now_iso(self._clock),
                },
            )
            return self._stage_download_unlocked(payload, meta)

    # ---- Manifest & report export (read-only offline) ----

    def get_manifest(self, batch_id: str) -> dict[str, Any]:
        """Derive a consistent read-only batch manifest from saved files (offline)."""
        batch = self._load_batch(batch_id)
        scope = batch["scope"]
        round_seq = int(scope["round_seq"])
        rounds: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        papers: dict[str, dict[str, Any]] = {}
        accepted_entries = 0
        term_ids: dict[str, set[str]] = {term: set() for term in scope["terms"]}

        for req in monthly_requests(
            date.fromisoformat(scope["submitted_from"]),
            date.fromisoformat(scope["submitted_to"]),
            scope["terms"],
            categories=scope.get("categories", ()),
        ):
            round_id = discovery_round_id(req, round_seq)
            win_path = self._window_file(batch_id, round_id)
            win = (
                json.loads(win_path.read_text(encoding="utf-8"))
                if win_path.is_file()
                else None
            )
            row: dict[str, Any] = {
                "round_id": round_id,
                "terms": req.terms,
                "from": req.submitted_from.isoformat(),
                "to": req.submitted_to.isoformat(),
                "query": req.search_query(),
                "state": win["state"] if win else "pending",
                "reason": win.get("reason") if win else None,
                "pages": len(win.get("pages", [])) if win else 0,
                "accepted_entries": 0,
                "raw_entries": 0,
            }
            rounds.append(row)
            if win is None:
                continue
            for page in win.get("pages", []):
                for meta in page.get("entries", []):
                    row["raw_entries"] += 1
                    source = {
                        "round_id": round_id,
                        "terms": req.terms,
                        "start": page["start"],
                        "fetched_at": page["fetched_at"],
                        "observed_version": meta["version"],
                    }
                    published = _utc_day(meta["published"])
                    if (
                        published is None
                        or not req.submitted_from <= published <= req.submitted_to
                    ):
                        excluded.append(
                            {
                                "arxiv_id": meta["canonical_id"],
                                "published": meta["published"],
                                "reason": "invalid_date"
                                if published is None
                                else "outside_window",
                                "source": source,
                            }
                        )
                        continue
                    row["accepted_entries"] += 1
                    accepted_entries += 1
                    canonical = meta["canonical_id"]
                    term_ids[req.terms].add(canonical)
                    if canonical not in papers:
                        papers[canonical] = {
                            "arxiv_id": canonical,
                            "metadata": meta,
                            "matched_terms": [],
                            "discovery_sources": [],
                        }
                    paper = papers[canonical]
                    if meta["version"] > paper["metadata"]["version"]:
                        paper["metadata"] = meta
                    if req.terms not in paper["matched_terms"]:
                        paper["matched_terms"].append(req.terms)
                    paper["discovery_sources"].append(source)

        selected_versions: dict[str, str] = batch.get("selected_versions", {})
        issues: dict[str, dict[str, Any]] = batch.get("issues", {})
        for canonical, paper in papers.items():
            pinned = selected_versions.get(canonical)
            issue = issues.get(canonical)
            prepared = self._read_prepared_if_exists(canonical)
            staged = (
                None if prepared is not None else self._read_staged_download(canonical)
            )

            if prepared is not None:
                dl_state = (
                    "imported"
                    if prepared.metadata.origin.get("kind") == "local_import"
                    else "downloaded"
                )
                fixed_ver = f"{canonical}{prepared.metadata.arxiv_version}"
                parse_state = "finished"
                materials_complete: (
                    bool | None
                ) = not prepared.document.preparation_issues
                prep_dir: str | None = f"prepared/{safe_paper_dirname(canonical)}"
                prep_issues = list(prepared.document.preparation_issues)
            elif staged is not None:
                meta, _ = staged
                dl_state = (
                    "imported"
                    if meta.origin.get("kind") == "local_import"
                    else "downloaded"
                )
                fixed_ver = f"{canonical}{meta.arxiv_version}"
                parse_state = (
                    "failed" if issue and issue.get("stage") == "parse" else "pending"
                )
                materials_complete = None
                prep_dir = None
                prep_issues = []
            else:
                dl_state = (
                    "failed"
                    if issue and issue.get("stage") == "download"
                    else "pending"
                )
                fixed_ver = pinned
                parse_state = "pending"
                materials_complete = None
                prep_dir = None
                prep_issues = []

            paper["download"] = {
                "state": dl_state,
                "versioned_id": fixed_ver,
            }
            paper["preparation"] = {
                "state": parse_state,
                "materials_complete": materials_complete,
                "prepared_dir": prep_dir,
                "preparation_issues": prep_issues,
            }
            paper["issue"] = issue

        ordered = sorted(
            papers.values(),
            key=lambda p: (p["metadata"]["published"], p["arxiv_id"]),
        )
        return {
            "batch_id": batch_id,
            "root": str(self.root),
            "created_at": batch["created_at"],
            "generated_at": _now_iso(self._clock),
            "scope": {
                **scope,
                "timezone": "UTC",
                "search_field": "all",
                "date_policy": "first_submission_inclusive",
                "pdf_version_policy": "latest_at_acquisition",
            },
            "discovery_complete": all(r["state"] == "complete" for r in rounds),
            "summary": {
                "queries": len(rounds),
                "completed_queries": sum(r["state"] == "complete" for r in rounds),
                "unique_papers": len(ordered),
                "accepted_entries": accepted_entries,
                "duplicate_entries": accepted_entries - len(ordered),
                "excluded_entries": len(excluded),
                "terms": {term: len(ids) for term, ids in term_ids.items()},
                "downloaded": sum(
                    p["download"]["state"] in {"downloaded", "imported"}
                    for p in ordered
                ),
                "prepared": sum(
                    p["preparation"]["state"] == "finished" for p in ordered
                ),
            },
            "rounds": rounds,
            "papers": ordered,
            "excluded": excluded,
        }

    def export_reports(
        self, batch_id: str, *, output_dir: Path | None = None
    ) -> tuple[Path, Path]:
        """Offline-export manifest.json and list.csv under the workspace write lock."""
        with self.write_lock():
            _, json_path, csv_path = self._export_reports_unlocked(
                batch_id, output_dir=output_dir
            )
            return json_path, csv_path

    def _export_reports_unlocked(
        self, batch_id: str, *, output_dir: Path | None = None
    ) -> tuple[dict[str, Any], Path, Path]:
        manifest = self.get_manifest(batch_id)
        dest = Path(output_dir) if output_dir is not None else self._batch_dir(batch_id)
        json_path = dest / "manifest.json"
        csv_path = dest / "list.csv"
        atomic_write_json(json_path, manifest)

        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        writer.writerow(_CSV_COLUMNS)
        for paper in manifest["papers"]:
            prep = paper["preparation"]
            writer.writerow(
                [
                    paper["arxiv_id"],
                    paper["metadata"]["title"],
                    paper["metadata"]["published"],
                    "; ".join(paper["matched_terms"]),
                    paper["metadata"]["version"],
                    paper["download"]["versioned_id"] or "",
                    paper["download"]["state"],
                    prep["state"],
                    ""
                    if prep["materials_complete"] is None
                    else str(prep["materials_complete"]),
                    prep["prepared_dir"] or "",
                    _canonical_json(paper["issue"]) if paper["issue"] else "",
                ]
            )
        atomic_write_bytes(csv_path, buf.getvalue().encode("utf-8"))
        return manifest, json_path, csv_path

    # ---- Batch download & parse ----

    def _select_batch_papers(
        self, batch_id: str, identifiers: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        manifest = self.get_manifest(batch_id)
        if not manifest["discovery_complete"]:
            raise PrepareError(
                f"Batch {batch_id!r} discovery is incomplete; finish discover before download or parse."
            )
        by_id = {p["arxiv_id"]: p for p in manifest["papers"]}
        wanted = (
            list(dict.fromkeys(identifiers)) if identifiers is not None else list(by_id)
        )
        unknown = [i for i in wanted if i not in by_id]
        if unknown:
            raise ValueError(f"Papers not in batch {batch_id!r}: {', '.join(unknown)}")
        return [by_id[i] for i in wanted]

    def download_batch(
        self,
        batch_id: str,
        *,
        identifiers: Sequence[str] | None = None,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Pin latest versions once on first download and fetch fixed PDFs for a batch."""
        with self.write_lock():
            batch = self._load_batch(batch_id)
            papers = self._select_batch_papers(batch_id, identifiers)
            selected: dict[str, str] = batch.setdefault("selected_versions", {})
            issues: dict[str, dict[str, Any]] = batch.setdefault("issues", {})
            try:
                for idx, paper in enumerate(papers, 1):
                    canonical = paper["arxiv_id"]
                    try:
                        existing = self._existing_paper_metadata(canonical)
                        if existing is not None:
                            location, meta = existing
                            pinned = f"{canonical}{meta.arxiv_version}"
                            if canonical in selected and selected[canonical] != pinned:
                                raise PrepareConflictError(
                                    f"Existing {location} version {pinned} disagrees with "
                                    f"batch pin {selected[canonical]}."
                                )
                            selected[canonical] = pinned
                            issues.pop(canonical, None)
                            self._save_batch(batch)
                        else:
                            if canonical not in selected:
                                meta_rec = self.lookup_metadata(canonical)
                                selected[canonical] = f"{canonical}v{meta_rec.version}"
                                self._save_batch(batch)
                            else:
                                meta_rec = self.lookup_metadata(selected[canonical])
                            version_label = f"v{meta_rec.version}"
                            dl = self._arxiv_service().download_pdf(selected[canonical])
                            pdf_sha256 = hashlib.sha256(dl.payload).hexdigest()
                            self._check_existing_paper_conflict(
                                canonical, version_label, pdf_sha256
                            )
                            prepared_meta = PreparedMetadata(
                                arxiv_id=canonical,
                                arxiv_version=version_label,
                                title=meta_rec.title,
                                authors=list(meta_rec.authors),
                                pdf_sha256=pdf_sha256,
                                origin={
                                    "kind": "arxiv",
                                    "url": dl.final_url,
                                    "fetched_at": datetime.fromtimestamp(
                                        dl.fetched_at, tz=UTC
                                    ).isoformat(),
                                },
                            )
                            self._stage_download_unlocked(dl.payload, prepared_meta)
                            issues.pop(canonical, None)
                            self._save_batch(batch)
                    except ArxivAuthError as exc:
                        issues[canonical] = {
                            "stage": "download",
                            "message": f"{type(exc).__name__}: {exc}",
                            "attempted_at": _now_iso(self._clock),
                        }
                        self._save_batch(batch)
                        raise
                    except Exception as exc:  # noqa: BLE001 - isolate per-paper failures
                        issues[canonical] = {
                            "stage": "download",
                            "message": f"{type(exc).__name__}: {exc}",
                            "attempted_at": _now_iso(self._clock),
                        }
                        self._save_batch(batch)
                    if progress:
                        progress(
                            {
                                "stage": "download",
                                "current": idx,
                                "total": len(papers),
                                "paper": canonical,
                                "state": "failed"
                                if canonical in issues
                                else "finished",
                            }
                        )
            finally:
                manifest = self._export_reports_unlocked(batch_id)[0]
            return manifest

    def _run_mineru_and_publish_unlocked(
        self,
        items: list[_StagedParseItem],
        *,
        retry_failed: bool,
    ) -> dict[str, LoadedPreparedPaper | Exception]:
        """Run MinerU on validated staged items and atomically publish verified papers."""
        if not items:
            return {}
        client = self._mineru_client()
        raw_results = client.parse_batch(
            [(item.pdf_path, item.page_count) for item in items],
            retry_failed=retry_failed,
        )
        parser_record = client.config.as_record()
        outcomes: dict[str, LoadedPreparedPaper | Exception] = {}
        for item in items:
            raw = raw_results.get(item.pdf_path)
            if raw is None:
                outcomes[item.canonical_id] = MinerUError(
                    "MinerU returned no result for paper."
                )
            elif isinstance(raw, Exception):
                outcomes[item.canonical_id] = raw
            else:
                raw_zip, mapped = raw
                try:
                    outcomes[item.canonical_id] = (
                        self._publish_prepared_and_cleanup_unlocked(
                            meta=item.metadata,
                            pdf_bytes=item.pdf_path.read_bytes(),
                            mineru_zip=raw_zip,
                            mapped=mapped,
                            parser_record=parser_record,
                        )
                    )
                except (StorageError, MinerUError, OSError) as exc:
                    outcomes[item.canonical_id] = exc
        return outcomes

    def parse_batch(
        self,
        batch_id: str,
        *,
        identifiers: Sequence[str] | None = None,
        retry_failed: bool = False,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Parse downloaded batch PDFs with MinerU v4 and publish PreparedPapers."""
        with self.write_lock():
            batch = self._load_batch(batch_id)
            papers = self._select_batch_papers(batch_id, identifiers)
            issues: dict[str, dict[str, Any]] = batch.setdefault("issues", {})
            items: list[_StagedParseItem] = []
            try:
                for paper in papers:
                    canonical = paper["arxiv_id"]
                    if self._read_prepared_if_exists(canonical) is not None:
                        issues.pop(canonical, None)
                        continue
                    staged = self._read_staged_download(canonical)
                    if staged is None:
                        issues[canonical] = {
                            "stage": "parse",
                            "message": "Fixed PDF has not been downloaded yet.",
                            "attempted_at": _now_iso(self._clock),
                        }
                        continue
                    meta, pdf_path = staged
                    try:
                        pages = validate_pdf_bytes(pdf_path.read_bytes())
                    except Exception as exc:  # noqa: BLE001
                        issues[canonical] = {
                            "stage": "parse",
                            "message": f"{type(exc).__name__}: {exc}",
                            "attempted_at": _now_iso(self._clock),
                        }
                        continue
                    items.append(
                        _StagedParseItem(canonical, meta, pdf_path.resolve(), pages)
                    )

                outcomes = self._run_mineru_and_publish_unlocked(
                    items, retry_failed=retry_failed
                )
                for idx, item in enumerate(items, 1):
                    canonical = item.canonical_id
                    outcome = outcomes[canonical]
                    if isinstance(outcome, MinerUPreviousFailureError):
                        # Preserve the original recorded parse failure without overwriting it.
                        issues.setdefault(
                            canonical,
                            {
                                "stage": "parse",
                                "message": f"{type(outcome).__name__}: {outcome}",
                                "attempted_at": _now_iso(self._clock),
                            },
                        )
                    elif isinstance(outcome, Exception):
                        issues[canonical] = {
                            "stage": "parse",
                            "message": f"{type(outcome).__name__}: {outcome}",
                            "attempted_at": _now_iso(self._clock),
                        }
                    else:
                        issues.pop(canonical, None)
                    if progress:
                        progress(
                            {
                                "stage": "parse",
                                "current": idx,
                                "total": len(items),
                                "paper": canonical,
                                "state": "failed"
                                if canonical in issues
                                else "finished",
                            }
                        )
                self._save_batch(batch)
            finally:
                manifest = self._export_reports_unlocked(batch_id)[0]
            return manifest

    def parse_papers(
        self,
        identifiers: Sequence[str],
        *,
        retry_failed: bool = False,
    ) -> dict[str, LoadedPreparedPaper | Exception]:
        """Directly parse staged papers by bare arXiv ID without requiring a batch."""
        canonicals = list(
            dict.fromkeys(parse_arxiv_identifier(i).canonical_id for i in identifiers)
        )
        results: dict[str, LoadedPreparedPaper | Exception] = {}
        with self.write_lock():
            items: list[_StagedParseItem] = []
            for canonical in canonicals:
                existing = self._read_prepared_if_exists(canonical)
                if existing is not None:
                    results[canonical] = existing
                    continue
                staged = self._read_staged_download(canonical)
                if staged is None:
                    results[canonical] = PrepareError(
                        f"Paper {canonical} is not staged in staging/downloads/."
                    )
                    continue
                meta, pdf_path = staged
                try:
                    pages = validate_pdf_bytes(pdf_path.read_bytes())
                except Exception as exc:  # noqa: BLE001
                    results[canonical] = exc
                    continue
                items.append(
                    _StagedParseItem(canonical, meta, pdf_path.resolve(), pages)
                )

            results.update(
                self._run_mineru_and_publish_unlocked(items, retry_failed=retry_failed)
            )
        return results

    def _publish_prepared_and_cleanup_unlocked(
        self,
        *,
        meta: PreparedMetadata,
        pdf_bytes: bytes,
        mineru_zip: bytes,
        mapped: MappedMinerUResult,
        parser_record: dict[str, Any],
    ) -> LoadedPreparedPaper:
        target = prepared_paper_dir(self.prepared_dir, meta.arxiv_id)
        doc = PreparedDocument(
            arxiv_id=meta.arxiv_id,
            arxiv_version=meta.arxiv_version,
            pdf_sha256=meta.pdf_sha256,
            parser=dict(parser_record),
            preparation_issues=list(mapped.preparation_issues),
            blocks=mapped.blocks,
        )
        write_prepared_paper(
            target,
            pdf_bytes=pdf_bytes,
            metadata=meta,
            document=doc,
            images=mapped.images,
            mineru_zip=mineru_zip,
        )
        verified = read_prepared_paper(target)
        staged_dir = self._download_paper_dir(meta.arxiv_id)
        if staged_dir.exists():
            shutil.rmtree(staged_dir)
        return verified
