"""Bind a manifest to verified local inputs and replay the frozen batch."""

import json
import subprocess
from importlib.metadata import version
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from hvs_catalog.science import (
    ARXIV_ID_PATTERN,
    SHA256_PATTERN,
    LiteratureContribution,
    NonEmptyText,
    QuantityId,
    QuoteMismatch,
    RulesFingerprint,
    ScientificModel,
    load_rules,
)
from hvs_catalog.storage import FinalRun, read_final_result

from ._io import (
    FormatVersion,
    canonical,
    digest,
    output_directory,
    parse,
    read_bytes,
    safe_path,
)
from .gold import GoldAnnotation, checked, unique_quantities
from .reports import write_tables
from .scoring import aggregate, scheme, score_paper

PaperId = Annotated[str, Field(pattern=ARXIV_ID_PATTERN)]
Sha = Annotated[str, Field(pattern=SHA256_PATTERN)]


class Entry(ScientificModel):
    arxiv_id: PaperId
    gold: NonEmptyText
    result: NonEmptyText | None = None

    @field_validator("result", mode="before")
    @classmethod
    def require_path(cls, v):
        if v is None:
            raise ValueError("Omit result for a missing delivery.")
        return v


class Plan(ScientificModel):
    papers: list[PaperId] = Field(min_length=1)
    quantities: list[QuantityId] = Field(min_length=1)

    @field_validator("papers", "quantities")
    @classmethod
    def unique(cls, items):
        if len(items) != len(set(items)):
            raise ValueError("Plan entries must be unique.")
        return items


class Manifest(ScientificModel):
    format_version: FormatVersion
    format: Literal["hvs.scoring-manifest"]
    papers: list[Entry] = Field(min_length=1)
    quantities: list[QuantityId] = Field(
        default_factory=lambda: list(load_rules().quantity_ids)
    )


class Snapshot(ScientificModel):
    gold: GoldAnnotation
    annotation_sha256: Sha
    git: dict[str, str | None]
    run: FinalRun | None = None
    contribution: LiteratureContribution | None = None
    quote_mismatches: list[QuoteMismatch]

    @model_validator(mode="after")
    def verify(self):
        meta = self.gold.metadata
        if meta.rules != load_rules().fingerprint:
            raise ValueError("Gold rules differ from current rules.")
        if self.run and (
            self.run.arxiv_id,
            self.run.arxiv_version,
            self.run.rules,
            self.run.pdf.sha256,
        ) != (meta.arxiv_id, meta.version, meta.rules, meta.material.sha256):
            raise ValueError(
                "Delivery and Gold disagree on paper, version, rules or PDF."
            )
        delivered = self.run is not None and self.run.completion != "failed"
        if delivered != (self.contribution is not None) or (
            not delivered and self.quote_mismatches
        ):
            raise ValueError("Snapshot content differs from delivery state.")
        if self.contribution:
            if (
                self.contribution.metadata.arxiv_id,
                self.contribution.metadata.version,
            ) != (meta.arxiv_id, meta.version):
                raise ValueError("Contribution identity differs from Gold.")
            for star in self.contribution.stars:
                unique_quantities(star)
        return self


class Bundle(ScientificModel):
    format_version: FormatVersion
    format: Literal["hvs.scoring-inputs"]
    rules: RulesFingerprint
    scheme: RulesFingerprint
    software_version: NonEmptyText
    plan: Plan
    snapshots: list[Snapshot]
    input_sha256: Sha


def _git(folder):
    def observe(*args):
        p = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(folder), *args],
            check=False,
            capture_output=True,
            text=True,
        )
        return p.stdout.rstrip() if p.returncode == 0 else None

    return {
        "commit": observe("rev-parse", "HEAD"),
        "status": observe(
            "status", "--porcelain", "--", "annotation.json", "paper.pdf"
        ),
    }


def _snapshot(root, entry):
    folder = safe_path(root / entry.gold)
    if not folder.is_dir() or {p.name for p in folder.iterdir()} != {
        "paper.pdf",
        "annotation.json",
    }:
        raise ValueError(
            "Manifest gold must be a paper directory containing only annotation.json and paper.pdf."
        )
    gold, raw, _ = checked(folder)
    if gold.metadata.arxiv_id != entry.arxiv_id:
        raise ValueError("Manifest paper differs from Gold.")
    result = (
        read_final_result(safe_path(root / entry.result), allow_failed=True)
        if entry.result
        else None
    )
    return Snapshot(
        gold=gold,
        annotation_sha256=digest(raw),
        git=_git(folder),
        run=result.run if result else None,
        contribution=result.contribution if result else None,
        quote_mismatches=result.audit.quote_mismatches
        if result and result.audit
        else [],
    )


def _report(bundle):
    if (
        bundle.rules != load_rules().fingerprint
        or bundle.scheme.model_dump() != scheme()
    ):
        raise ValueError("Frozen rules or scoring scheme differs from this evaluator.")
    if [s.gold.metadata.arxiv_id for s in bundle.snapshots] != bundle.plan.papers:
        raise ValueError("Gold snapshots differ from the plan.")
    papers = [
        score_paper(
            s.gold,
            s.contribution.stars if s.contribution else [],
            s.run.completion if s.run else "missing",
            bundle.plan.quantities,
            len(s.quote_mismatches),
        )
        for s in bundle.snapshots
    ]
    return {
        "format": "hvs.scoring-report",
        "format_version": 1,
        "plan": bundle.plan.model_dump(),
        "rules": bundle.rules.model_dump(),
        "scheme": bundle.scheme.model_dump(),
        "input_sha256": bundle.input_sha256,
        "micro": aggregate(papers),
        "papers": papers,
    }


def replay(inputs):
    """Verify a frozen scoring-inputs file and recompute its report offline."""
    data = parse(read_bytes(inputs))
    if not isinstance(data, dict) or data.get("input_sha256") != digest(
        canonical({k: v for k, v in data.items() if k != "input_sha256"}).encode()
    ):
        raise ValueError("Frozen input digest mismatch.")
    return _report(Bundle.model_validate(data))


def score_manifest(manifest, output):
    """Verify the plan and publish a replay-checked report in a new directory."""
    path = safe_path(manifest)
    manifest = Manifest.model_validate(parse(read_bytes(path)))
    plan = Plan(
        papers=[p.arxiv_id for p in manifest.papers], quantities=manifest.quantities
    )
    output = safe_path(output).resolve()
    snapshots = [_snapshot(path.parent, p) for p in manifest.papers]
    # Compare filesystem identities: path spelling can differ on a case-insensitive volume.
    ancestors = {
        (stat.st_dev, stat.st_ino)
        for directory in (output, *output.parents)
        if directory.exists()
        for stat in [directory.stat()]
    }
    for entry in manifest.papers:
        for source in (entry.gold, entry.result):
            if source:
                stat = (path.parent / source).stat()
                if (stat.st_dev, stat.st_ino) in ancestors:
                    raise ValueError(
                        "Output must be outside every input paper directory."
                    )
    data = {
        "format": "hvs.scoring-inputs",
        "format_version": 1,
        "rules": load_rules().fingerprint.model_dump(),
        "scheme": scheme(),
        "software_version": version("hvs-catalog"),
        "plan": plan.model_dump(),
        "snapshots": [s.model_dump(mode="json", exclude_none=True) for s in snapshots],
    }
    data["input_sha256"] = digest(canonical(data).encode())
    report = _report(Bundle.model_validate(data))
    with output_directory(output) as out:
        inputs = out / "scoring-inputs.json"
        inputs.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if replay(inputs) != report:
            raise ValueError("Frozen replay differs from original report.")
        (out / "scoring-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        write_tables(out, report)
    return report
