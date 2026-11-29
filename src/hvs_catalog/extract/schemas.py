"""Tool submission JSON Schemas derived from hvs_catalog.science models."""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, Field

from ..science import (
    LiteratureContributionType,
    LiteratureIdentifier,
    LiteratureQuantity,
    ScientificModel,
)


class RosterStar(ScientificModel):
    """One validated candidate star submitted in the roster stage."""

    identifiers: list[LiteratureIdentifier] = Field(
        min_length=1, description="Star identifiers for this star."
    )
    contribution_type: LiteratureContributionType


class RosterSubmission(ScientificModel):
    """Fixed scientific submission payload for submit_roster."""

    stars: list[RosterStar] = Field(
        description="One entry per star. Use an empty array if no star meets the scientific rules."
    )
    notes: str = Field(
        description=(
            "For each star discussed, include one star identifier. "
            "If a note discusses a passage or image, include its complete location. "
            "Use an empty string if no note is necessary."
        )
    )


class QuantitySubmission(ScientificModel):
    """Fixed scientific submission payload for submit_quantities."""

    quantities: list[LiteratureQuantity] = Field(
        description=(
            "One entry per quantity with at least one retained value. "
            "Use an empty array if no value meets the scientific rules."
        )
    )
    notes: str = Field(
        description=(
            "If a note discusses a passage or image, include its complete location. "
            "Use an empty string if no note is necessary."
        )
    )


def _derive_submission_schema(
    model: type[BaseModel], names: dict[str, str]
) -> dict[str, Any]:
    """Preserve scientific constraints while naming and documenting tool definitions."""
    schema = deepcopy(model.model_json_schema())

    def clean(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("title", None)
            if "$ref" in node:
                name = node["$ref"].removeprefix("#/$defs/")
                node["$ref"] = "#/$defs/" + names.get(name, name)
            if "anyOf" in node and {
                x.get("$ref", "").split("/")[-1] for x in node["anyOf"]
            } == {"TextEvidence", "ImageEvidence"}:
                node["oneOf"] = node.pop("anyOf")
            for child in node.values():
                clean(child)
        elif isinstance(node, list):
            for child in node:
                clean(child)

    clean(schema)
    schema.pop("description", None)
    definitions = schema["$defs"] = {
        names.get(name, name): value for name, value in schema["$defs"].items()
    }
    evidence_list: dict[str, Any] | None = None
    for definition in definitions.values():
        definition.pop("description", None)
        properties = definition.get("properties", {})
        if "evidence" not in properties:
            continue
        evidence = properties["evidence"].copy()
        description = evidence.pop("description")
        if evidence_list is not None and evidence != evidence_list:
            raise ValueError("Submission fields must share the evidence contract.")
        evidence_list = evidence
        properties["evidence"] = {
            "$ref": "#/$defs/EvidenceList",
            "description": description,
        }
    if evidence_list is None:
        raise ValueError("A submission must contain evidence fields.")
    definitions["EvidenceList"] = {
        **evidence_list,
        "description": "Use separate items for different locations.",
    }
    text = definitions["TextEvidence"]
    text["description"] = "Evidence from text or a caption."
    text["properties"]["location"]["description"] = (
        "Copy the complete T: location, such as T:p3-b5. "
        "Exclude LOCATION and the block type."
    )
    text["properties"]["quote"]["description"] = (
        "Copy a nonempty excerpt from the corresponding text block without changes. "
        "Keep its original language."
    )
    image = definitions["ImageEvidence"]
    image["description"] = "Evidence from an image. Do not include a quote field."
    image["properties"]["location"]["description"] = (
        "Copy the complete I: location, such as I:p5-b6. Exclude LOCATION."
    )
    return schema


@lru_cache(maxsize=1)
def _cached_roster_schema() -> dict[str, Any]:
    schema = _derive_submission_schema(
        RosterSubmission,
        {
            "RosterStar": "Star",
            "LiteratureIdentifier": "Identifier",
            "LiteratureContributionType": "ContributionType",
        },
    )
    identifier = schema["$defs"]["Identifier"]["properties"]
    identifier["value"]["description"] = "The star identifier."
    identifier["evidence"]["description"] = "Evidence for this star identifier."
    contribution = schema["$defs"]["ContributionType"]["properties"]
    contribution["value"]["description"] = (
        "The contribution category defined in the scientific rules."
    )
    contribution["evidence"]["description"] = "Evidence for this contribution category."
    return schema


@lru_cache(maxsize=1)
def _cached_quantities_schema() -> dict[str, Any]:
    schema = _derive_submission_schema(
        QuantitySubmission,
        {"LiteratureQuantity": "Quantity", "LiteratureValue": "Value"},
    )
    quantity = schema["$defs"]["Quantity"]["properties"]
    quantity["quantity"]["description"] = (
        "The quantity identifier from the scientific rules."
    )
    quantity["values"]["description"] = "The results for this quantity."
    value = schema["$defs"]["Value"]
    value["description"] = (
        "For each result, provide either a point value with any reported errors or one or two bounds. "
        "Include only the error sides that the paper reports. "
        "Do not combine symmetric and asymmetric errors. "
        "Use both bound fields for a pure interval.\n\n"
        "Preserve signs, precision, trailing zeros, coordinate notation, and unevaluated expressions.\n\n"
        "Omit optional fields when the paper does not report the corresponding information. "
        "Do not use null, empty strings, or default values."
    )
    properties = value["properties"]
    for side in ("lower", "upper"):
        properties[side + "_error"]["description"] = f"Reported {side} error."
        properties[side + "_inclusive"]["description"] = (
            f"Include only when the paper explicitly includes or excludes the {side} endpoint. "
            "Use true for inclusion and false for exclusion."
        )
    properties["unit"]["description"] = (
        "Specify the units for the point value or bounds and any reported errors. "
        "If the point value and errors use different units, state both units here. "
        "For example, `deg ± mas` means a point value in degrees with errors in milliarcseconds. "
        "Preserve the reported numbers without conversion. "
        "Do not put error units only in `condition` or `notes`."
    )
    properties["condition"]["description"] = (
        "Relevant method, model, reference frame, or statistical meaning. "
        "Include applicable confidence levels and quantiles when the paper reports them."
    )
    properties["evidence"]["description"] = (
        "Evidence for this result, including its numerical components, unit, and condition."
    )
    return schema


def roster_tool_schema() -> dict[str, Any]:
    """Return a fresh copy of the submit_roster JSON Schema."""
    return deepcopy(_cached_roster_schema())


def quantities_tool_schema() -> dict[str, Any]:
    """Return a fresh copy of the submit_quantities JSON Schema."""
    return deepcopy(_cached_quantities_schema())
