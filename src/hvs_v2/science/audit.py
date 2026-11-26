"""Non-blocking literal quote audit and its exact scientific result binding."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field

from .contribution import (
    ARXIV_ID_PATTERN,
    ARXIV_VERSION_PATTERN,
    LiteratureContribution,
    NonEmptyText,
    ScientificModel,
)

SHA256_PATTERN = r"^[0-9a-f]{64}$"


class ArtifactRef(ScientificModel):
    """Reference to a sibling or bounded file pinned by its SHA-256 digest."""

    path: NonEmptyText
    sha256: str = Field(pattern=SHA256_PATTERN)


class QuoteMismatch(ScientificModel):
    """One text quote that did not appear verbatim in its cited text block."""

    result_path: str = Field(
        description="RFC 6901 JSON Pointer to the evidence in the bound scientific result."
    )
    location: str
    quote: str = Field(description="The submitted quote, preserved without changes.")
    reason: Literal["whitespace_difference", "exact_match_elsewhere", "unknown"]


class AuditMetadata(ScientificModel):
    """Identity and exact scientific file binding of an evidence audit."""

    arxiv_id: str = Field(pattern=ARXIV_ID_PATTERN)
    arxiv_version: str = Field(
        pattern=ARXIV_VERSION_PATTERN,
        description="The source paper version, such as v1.",
    )
    result_ref: ArtifactRef


class EvidenceAudit(ScientificModel):
    """Non-blocking quote observations bound to one literature contribution."""

    metadata: AuditMetadata
    quote_mismatches: list[QuoteMismatch]


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def audit_quotes(
    payload: LiteratureContribution | Mapping[str, Any],
    text_blocks: Mapping[str, str],
) -> list[QuoteMismatch]:
    """Classify non-verbatim text quotes without modifying text or judging meaning."""
    root: Any = (
        payload.model_dump(mode="json")
        if isinstance(payload, LiteratureContribution)
        else payload
    )
    texts = {
        loc: text
        for loc, text in text_blocks.items()
        if isinstance(loc, str) and loc.startswith("T:") and isinstance(text, str)
    }
    normalized_cache: dict[str, str] = {}
    mismatches: list[QuoteMismatch] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            location = node.get("location")
            quote = node.get("quote")
            if (
                isinstance(location, str)
                and location in texts
                and isinstance(quote, str)
                and quote
                and quote not in texts[location]
            ):
                if location not in normalized_cache:
                    normalized_cache[location] = _normalize_whitespace(texts[location])
                candidate = _normalize_whitespace(quote)
                if candidate and candidate in normalized_cache[location]:
                    reason: Literal[
                        "whitespace_difference", "exact_match_elsewhere", "unknown"
                    ] = "whitespace_difference"
                elif any(
                    quote in other_text
                    for other_loc, other_text in texts.items()
                    if other_loc != location
                ):
                    reason = "exact_match_elsewhere"
                else:
                    reason = "unknown"
                mismatches.append(
                    QuoteMismatch(
                        result_path=path,
                        location=location,
                        quote=quote,
                        reason=reason,
                    )
                )
            for key, child in node.items():
                escaped = str(key).replace("~", "~0").replace("/", "~1")
                walk(child, f"{path}/{escaped}")
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, f"{path}/{index}")

    walk(root, "")
    return mismatches
