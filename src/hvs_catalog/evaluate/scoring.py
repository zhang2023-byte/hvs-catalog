"""Deterministic paper-local matching and batch micro metrics."""

import re
import unicodedata
from collections import Counter, defaultdict, deque

from ._io import canonical, digest
from .gold import evidence_items

FIELDS = (
    "value",
    "error",
    "lower_error",
    "upper_error",
    "lower_bound",
    "upper_bound",
    "lower_inclusive",
    "upper_inclusive",
    "unit",
)
SCHEME = {
    "version": 1,
    "fields": FIELDS,
    "identity": "NFC, minus and en dash to hyphen, collapse whitespace. Unique gold hit; duplicates share its value pool.",
    "value": "Collapse whitespace, Unicode minus, trim spaces around colon and plus-minus. Exact precision.",
    "approximation": "Only point and bound prefixes ~ ∼ ≈ ≃ about approximately are interchangeable.",
    "error": "Ignore redundant lower minus, upper plus, and symmetric plus-minus on a magnitude.",
    "unit": "Only probability dimensionless (case insensitive) equals omission. km/s and mas/yr accept negative first powers. Equal unit roles collapse.",
    "matching": "Maximum one-to-one exact canonical tuples per gold star and quantity; original order for remaining diagnostics.",
    "metrics": "Micro over all planned papers. Complete and partial are delivered and valid. Empty success requires complete. First matches supply roster details. Undefined ratios are null.",
}


def scheme():
    return {"version": 1, "sha256": digest(canonical(SCHEME).encode())}


def identifier(text):
    return " ".join(
        unicodedata.normalize("NFC", text).replace("−", "-").replace("–", "-").split()
    )


def _unit(text, quantity):
    roles = text.split("±")
    normalized = []
    for role in roles:
        match = re.fullmatch(r"(km s|mas yr)(?:\^-1|-1|\^\{-1\}|⁻¹)", role)
        if (
            quantity in {"bound_probability", "unbound_probability"}
            and role.lower() == "dimensionless"
        ):
            role = "dimensionless"
        normalized.append(match[1].replace(" ", "/") if match else role)
    if len(normalized) == 2 and normalized[0] == normalized[1]:
        normalized = normalized[:1]
    if normalized == ["dimensionless"] and quantity in {
        "bound_probability",
        "unbound_probability",
    }:
        return None
    return "±".join(normalized)


def _field(value, field, quantity):
    raw = getattr(value, field)
    if not isinstance(raw, str):
        return raw
    text = re.sub(r"\s*([:±])\s*", r"\1", " ".join(raw.replace("−", "-").split()))
    if field == "unit":
        return _unit(text, quantity)
    if field in {"value", "lower_bound", "upper_bound"}:
        return re.sub(r"^(?:[~∼≈≃]\s*|about |approximately )", "~", text)
    sign = {"error": "±", "lower_error": "-", "upper_error": "+"}.get(field)
    if (
        sign
        and text.startswith(sign)
        and re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?", text[1:])
    ):
        return text[1:]
    return text


def _values(stars, indices, quantity):
    for i in indices:
        for j, group in enumerate(stars[i].quantities):
            if group.quantity == quantity:
                for k, value in enumerate(group.values):
                    yield (
                        f"/stars/{i}/quantities/{j}/values/{k}",
                        tuple(_field(value, f, quantity) for f in FIELDS),
                    )


def _match(gold, pred):
    """Equality partitions the graph into complete bipartite components.
    Consuming the earliest equal prediction maximizes cardinality in each component.
    """
    available = defaultdict(deque)
    for j, (_, key) in enumerate(pred):
        available[key].append(j)
    matched = []
    missing = []
    used = set()
    for i, (_, key) in enumerate(gold):
        if available[key]:
            j = available[key].popleft()
            used.add(j)
            matched.append((i, j))
        else:
            missing.append(i)
    return matched, missing, [j for j in range(len(pred)) if j not in used]


def _pair_values(gold, pred, quantity, rows):
    matches, left, right = _match(gold, pred)

    def row(status, i=None, j=None, fields=()):
        rows.append(
            {
                "layer": "value",
                "status": status,
                "quantity": quantity,
                "gold_path": gold[i][0] if i is not None else None,
                "prediction_path": pred[j][0] if j is not None else None,
                "fields": list(fields),
            }
        )

    for i, j in matches:
        row("matched", i, j)
    for i, j in zip(left, right):
        row(
            "mismatch",
            i,
            j,
            [
                f
                for f, a, b in zip(FIELDS, gold[i][1], pred[j][1], strict=True)
                if a != b
            ],
        )
    for i in left[len(right) :]:
        row("missing", i)
    for j in right[len(left) :]:
        row("extra", j=j)
    return len(matches)


def ratio(n, d):
    return n / d if d else None


def _rates(correct, pred, gold):
    return {
        "precision": ratio(correct, pred),
        "recall": ratio(correct, gold),
        "f1": ratio(2 * correct, pred + gold),
    }


def l2(c, p, g):
    return dict(correct=c, predicted=p, gold=g, **_rates(c, p, g))


def _metrics(counts, tp, fp, fn, numerical, details):
    planned = sum(counts.values())
    delivered = counts["complete"] + counts["partial"]
    return {
        "l0": {
            "planned": planned,
            "delivered": delivered,
            "format_valid": delivered,
            "completion_counts": dict(counts),
            "delivered_over_planned": ratio(delivered, planned),
            "valid_over_delivered": ratio(delivered, delivered),
            "valid_over_planned": ratio(delivered, planned),
        },
        "l1": dict(tp=tp, fp=fp, fn=fn, **_rates(tp, tp + fp, tp + fn)),
        "l2": numerical,
        "roster_details": dict(
            **details, contribution_accuracy=ratio(details["contribution_correct"], tp)
        ),
    }


def total_l2(metrics):
    metrics = list(metrics)
    return l2(
        *(sum(q[field] for q in metrics) for field in ("correct", "predicted", "gold"))
    )


def score_paper(gold, pred, completion, quantities, mismatches):
    index = defaultdict(set)
    for g, star in enumerate(gold.stars):
        for item in star.identifiers:
            index[identifier(item.value)].add(g)
    pools = defaultdict(list)
    extra = []
    rows = []
    details = {
        "matched_stars": 0,
        "contribution_correct": 0,
        "missing_identifiers": 0,
        "extra_identifiers": 0,
    }
    for p, star in enumerate(pred):
        keys = [identifier(item.value) for item in star.identifiers]
        hits = set().union(*(index[k] for k in keys))
        if len(hits) != 1:
            extra.append(p)
            rows.append(
                {
                    "layer": "star",
                    "status": "ambiguous_identity" if hits else "extra",
                    "prediction_path": f"/stars/{p}",
                    "basis": sorted(hits),
                }
            )
            continue
        g = hits.pop()
        pool = pools[g]
        rows.append(
            {
                "layer": "star",
                "status": "duplicate" if pool else "matched",
                "gold_path": f"/stars/{g}",
                "prediction_path": f"/stars/{p}",
            }
        )
        pool.append(p)
        if len(pool) == 1:
            ref = gold.stars[g]
            details["matched_stars"] += 1
            correct = ref.contribution_type.value == star.contribution_type.value
            details["contribution_correct"] += int(correct)
            rows.append(
                {
                    "layer": "contribution_type",
                    "status": "matched" if correct else "mismatch",
                    "gold_path": f"/stars/{g}/contribution_type",
                    "prediction_path": f"/stars/{p}/contribution_type",
                }
            )
            _, missing, surplus = _match(
                list(enumerate(identifier(i.value) for i in ref.identifiers)),
                list(enumerate(keys)),
            )
            details["missing_identifiers"] += len(missing)
            details["extra_identifiers"] += len(surplus)
            rows.extend(
                {
                    "layer": "identifier",
                    "status": "missing",
                    "gold_path": f"/stars/{g}/identifiers/{i}",
                }
                for i in missing
            )
            rows.extend(
                {
                    "layer": "identifier",
                    "status": "extra",
                    "prediction_path": f"/stars/{p}/identifiers/{i}",
                }
                for i in surplus
            )
    rows.extend(
        {"layer": "star", "status": "missing", "gold_path": f"/stars/{g}"}
        for g in range(len(gold.stars))
        if g not in pools
    )
    metrics = {}
    for q in quantities:
        counts = [0, 0, 0]
        for g in range(len(gold.stars)):
            left = list(_values(gold.stars, [g], q))
            right = list(_values(pred, pools.get(g, []), q))
            counts[0] += _pair_values(left, right, q, rows)
            counts[1] += len(right)
            counts[2] += len(left)
        unmatched = list(_values(pred, extra, q))
        _pair_values([], unmatched, q, rows)
        counts[1] += len(unmatched)
        metrics[q] = l2(*counts)
    tp = len(pools)
    return dict(
        arxiv_id=gold.metadata.arxiv_id,
        version=gold.metadata.version,
        completion=completion,
        correct_empty=not gold.stars and not pred and completion == "complete",
        quantities=metrics,
        pairings=rows,
        evidence_checks={
            "checked": sum(1 for _ in evidence_items(pred)),
            "quote_mismatches": mismatches,
        },
        **_metrics(
            Counter([completion]),
            tp,
            len(pred) - tp,
            len(gold.stars) - tp,
            total_l2(metrics.values()),
            details,
        ),
    )


def aggregate(papers):
    counts = Counter(p["completion"] for p in papers)
    identity = [sum(p["l1"][f] for p in papers) for f in ("tp", "fp", "fn")]
    details = {
        f: sum(p["roster_details"][f] for p in papers)
        for f in (
            "matched_stars",
            "contribution_correct",
            "missing_identifiers",
            "extra_identifiers",
        )
    }
    return _metrics(counts, *identity, total_l2(p["l2"] for p in papers), details)
