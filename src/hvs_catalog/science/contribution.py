"""Strict scientific content models and pure JSON validation/serialization."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .rules import load_rules

NonEmptyText = Annotated[str, Field(min_length=1)]
QuantityId = Literal[load_rules().quantity_ids]  # type: ignore[valid-type]

ARXIV_ID_PATTERN = r"^(?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z-]+(?:\.[A-Z]{2})?/[0-9]{7})$"
ARXIV_VERSION_PATTERN = r"^v[1-9][0-9]*$"


class ScientificModel(BaseModel):
    """Base model enforcing strict types, no extra fields, and validated mutation."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        validate_assignment=True,
    )


class LiteratureMetadata(ScientificModel):
    """Bibliographic identity of the fixed paper version."""

    arxiv_id: str = Field(
        pattern=ARXIV_ID_PATTERN,
        description="Bare arXiv identifier, without a version suffix.",
    )
    version: str = Field(
        pattern=ARXIV_VERSION_PATTERN,
        description="arXiv paper version, such as v1; not a format version.",
    )
    title: NonEmptyText = Field(description="Paper title.")
    authors: list[NonEmptyText] = Field(description="Paper authors in reported order.")


class TextEvidence(ScientificModel):
    """An evidence excerpt attributed to one supplied text block."""

    location: str = Field(
        pattern=r"^T:p[1-9][0-9]*-b[0-9]+$",
        description="Complete text location, such as T:p3-b5.",
    )
    quote: NonEmptyText = Field(description="Faithful excerpt from this text block.")


class ImageEvidence(ScientificModel):
    """A supplied image location without a text transcription."""

    location: str = Field(
        pattern=r"^I:p[1-9][0-9]*-b[0-9]+$",
        description="Complete image location, such as I:p5-b6.",
    )


LiteratureEvidence = TextEvidence | ImageEvidence
EvidenceList = Annotated[list[LiteratureEvidence], Field(min_length=1)]


class LiteratureIdentifier(ScientificModel):
    """One reported identifier and its supporting evidence."""

    value: NonEmptyText = Field(description="Star identifier.")
    evidence: EvidenceList = Field(description="Evidence for this identifier.")


class LiteratureContributionType(ScientificModel):
    """The paper's contribution to this star."""

    value: Literal["candidates_found", "follow_up"] = Field(
        description="Contribution category. Scientific inclusion rules are separate."
    )
    evidence: EvidenceList = Field(description="Evidence for this contribution type.")


def _value_schema(schema: dict[str, Any]) -> None:
    """Expose omitted optional fields and numerical constraints in JSON Schema."""
    for prop in schema["properties"].values():
        if prop.get("default", ...) is None:
            prop.pop("default")
            alternatives = prop.pop("anyOf")
            prop.update(
                next(item for item in alternatives if item.get("type") != "null")
            )
    schema.update(
        {
            "oneOf": [
                {
                    "required": ["value"],
                    "not": {
                        "anyOf": [
                            {"required": ["lower_bound"]},
                            {"required": ["upper_bound"]},
                        ]
                    },
                },
                {
                    "anyOf": [
                        {"required": ["lower_bound"]},
                        {"required": ["upper_bound"]},
                    ],
                    "not": {
                        "anyOf": [
                            {"required": [name]}
                            for name in ("value", "error", "lower_error", "upper_error")
                        ]
                    },
                },
            ],
            "not": {
                "required": ["error"],
                "anyOf": [
                    {"required": ["lower_error"]},
                    {"required": ["upper_error"]},
                ],
            },
            "dependentRequired": {
                "lower_inclusive": ["lower_bound"],
                "upper_inclusive": ["upper_bound"],
            },
        }
    )


_OptionalText = Annotated[
    NonEmptyText | None, Field(exclude_if=lambda value: value is None)
]
_OptionalBool = Annotated[bool | None, Field(exclude_if=lambda value: value is None)]


class LiteratureValue(ScientificModel):
    """One point value, one-sided limit, or pure interval with local evidence."""

    model_config = ConfigDict(json_schema_extra=_value_schema)

    value: _OptionalText = Field(default=None, description="Reported point value.")
    error: _OptionalText = Field(default=None, description="Reported symmetric error.")
    lower_error: _OptionalText = Field(
        default=None, description="Reported lower error, preserving its original sign."
    )
    upper_error: _OptionalText = Field(
        default=None, description="Reported upper error, preserving its original sign."
    )
    lower_bound: _OptionalText = Field(
        default=None, description="Reported lower limit or interval endpoint."
    )
    upper_bound: _OptionalText = Field(
        default=None, description="Reported upper limit or interval endpoint."
    )
    lower_inclusive: _OptionalBool = Field(
        default=None, description="Whether the reported lower bound is included."
    )
    upper_inclusive: _OptionalBool = Field(
        default=None, description="Whether the reported upper bound is included."
    )
    unit: _OptionalText = Field(default=None, description="Unit, when applicable.")
    condition: _OptionalText = Field(
        default=None,
        description="Relevant method, model, reference frame, or statistical meaning.",
    )
    evidence: EvidenceList = Field(
        description="Evidence for this value and its context."
    )

    @field_validator("*", mode="before")
    @classmethod
    def _reject_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit unreported fields instead of using null.")
        return value

    @model_validator(mode="after")
    def _check_form(self) -> Self:
        has_point = self.value is not None
        has_bound = self.lower_bound is not None or self.upper_bound is not None
        has_asymmetric = self.lower_error is not None or self.upper_error is not None
        if has_point == has_bound:
            raise ValueError("Provide either a point value or bounds, not both.")
        if has_bound and (self.error is not None or has_asymmetric):
            raise ValueError("Bounds cannot have error fields.")
        if self.error is not None and has_asymmetric:
            raise ValueError("Symmetric and asymmetric errors cannot be combined.")
        if self.lower_inclusive is not None and self.lower_bound is None:
            raise ValueError("lower_inclusive requires lower_bound.")
        if self.upper_inclusive is not None and self.upper_bound is None:
            raise ValueError("upper_inclusive requires upper_bound.")
        return self


class LiteratureQuantity(ScientificModel):
    """Reported values grouped by one canonical physical quantity identifier."""

    quantity: QuantityId = Field(
        description="Short quantity identifier from the scientific rules."
    )
    values: list[LiteratureValue] = Field(
        min_length=1, description="Reported values, each with its own evidence."
    )


class LiteratureStar(ScientificModel):
    """This paper's contribution to one star; cross-paper association is separate."""

    identifiers: list[LiteratureIdentifier] = Field(
        min_length=1, description="Identifiers with individual evidence."
    )
    contribution_type: LiteratureContributionType
    quantities: list[LiteratureQuantity] = Field(
        description="Retained quantities; may be empty if no values are retained."
    )


class LiteratureContribution(ScientificModel):
    """The complete literature_contribution.json scientific document."""

    metadata: LiteratureMetadata
    stars: list[LiteratureStar] = Field(
        description="Contributions to individual stars; may be empty."
    )
    notes: list[NonEmptyText] = Field(
        description=(
            "Brief notes about relevant exclusions, suspected errors, ambiguities, "
            "and handling decisions with their basis. Put the roster note first. "
            "Follow it with quantity notes in saved roster order. Prefix each "
            "quantity note with that star's first identifier and ': '. "
            "Omit empty notes. Use an empty array when no note is necessary. "
            "Notes do not replace field evidence."
        )
    )


def parse_contribution(payload: str | bytes | dict[str, Any]) -> LiteratureContribution:
    """Validate a scientific contribution from JSON text, bytes, or a mapping."""
    if isinstance(payload, (str, bytes)):
        return LiteratureContribution.model_validate_json(payload)
    return LiteratureContribution.model_validate(payload)


def dump_contribution(document: LiteratureContribution) -> str:
    """Re-validate and serialize a contribution to deterministic UTF-8 JSON text."""
    validated = LiteratureContribution.model_validate(
        document.model_dump(mode="python")
    )
    return (
        json.dumps(validated.model_dump(mode="json"), ensure_ascii=False, indent=2)
        + "\n"
    )
