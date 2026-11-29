"""Gold reference schema, material validation and exact annotation comparison."""

from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from hvs_catalog.science import (
    SHA256_PATTERN,
    LiteratureContribution,
    LiteratureContributionType,
    LiteratureIdentifier,
    LiteratureMetadata,
    LiteratureQuantity,
    LiteratureStar,
    LiteratureValue,
    RulesFingerprint,
    ScientificModel,
    load_rules,
)
from hvs_catalog.storage import safe_paper_dirname

from ._io import (
    FormatVersion,
    canonical,
    digest,
    has_disk_name,
    parse,
    read_bytes,
    safe_path,
)


class PdfEvidence(ScientificModel):
    page: int = Field(ge=1)
    location: str = Field(pattern=r"\S")


Evidence = Annotated[list[PdfEvidence], Field(min_length=1)]


class PdfIdentifier(LiteratureIdentifier):
    evidence: Evidence


class PdfType(LiteratureContributionType):
    evidence: Evidence


class PdfValue(LiteratureValue):
    evidence: Evidence


class PdfQuantity(LiteratureQuantity):
    values: list[PdfValue] = Field(min_length=1)


def unique_quantities(star):
    if len({q.quantity for q in star.quantities}) != len(star.quantities):
        raise ValueError("Each star must have unique quantities.")


class PdfStar(LiteratureStar):
    identifiers: list[PdfIdentifier] = Field(min_length=1)
    contribution_type: PdfType
    quantities: list[PdfQuantity]

    @model_validator(mode="after")
    def unique_groups(self):
        unique_quantities(self)
        return self


class Material(ScientificModel):
    path: Literal["paper.pdf"]
    sha256: str = Field(pattern=SHA256_PATTERN)


class GoldMetadata(LiteratureMetadata):
    format: Literal["hvs.gold-annotation"]
    format_version: FormatVersion
    rules: RulesFingerprint
    material: Material


class GoldAnnotation(LiteratureContribution):
    metadata: GoldMetadata
    stars: list[PdfStar]


def evidence_items(stars):
    for star in stars:
        for item in (*star.identifiers, star.contribution_type):
            yield from item.evidence
        for group in star.quantities:
            for value in group.values:
                yield from value.evidence


def annotation(path):
    path = safe_path(path)
    source = path / "annotation.json" if path.is_dir() else path
    raw = read_bytes(source)
    return GoldAnnotation.model_validate(parse(raw)), raw, source.parent


def checked(path):
    doc, raw, folder = annotation(path)
    folder = folder.resolve(strict=True)
    parent = folder.parent
    if (
        parent.name.casefold() == "data"
        and has_disk_name(parent, "data")
        and (
            not has_disk_name(folder, safe_paper_dirname(doc.metadata.arxiv_id))
            or {item.name for item in folder.iterdir()}
            != {"annotation.json", "paper.pdf"}
        )
    ):
        raise ValueError("Invalid published Gold directory name or contents.")
    if doc.metadata.rules != load_rules().fingerprint:
        raise ValueError("Gold science rules differ from current rules.")
    pdf = read_bytes(folder / "paper.pdf")
    if digest(pdf) != doc.metadata.material.sha256:
        raise ValueError("Gold PDF digest mismatch.")
    if not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise ValueError("Invalid PDF header or EOF marker.")
    try:
        reader = PdfReader(BytesIO(pdf), strict=True)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDF.")
        pages = len(reader.pages)
    except (PyPdfError, KeyError, IndexError, TypeError, OverflowError) as exc:
        raise ValueError("Unreadable PDF.") from exc
    if not pages or any(e.page > pages for e in evidence_items(doc.stars)):
        raise ValueError("PDF has no pages or evidence refers beyond the last page.")
    return doc, raw, pdf


@dataclass(frozen=True)
class GoldCheck:
    errors: tuple[str, ...]

    @property
    def ready(self):
        return not self.errors


def check_gold(path):
    """Check a draft annotation and its sibling PDF; return English diagnostics."""
    try:
        checked(path)
    except (OSError, ValueError) as exc:
        return GoldCheck((str(exc),))
    return GoldCheck(())


def compare_gold(before, after):
    """Diff exact annotation bytes and scientific records for the same paper."""
    old, old_bytes, _ = annotation(before)
    new, new_bytes, _ = annotation(after)
    if old.metadata.arxiv_id != new.metadata.arxiv_id:
        raise ValueError("Gold comparison requires the same paper.")
    names = [{i.value for i in s.identifiers} for s in new.stars]
    edges = [
        [j for j, ids in enumerate(names) if any(i.value in ids for i in s.identifiers)]
        for s in old.stars
    ]
    degree = Counter(j for row in edges for j in row)
    pairs = {
        i: row[0]
        for i, row in enumerate(edges)
        if len(row) == 1 and degree[row[0]] == 1
    }
    changes = []

    def change(path, left, right):
        if left != right:
            changes.append({"path": path, "before": left, "after": right})

    def ordered(items):
        return sorted((item.model_dump() for item in items), key=canonical)

    change("metadata", old.metadata.model_dump(), new.metadata.model_dump())
    change("notes", old.notes, new.notes)
    for i, star in enumerate(old.stars):
        if i not in pairs:
            change(f"before.stars[{i}]", star.model_dump(), None)
            continue
        j = pairs[i]
        other = new.stars[j]
        path = f"stars[{i}] -> stars[{j}]"
        change(
            path + ".identifiers", ordered(star.identifiers), ordered(other.identifiers)
        )
        change(
            path + ".contribution_type",
            star.contribution_type.model_dump(),
            other.contribution_type.model_dump(),
        )
        left = {q.quantity: ordered(q.values) for q in star.quantities}
        right = {q.quantity: ordered(q.values) for q in other.quantities}
        for key in sorted(left.keys() | right.keys()):
            change(path + ".quantities." + key, left.get(key, []), right.get(key, []))
    unmatched_after = [j for j in range(len(names)) if j not in pairs.values()]
    for j in unmatched_after:
        change(f"after.stars[{j}]", None, new.stars[j].model_dump())
    return {
        "arxiv_id": old.metadata.arxiv_id,
        "before_annotation_sha256": digest(old_bytes),
        "after_annotation_sha256": digest(new_bytes),
        "matches": [{"before": i, "after": j} for i, j in pairs.items()],
        "unmatched_before": [i for i in range(len(edges)) if i not in pairs],
        "unmatched_after": unmatched_after,
        "changes": changes,
    }
