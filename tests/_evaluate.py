import hashlib
import json

from pypdf import PdfWriter

from hvs_catalog.science import (
    EvidenceAudit,
    LiteratureContribution,
    dump_contribution,
    load_rules,
)
from hvs_catalog.storage import write_final_result


def make_gold(folder, *, arxiv_id="2401.00001", stars=None):
    folder.mkdir(parents=True)
    pdf = PdfWriter()
    pdf.add_blank_page(width=40, height=40)
    pdf.write(folder / "paper.pdf")
    digest = hashlib.sha256((folder / "paper.pdf").read_bytes()).hexdigest()
    data = {
        "metadata": {
            "arxiv_id": arxiv_id,
            "version": "v1",
            "title": "Test",
            "authors": [],
            "format": "hvs.gold-annotation",
            "format_version": 1,
            "material": {"path": "paper.pdf", "sha256": digest},
            "rules": load_rules().fingerprint.model_dump(),
        },
        "stars": stars or [],
        "notes": [],
    }
    (folder / "annotation.json").write_text(json.dumps(data))
    return data


def star(
    names,
    values=(),
    *,
    quantity="distance",
    prediction=False,
    location=None,
    quote=None,
):
    evidence = (
        (
            [{"location": "T:p1-b0", "quote": quote}]
            if quote
            else [{"location": "I:p1-b0"}]
        )
        if prediction
        else [{"page": 1, "location": location or "Table 1"}]
    )
    return {
        "identifiers": [{"value": name, "evidence": evidence} for name in names],
        "contribution_type": {"value": "follow_up", "evidence": evidence},
        "quantities": [
            {
                "quantity": quantity,
                "values": [dict(**v, evidence=evidence) for v in values],
            }
        ]
        if values
        else [],
    }


def paper(
    root, gold, pred, *, completion="complete", arxiv_id="2401.00001", mismatches=None
):
    folder = root / arxiv_id
    doc = make_gold(folder / "gold", arxiv_id=arxiv_id, stars=gold)
    entry = {"arxiv_id": arxiv_id, "gold": str(folder / "gold")}
    if completion == "missing":
        return entry
    meta = doc["metadata"]
    content = LiteratureContribution(
        metadata={k: meta[k] for k in ("arxiv_id", "title", "version", "authors")},
        stars=pred,
        notes=[],
    )
    audit = EvidenceAudit(
        metadata={
            "arxiv_id": arxiv_id,
            "arxiv_version": "v1",
            "result_ref": {
                "path": "literature_contribution.json",
                "sha256": hashlib.sha256(
                    dump_contribution(content).encode()
                ).hexdigest(),
            },
        },
        quote_mismatches=mismatches or [],
    )
    failed = completion == "failed"
    entry["result"] = str(folder / "result")
    write_final_result(
        folder / "result",
        arxiv_id=arxiv_id,
        arxiv_version="v1",
        completion=completion,
        software_version="synthetic",
        rules=load_rules().fingerprint,
        pdf={"sha256": meta["material"]["sha256"], "origin": {}},
        roster={"status": completion, "issues": [], "rejected": {}},
        stars=[],
        contribution=None if failed else content,
        audit=None if failed else audit,
        error="Synthetic failure" if failed else None,
    )
    return entry


def manifest(root, entries, **kwargs):
    path = root / "manifest.json"
    path.write_text(
        json.dumps(
            dict(
                format="hvs.scoring-manifest",
                format_version=1,
                papers=entries,
                **kwargs,
            )
        )
    )
    return path
