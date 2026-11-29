"""CSV diagnostics and aligned multi-report comparison."""

import csv
import json

from hvs_catalog.science import RulesFingerprint

from ._io import output_directory, parse, read_bytes


def _summary(metrics):
    return {
        "delivered_over_planned": metrics["l0"]["delivered_over_planned"],
        "valid_over_planned": metrics["l0"]["valid_over_planned"],
        "star_f1": metrics["l1"]["f1"],
        "value_f1": metrics["l2"]["f1"],
        "contribution_accuracy": metrics["roster_details"]["contribution_accuracy"],
    }


def _csv(path, fields, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_tables(out, report):
    papers = report["papers"]
    summaries = []
    for p in papers:
        row = {field: p[field] for field in ("arxiv_id", "version", "completion")}
        row.update({field: p["l0"][field] for field in ("delivered", "format_valid")})
        for level in ("l1", "l2"):
            for field, value in p[level].items():
                column = (
                    f"{level}_{field}"
                    if field in {"precision", "recall", "f1"}
                    else field
                )
                row[column] = value
        row.update(p["roster_details"])
        row["correct_empty"] = p["correct_empty"]
        summaries.append(row)
    _csv(out / "papers.csv", summaries[0], summaries)
    quantities = [
        dict(arxiv_id=p["arxiv_id"], quantity=q, **metrics)
        for p in papers
        for q, metrics in p["quantities"].items()
    ]
    _csv(out / "quantities.csv", quantities[0], quantities)
    fields = [
        "arxiv_id",
        "layer",
        "status",
        "quantity",
        "gold_path",
        "prediction_path",
        "fields",
        "basis",
    ]
    _csv(
        out / "differences.csv",
        fields,
        (
            dict(
                arxiv_id=p["arxiv_id"],
                **{
                    k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
                    for k, v in row.items()
                },
            )
            for p in papers
            for row in p["pairings"]
            if row["status"] != "matched"
        ),
    )


def _table(rows):
    def cell(v):
        text = f"{v:.4f}" if isinstance(v, float) else str(v if v is not None else "—")
        return (
            text.replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\n", " ")
            .replace("\r", " ")
        )

    def line(values):
        return "| " + " | ".join(map(cell, values)) + " |"

    return "\n".join(
        [line(rows[0]), line(["---"] * len(rows[0])), *(line(r.values()) for r in rows)]
    )


def compare_reports(reports, output):
    """Compare labeled (label, scoring-report path) pairs on identical plans."""
    entries = list(reports.items() if isinstance(reports, dict) else reports)
    labels = [k for k, _ in entries]
    if (
        len(labels) < 2
        or len(set(labels)) != len(labels)
        or any(not isinstance(k, str) or not k.strip() for k in labels)
    ):
        raise ValueError("Provide two or more unique nonblank report labels.")
    scope = None
    totals = []
    papers = []
    for label, path in entries:
        r = parse(read_bytes(path))
        if (
            r["format"] != "hvs.scoring-report"
            or type(r["format_version"]) is not int
            or r["format_version"] != 1
        ):
            raise ValueError("Unsupported scoring report.")
        key = {k: r[k] for k in ("plan", "scheme", "rules")}
        for name in ("rules", "scheme"):
            RulesFingerprint.model_validate(key[name])
        if scope is not None and key != scope:
            raise ValueError("Report plans, quantities, rules or schemes differ.")
        scope = key
        if [p["arxiv_id"] for p in r["papers"]] != r["plan"]["papers"]:
            raise ValueError("Report papers differ from the plan.")
        totals.append(dict(label=label, **_summary(r["micro"])))
        papers.extend(
            dict(
                arxiv_id=p["arxiv_id"],
                label=label,
                completion=p["completion"],
                **_summary(p),
            )
            for p in r["papers"]
        )
    paper_order = {key: i for i, key in enumerate(scope["plan"]["papers"])}
    papers.sort(key=lambda row: paper_order[row["arxiv_id"]])
    result = dict(
        format="hvs.scoring-comparison",
        format_version=1,
        **scope,
        totals=totals,
        papers=papers,
    )
    with output_directory(output) as out:
        (out / "comparison.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (out / "comparison.md").write_text(
            "# Scoring comparison\n\n"
            + _table(totals)
            + "\n\n## Papers\n\n"
            + _table(papers)
            + "\n",
            encoding="utf-8",
        )
    return result
