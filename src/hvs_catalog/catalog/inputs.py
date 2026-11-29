"""Read and freeze verified FinalLiteratureResult paper deliveries for catalog builds."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from ..science import EvidenceAudit, LiteratureContribution
from ..storage import (
    FinalRun,
    LoadedFinalResult,
    StorageError,
    read_final_result,
    safe_paper_dirname,
)
from .models import (
    CatalogError,
    CatalogSelection,
    SelectedPaper,
    atomic_write_bytes,
    json_bytes,
)


@dataclass(frozen=True)
class LoadedPaper:
    """One verified paper delivery ready for catalog construction."""

    folder: Path
    run: FinalRun
    contribution: LiteratureContribution
    audit: EvidenceAudit
    science_bytes: bytes
    audit_bytes: bytes
    run_sha256: str

    @property
    def arxiv_id(self) -> str:
        return self.run.arxiv_id

    @property
    def arxiv_version(self) -> str:
        return self.run.arxiv_version

    @property
    def key(self) -> str:
        return f"{self.run.arxiv_id}{self.run.arxiv_version}"

    @property
    def science_sha256(self) -> str:
        assert self.run.result_ref is not None
        return self.run.result_ref.sha256

    @property
    def audit_sha256(self) -> str:
        assert self.run.evidence_audit_ref is not None
        return self.run.evidence_audit_ref.sha256

    @property
    def pdf_sha256(self) -> str:
        return self.run.pdf.sha256

    @property
    def pdf_url(self) -> str:
        return f"https://arxiv.org/pdf/{self.key}"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_one_folder(folder: Path) -> LoadedPaper:
    if folder.is_symlink():
        raise CatalogError(f"Symbolic link is forbidden: {folder}")
    try:
        loaded: LoadedFinalResult = read_final_result(folder, allow_failed=False)
    except StorageError as exc:
        raise CatalogError(str(exc)) from exc
    if (
        loaded.contribution is None
        or loaded.audit is None
        or loaded.science_bytes is None
        or loaded.audit_bytes is None
    ):
        raise CatalogError(f"Incomplete delivery in {folder}")
    expected_dirname = safe_paper_dirname(loaded.run.arxiv_id)
    if folder.name != expected_dirname:
        raise CatalogError(
            f"Paper folder {folder.name!r} does not match arXiv ID {loaded.run.arxiv_id!r}."
        )
    if len(loaded.run.stars) != len(loaded.contribution.stars):
        raise CatalogError(
            f"Paper {loaded.run.arxiv_id}{loaded.run.arxiv_version} star diagnostics count "
            "differs from literature_contribution.json."
        )
    return LoadedPaper(
        folder=folder.resolve(),
        run=loaded.run,
        contribution=loaded.contribution,
        audit=loaded.audit,
        science_bytes=loaded.science_bytes,
        audit_bytes=loaded.audit_bytes,
        run_sha256=_sha256_file(folder / "run.json"),
    )


def _scan_results_root(results_root: Path) -> list[LoadedPaper]:
    root = Path(results_root)
    if root.is_symlink():
        raise CatalogError(f"Symbolic link is forbidden for results root: {root}")
    if not root.is_dir():
        raise CatalogError(f"Results root directory does not exist: {root}")
    papers: dict[str, LoadedPaper] = {}
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise CatalogError(
                f"Symbolic link is forbidden inside results root: {entry}"
            )
        if not entry.is_dir():
            raise CatalogError(
                f"Unexpected non-directory entry in results root: {entry.name}"
            )
        paper = _load_one_folder(entry)
        if paper.arxiv_id in papers:
            raise CatalogError(f"Duplicate arXiv ID in results root: {paper.arxiv_id}")
        papers[paper.arxiv_id] = paper
    if not papers:
        raise CatalogError(f"No FinalLiteratureResult folders found under {root}")
    return [papers[key] for key in sorted(papers)]


def check_inputs(results_root: Path) -> dict[str, int]:
    """Read-only verification of all FinalLiteratureResult deliveries under results_root."""
    loaded = _scan_results_root(results_root)
    return {
        "papers": len(loaded),
        "empty_papers": sum(not p.contribution.stars for p in loaded),
        "stars": sum(len(p.contribution.stars) for p in loaded),
        "values": sum(
            len(q.values)
            for p in loaded
            for star in p.contribution.stars
            for q in star.quantities
        ),
        "audit_observations": sum(len(p.audit.quote_mismatches) for p in loaded),
    }


def select_papers(results_root: Path, output: Path) -> CatalogSelection:
    """Freeze all verified FinalLiteratureResult folders into a new selection.json."""
    out = Path(output)
    if out.is_symlink() or out.exists():
        raise CatalogError(f"Selection file already exists: {out}")
    raw_root = Path(results_root)
    if raw_root.is_symlink():
        raise CatalogError(f"Symbolic link is forbidden for results root: {raw_root}")
    resolved_root = raw_root.resolve()
    loaded = _scan_results_root(resolved_root)

    out_parent = out.parent.resolve()
    try:
        stored_root = Path(os.path.relpath(resolved_root, out_parent)).as_posix()
    except ValueError:
        stored_root = resolved_root.as_posix()

    selection = CatalogSelection(
        results_root=stored_root,
        papers=[
            SelectedPaper(
                folder=p.folder.name,
                arxiv_id=p.arxiv_id,
                arxiv_version=p.arxiv_version,
                completion=p.run.completion,  # type: ignore[arg-type]
                run_sha256=p.run_sha256,
                science_sha256=p.science_sha256,
                audit_sha256=p.audit_sha256,
                pdf_sha256=p.pdf_sha256,
            )
            for p in loaded
        ],
    )

    atomic_write_bytes(out, json_bytes(selection))
    return CatalogSelection(
        results_root=str(resolved_root),
        papers=selection.papers,
    )


def load_selection(path: Path) -> CatalogSelection:
    """Load selection.json and resolve its results_root relative to the selection file."""
    sel_path = Path(path)
    if sel_path.is_symlink() or not sel_path.is_file():
        raise CatalogError(f"Selection file is missing or invalid: {sel_path}")
    try:
        selection = CatalogSelection.model_validate_json(sel_path.read_bytes())
    except ValidationError as exc:
        raise CatalogError(f"Invalid selection file {sel_path}: {exc}") from exc
    raw_root = Path(selection.results_root)
    candidate_root = raw_root if raw_root.is_absolute() else sel_path.parent / raw_root
    if candidate_root.is_symlink():
        raise CatalogError(
            f"Symbolic link is forbidden for results root: {candidate_root}"
        )
    resolved_root = candidate_root.resolve()
    return selection.model_copy(update={"results_root": str(resolved_root)})


def load_papers(selection: CatalogSelection) -> list[LoadedPaper]:
    """Load and cryptographically verify every paper named in selection."""
    root = Path(selection.results_root)
    if root.is_symlink() or not root.is_dir():
        raise CatalogError(f"Selection results_root does not exist: {root}")
    loaded_by_id: dict[str, LoadedPaper] = {}
    for entry in selection.papers:
        if "/" in entry.folder or "\\" in entry.folder or entry.folder in {".", ".."}:
            raise CatalogError(
                f"Unsafe paper folder name in selection: {entry.folder!r}"
            )
        folder = root / entry.folder
        paper = _load_one_folder(folder)
        if (
            paper.arxiv_id != entry.arxiv_id
            or paper.arxiv_version != entry.arxiv_version
            or paper.run.completion != entry.completion
            or paper.run_sha256 != entry.run_sha256
            or paper.science_sha256 != entry.science_sha256
            or paper.audit_sha256 != entry.audit_sha256
            or paper.pdf_sha256 != entry.pdf_sha256
        ):
            raise CatalogError(
                f"Selected paper {entry.arxiv_id}{entry.arxiv_version} disagrees with "
                f"files on disk under {folder}."
            )
        if paper.arxiv_id in loaded_by_id:
            raise CatalogError(f"Duplicate arXiv ID in selection: {paper.arxiv_id}")
        loaded_by_id[paper.arxiv_id] = paper
    return [loaded_by_id[key] for key in sorted(loaded_by_id)]
