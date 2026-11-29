"""Strict JSON parsing, DeepSeek single-trailing-brace normalization, validation, correction, and assembly."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from jsonschema import Draft202012Validator

from ..science import (
    LiteratureContribution,
    LiteratureMetadata,
    LiteratureQuantity,
    LiteratureStar,
    QuoteMismatch,
    audit_quotes,
)
from ._io import canonical_json, sha256_text
from .schemas import RosterStar, quantities_tool_schema, roster_tool_schema

SINGLE_TRAILING_BRACE = "deepseek_single_trailing_brace_v1"

FORMAT_ERRORS = frozenset(
    {
        "missing_or_multiple_tool_calls",
        "wrong_tool",
        "invalid_tool_arguments",
        "truncated",
        "invalid_message",
        "invalid_choices",
        "invalid_finish_reason",
    }
)


@dataclass(frozen=True)
class ValidationIssue:
    """One hard validation diagnostic pinpointed by RFC 6901 JSON Pointer."""

    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "message": self.message}


@dataclass
class SubmissionCheck:
    """Complete validation result for one model submission round."""

    payload: dict[str, Any] | None = None
    issues: list[ValidationIssue] = field(default_factory=list)
    key: Literal["stars", "quantities"] = "stars"
    warnings: list[QuoteMismatch] = field(default_factory=list)

    @property
    def readable(self) -> bool:
        return isinstance(self.payload, dict) and isinstance(
            self.payload.get(self.key), list
        )

    @property
    def notes(self) -> str | None:
        value = self.payload.get("notes") if isinstance(self.payload, dict) else None
        return value if isinstance(value, str) else None

    @property
    def passed(self) -> bool:
        return self.readable and not self.issues


def json_pointer(parts: Sequence[Any]) -> str:
    """Encode a sequence of keys/indices as an RFC 6901 JSON Pointer."""
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def strict_json(text: str) -> Any:
    """Parse JSON strictly, rejecting duplicate object keys and non-finite numbers."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key: " + key)
            result[key] = value
        return result

    def constant(value: str) -> Any:
        raise ValueError("Non-finite JSON value: " + value)

    def number(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("Non-finite JSON number: " + value)
        return parsed

    return json.loads(
        text, object_pairs_hook=pairs, parse_constant=constant, parse_float=number
    )


def _single_trailing_brace_record(arguments: Any) -> dict[str, Any] | None:
    """Remove one extra closing brace after a complete strict JSON object."""
    if not isinstance(arguments, str):
        return None
    try:
        strict_json(arguments)
    except json.JSONDecodeError as exc:
        offset = len(arguments.rstrip(" \t\r\n")) - 1
        if (
            exc.msg != "Extra data"
            or exc.pos != offset
            or arguments[offset:].strip(" \t\r\n") != "}"
        ):
            return None
    except (TypeError, ValueError):
        return None
    else:
        return None
    effective = arguments[:offset] + arguments[offset + 1 :]
    try:
        if not isinstance(strict_json(effective), dict):
            return None
    except (TypeError, ValueError):
        return None
    return {
        "policy": SINGLE_TRAILING_BRACE,
        "path": "/choices/0/message/tool_calls/0/function/arguments",
        "original_sha256": sha256_text(arguments),
        "removed_offset": offset,
        "removed_character": "}",
        "effective_arguments": effective,
    }


def normalize_tool_arguments(
    message: dict[str, Any],
    *,
    finish_reason: str | None,
    expected_tool: str,
    response_policy: str | None,
    body_complete: bool = True,
    sse_done: bool = True,
    stream: bool = True,
    raw_truncated: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply the approved DeepSeek single-trailing-brace normalization with audit record."""
    if (
        response_policy != SINGLE_TRAILING_BRACE
        or not body_complete
        or (stream and not sse_done)
        or raw_truncated
        or finish_reason not in ("stop", "tool_calls")
    ):
        return message, None
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        return message, None
    call = calls[0]
    fn = call.get("function")
    if (
        call.get("type", "function") != "function"
        or not isinstance(fn, dict)
        or fn.get("name") != expected_tool
    ):
        return message, None
    record = _single_trailing_brace_record(fn.get("arguments"))
    if record is None:
        return message, None
    effective = copy.deepcopy(message)
    effective["tool_calls"][0]["function"]["arguments"] = record["effective_arguments"]
    return effective, record


def schema_issues(payload: Any, schema: dict[str, Any]) -> list[ValidationIssue]:
    """Produce stable human-readable schema diagnostics matching legacy rejection records."""
    issues: list[ValidationIssue] = []
    for error in Draft202012Validator(schema).iter_errors(payload):
        path = json_pointer(error.absolute_path)
        if error.validator == "required":
            for name in error.validator_value:
                if name not in error.instance:
                    issues.append(
                        ValidationIssue(
                            path=json_pointer((*error.absolute_path, name)),
                            message="Include this required field.",
                        )
                    )
            continue
        if error.validator == "additionalProperties":
            names = sorted(
                set(error.instance) - set(error.schema.get("properties", {}))
            )
            for name in names:
                issues.append(
                    ValidationIssue(
                        path=json_pointer((*error.absolute_path, name)),
                        message="Remove this field. It is outside the schema.",
                    )
                )
            continue
        if (
            error.validator == "oneOf"
            and isinstance(error.instance, dict)
            and "value" in error.schema.get("properties", {})
            and "evidence" in error.schema.get("properties", {})
        ):
            message = "Use value, with optional errors, or use bounds without value or errors."
        elif error.validator == "not":
            message = "Do not combine error with lower_error or upper_error."
        elif error.validator == "dependentRequired":
            for flag, required in error.validator_value.items():
                if flag in error.instance:
                    for bound in required:
                        if bound not in error.instance:
                            issues.append(
                                ValidationIssue(
                                    path=json_pointer((*error.absolute_path, bound)),
                                    message=f"Include {bound} when {flag} is present.",
                                )
                            )
            continue
        elif error.validator == "oneOf":
            location = (
                error.instance.get("location")
                if isinstance(error.instance, dict)
                else None
            )
            if isinstance(location, str) and location.startswith("I:"):
                message = "Image evidence must contain only location."
            elif isinstance(location, str) and location.startswith("T:"):
                message = (
                    "Text evidence must contain only location and a nonempty quote."
                )
            else:
                message = "Use text evidence with location and quote, or image evidence with location only."
        elif error.validator == "type":
            kind = error.validator_value
            article = "an" if kind[0] in "aeiou" else "a"
            message = f"Use {article} {kind}."
        elif error.validator == "minLength":
            message = "Use a nonempty string."
        elif error.validator == "minItems":
            message = "Include at least one item."
        elif error.validator == "enum":
            message = (
                "Use one of these values: " + ", ".join(error.validator_value) + "."
            )
        elif error.validator == "pattern":
            message = "Use a complete location such as T:p3-b5 or I:p5-b6."
        else:
            message = f"This field fails the schema rule: {error.validator}."
        issues.append(ValidationIssue(path=path, message=message))
    return issues


def evidence_issues(
    payload: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
) -> list[ValidationIssue]:
    """Validate that every cited T:/I: location was actually supplied to the model."""
    issues: list[ValidationIssue] = []

    def walk(item: Any, path: tuple[Any, ...]) -> None:
        if isinstance(item, dict):
            if "location" in item:
                location = item["location"]
                if not isinstance(location, str):
                    issues.append(
                        ValidationIssue(
                            path=json_pointer((*path, "location")),
                            message=f"Location is not in the supplied material: {location!r}.",
                        )
                    )
                elif location.startswith("T:"):
                    if location not in allowed_text:
                        issues.append(
                            ValidationIssue(
                                path=json_pointer((*path, "location")),
                                message=f"Location is not in the supplied material: {location!r}.",
                            )
                        )
                    else:
                        quote = item.get("quote")
                        if not isinstance(quote, str) or not quote:
                            issues.append(
                                ValidationIssue(
                                    path=json_pointer((*path, "quote")),
                                    message=f"Quote is not an unchanged excerpt at {location}.",
                                )
                            )
                elif location.startswith("I:"):
                    if location not in allowed_images:
                        issues.append(
                            ValidationIssue(
                                path=json_pointer((*path, "location")),
                                message=f"Location is not in the supplied material: {location!r}.",
                            )
                        )
                else:
                    issues.append(
                        ValidationIssue(
                            path=json_pointer((*path, "location")),
                            message=f"Location is not in the supplied material: {location!r}.",
                        )
                    )
            for key, child in item.items():
                walk(child, (*path, key))
        elif isinstance(item, list):
            for idx, child in enumerate(item):
                walk(child, (*path, idx))

    walk(payload, ())
    return issues


def roster_payload_issues(
    payload: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
) -> list[ValidationIssue]:
    """Return every structural, citation, and exact-duplicate error on a roster payload."""
    issues = schema_issues(payload, roster_tool_schema())
    issues.extend(evidence_issues(payload, allowed_text, allowed_images))

    stars = payload.get("stars") if isinstance(payload, dict) else None
    owners: dict[str, set[int]] = {}
    if isinstance(stars, list):
        for i, star in enumerate(stars):
            identifiers = star.get("identifiers") if isinstance(star, dict) else None
            if not isinstance(identifiers, list):
                continue
            for identifier in identifiers:
                value = (
                    identifier.get("value") if isinstance(identifier, dict) else None
                )
                if isinstance(value, str) and value:
                    owners.setdefault(value, set()).add(i)
        for value, indices in sorted(owners.items()):
            if len(indices) > 1:
                sorted_idx = sorted(indices)
                for i in sorted_idx:
                    issues.append(
                        ValidationIssue(
                            path=f"/stars/{i}/identifiers",
                            message=f"Star identifier {value!r} occurs in entries {sorted_idx}.",
                        )
                    )
    return issues


def quantities_payload_issues(
    payload: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
) -> list[ValidationIssue]:
    """Return every structural, citation, and duplicate-quantity error on a quantities payload."""
    issues = schema_issues(payload, quantities_tool_schema())
    issues.extend(evidence_issues(payload, allowed_text, allowed_images))

    groups = payload.get("quantities") if isinstance(payload, dict) else None
    owners: dict[str, list[int]] = {}
    if isinstance(groups, list):
        for index, group in enumerate(groups):
            quantity = group.get("quantity") if isinstance(group, dict) else None
            if isinstance(quantity, str):
                owners.setdefault(quantity, []).append(index)
        for quantity, indices in sorted(owners.items()):
            if len(indices) > 1:
                for index in indices:
                    issues.append(
                        ValidationIssue(
                            path=f"/quantities/{index}/quantity",
                            message=(
                                f"Quantity {quantity!r} occurs in groups {indices}. "
                                "Submit one group for this quantity."
                            ),
                        )
                    )
    return issues


def _check_submission_message(
    message: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
    *,
    tool: Literal["submit_roster", "submit_quantities"],
    key: Literal["stars", "quantities"],
    protocol_error: str | None = None,
) -> SubmissionCheck:
    calls = message.get("tool_calls") if isinstance(message, dict) else None
    if (
        not isinstance(calls, list)
        or len(calls) != 1
        or not isinstance(calls[0], dict)
        or not isinstance(calls[0].get("function"), dict)
        or calls[0]["function"].get("name") != tool
        or calls[0].get("type", "function") != "function"
    ):
        issues = [
            ValidationIssue(path="/tool_calls", message=f"Call {tool} exactly once.")
        ]
        return SubmissionCheck(issues=issues, key=key)

    try:
        arguments = calls[0]["function"]["arguments"]
        if not isinstance(arguments, str):
            raise TypeError("Tool arguments must be a JSON string")
        payload = strict_json(arguments)
    except (ValueError, TypeError, KeyError) as exc:
        return SubmissionCheck(
            issues=[ValidationIssue(path="/arguments", message=str(exc))],
            key=key,
        )

    validator = roster_payload_issues if key == "stars" else quantities_payload_issues
    issues = validator(payload, allowed_text, allowed_images)
    if message.get("content") not in (None, ""):
        issues.append(
            ValidationIssue(
                path="/content",
                message="Do not return text outside the tool call.",
            )
        )
    if not isinstance(calls[0].get("id"), str) or not calls[0]["id"]:
        issues.append(
            ValidationIssue(
                path="/tool_calls/0/id",
                message="The tool call has no valid identifier.",
            )
        )
    if protocol_error and not issues:
        issues.append(
            ValidationIssue(
                path="/response",
                message=f"The response failed protocol validation: {protocol_error}.",
            )
        )
    warnings = audit_quotes(payload, allowed_text) if isinstance(payload, dict) else []
    return SubmissionCheck(
        payload=payload if isinstance(payload, dict) else None,
        issues=issues,
        key=key,
        warnings=warnings,
    )


def check_roster_message(
    message: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
    *,
    protocol_error: str | None = None,
) -> SubmissionCheck:
    """Validate one assistant message submitted to submit_roster."""
    return _check_submission_message(
        message,
        allowed_text,
        allowed_images,
        tool="submit_roster",
        key="stars",
        protocol_error=protocol_error,
    )


def check_quantities_message(
    message: Any,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
    *,
    protocol_error: str | None = None,
) -> SubmissionCheck:
    """Validate one assistant message submitted to submit_quantities."""
    return _check_submission_message(
        message,
        allowed_text,
        allowed_images,
        tool="submit_quantities",
        key="quantities",
        protocol_error=protocol_error,
    )


def _schema_feedback(payload: Any, schema: dict[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    objects: dict[str, dict[str, Any]] = {}
    for error in Draft202012Validator(schema).iter_errors(payload):
        path = json_pointer(error.absolute_path) if error.absolute_path else ""
        if error.validator in {"required", "additionalProperties"}:
            item = objects.setdefault(path, {"kind": "schema", "path": path})
            if error.validator == "required":
                item["missing"] = [
                    key for key in error.validator_value if key not in error.instance
                ]
            else:
                item["unexpected"] = sorted(
                    set(error.instance) - set(error.schema.get("properties", {}))
                )
        else:
            errors.append(
                {
                    "kind": "schema",
                    "path": path,
                    "rule": error.validator,
                    "constraint": error.validator_value,
                }
            )
    return [*objects.values(), *errors]


def submission_feedback(
    prior: Mapping[str, Any],
    issues: Sequence[ValidationIssue],
    *,
    tool: Literal["submit_roster", "submit_quantities"],
) -> dict[str, list[dict[str, Any]]]:
    """Build structured JSON error feedback for one correction round."""
    calls = prior.get("tool_calls")
    protocol_ok = (
        isinstance(calls, list)
        and len(calls) == 1
        and isinstance(calls[0], dict)
        and calls[0].get("type", "function") == "function"
        and isinstance(calls[0].get("function"), dict)
        and calls[0]["function"].get("name") == tool
    )
    if not protocol_ok:
        return {
            "errors": [
                {
                    "kind": "protocol",
                    "expected_tool": tool,
                    "expected_calls": 1,
                    "received_calls": len(calls) if isinstance(calls, list) else 0,
                    "message": "The response does not contain exactly one call to the required tool.",
                }
            ]
        }
    try:
        arguments = calls[0]["function"]["arguments"]
        if not isinstance(arguments, str):
            raise TypeError("The submitted JSON source must be a string.")
        payload = strict_json(arguments)
    except json.JSONDecodeError as exc:
        return {
            "errors": [
                {
                    "kind": "json_syntax",
                    "message": exc.msg,
                    "line": exc.lineno,
                    "column": exc.colno,
                    "excerpt": arguments[max(0, exc.pos - 60) : exc.pos + 60],
                }
            ]
        }
    except (ValueError, TypeError, KeyError) as exc:
        return {"errors": [{"kind": "json_syntax", "message": str(exc)}]}

    schema = (
        quantities_tool_schema()
        if tool == "submit_quantities"
        else roster_tool_schema()
    )
    errors = _schema_feedback(payload, schema)
    schema_keys = {(e.path, e.message) for e in schema_issues(payload, schema)}
    for issue in issues:
        if (issue.path, issue.message) in schema_keys:
            continue
        if issue.path.startswith(("/tool_calls", "/content", "/response")):
            errors.append({"kind": "protocol", "message": issue.message})
        else:
            errors.append({"kind": "validation", **issue.to_dict()})
    unique: list[dict[str, Any]] = []
    for error in errors:
        if error not in unique:
            unique.append(error)
    return {"errors": unique}


def correction_instruction(
    tool: Literal["submit_roster", "submit_quantities"],
) -> str:
    """Return the fixed English correction prompt for the given tool."""
    schema = (
        quantities_tool_schema()
        if tool == "submit_quantities"
        else roster_tool_schema()
    )
    fields = " and ".join(schema["properties"])
    return (
        "Correct the validation errors in the latest feedback.\n"
        f"Call {tool} once with the complete result.\n"
        f"Use {fields} as the only root fields.\n"
        "Follow the supplied schema.\n"
        "Preserve content unrelated to these errors."
    )


def build_correction_messages(
    prior: Mapping[str, Any],
    issues: Sequence[ValidationIssue],
    *,
    tool: Literal["submit_roster", "submit_quantities"],
    effective_prior: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build assistant/tool/user correction turns without fabricating tool_call IDs."""
    raw_calls = prior.get("tool_calls")
    calls = raw_calls if isinstance(raw_calls, list) else []
    ids = [c.get("id") for c in calls if isinstance(c, dict)]
    parsed_calls: list[dict[str, Any]] = []
    invalid = not calls
    for call in calls:
        try:
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("id"), str)
                or not call["id"]
                or ids.count(call["id"]) != 1
                or call.get("type", "function") != "function"
                or not isinstance(call.get("function"), dict)
                or not isinstance(call["function"].get("name"), str)
                or not isinstance(call["function"].get("arguments"), str)
            ):
                raise ValueError("Invalid tool call envelope")
            parsed_calls.append(
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                    },
                }
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            invalid = True

    feedback = canonical_json(
        submission_feedback(
            effective_prior if effective_prior is not None else prior,
            issues,
            tool=tool,
        )
    )
    reasoning = prior.get("reasoning_content")
    reasoning_str = reasoning if isinstance(reasoning, str) else None
    content = prior.get("content")
    if invalid or not (content is None or isinstance(content, str)):
        content = canonical_json(
            {k: v for k, v in prior.items() if k != "reasoning_content"}
        )
        parsed_calls = []

    assistant_msg: dict[str, Any] = {"role": "assistant"}
    if content is not None:
        assistant_msg["content"] = content
    if reasoning_str is not None:
        assistant_msg["reasoning_content"] = reasoning_str
    if parsed_calls:
        assistant_msg["tool_calls"] = parsed_calls

    messages: list[dict[str, Any]] = [assistant_msg]
    for call in parsed_calls:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": feedback,
            }
        )
    instruction = correction_instruction(tool)
    if not parsed_calls:
        instruction = feedback + "\n" + instruction
    messages.append({"role": "user", "content": instruction})
    return messages


def select_roster_partial(
    check: SubmissionCheck,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
) -> tuple[list[RosterStar], list[int], dict[str, list[ValidationIssue]], str | None]:
    """Keep whole valid stars from one readable roster submission, in original order."""
    assert check.payload is not None
    stars: list[RosterStar] = []
    indices: list[int] = []
    rejected: dict[str, list[ValidationIssue]] = {}
    all_issues = roster_payload_issues(check.payload, allowed_text, allowed_images)
    for i, star in enumerate(check.payload["stars"]):
        entry_issues = [
            e
            for e in all_issues
            if e.path == f"/stars/{i}" or e.path.startswith(f"/stars/{i}/")
        ]
        isolated = roster_payload_issues(
            {"stars": [star], "notes": ""}, allowed_text, allowed_images
        )
        for issue in isolated:
            mapped = ValidationIssue(
                path=issue.path.replace("/stars/0", f"/stars/{i}", 1),
                message=issue.message,
            )
            if mapped not in entry_issues:
                entry_issues.append(mapped)
        if entry_issues:
            rejected[str(i)] = entry_issues
        else:
            stars.append(RosterStar.model_validate(star))
            indices.append(i)
    notes = check.payload.get("notes")
    return stars, indices, rejected, notes if isinstance(notes, str) else None


def select_quantities_partial(
    check: SubmissionCheck,
    allowed_text: Mapping[str, str],
    allowed_images: frozenset[str],
) -> tuple[
    list[LiteratureQuantity], list[str], dict[str, list[ValidationIssue]], str | None
]:
    """Keep whole valid quantity groups and values from one readable submission."""
    assert check.payload is not None
    quantities: list[LiteratureQuantity] = []
    paths: list[str] = []
    rejected: dict[str, list[ValidationIssue]] = {}
    all_issues = quantities_payload_issues(check.payload, allowed_text, allowed_images)
    for index, group in enumerate(check.payload["quantities"]):
        path = f"/quantities/{index}"
        group_issues = [
            e
            for e in all_issues
            if (e.path == path or e.path.startswith(path + "/"))
            and not e.path.startswith(path + "/values/")
        ]
        if group_issues:
            rejected[path] = group_issues
            continue
        kept_values: list[Any] = []
        for offset, value in enumerate(group["values"]):
            value_path = f"{path}/values/{offset}"
            errors = [
                e
                for e in all_issues
                if e.path == value_path or e.path.startswith(value_path + "/")
            ]
            if errors:
                rejected[value_path] = errors
            else:
                kept_values.append(value)
                paths.append(value_path)
        if kept_values:
            quantities.append(
                LiteratureQuantity.model_validate(
                    {"quantity": group["quantity"], "values": kept_values}
                )
            )
    notes = check.payload.get("notes")
    return quantities, paths, rejected, notes if isinstance(notes, str) else None


def assemble_contribution(
    metadata: LiteratureMetadata,
    *,
    roster_stars: Sequence[RosterStar],
    roster_indices: Sequence[int],
    roster_notes: str | None,
    quantities_by_index: Mapping[int, tuple[Sequence[LiteratureQuantity], str | None]],
) -> LiteratureContribution:
    """Assemble a validated LiteratureContribution with canonical notes ordering."""
    notes: list[str] = []
    if roster_notes:
        notes.append(roster_notes)
    stars: list[LiteratureStar] = []
    for roster_index, star in zip(roster_indices, roster_stars, strict=True):
        q_list, q_notes = quantities_by_index.get(roster_index, ([], None))
        stars.append(
            LiteratureStar(
                identifiers=list(star.identifiers),
                contribution_type=star.contribution_type,
                quantities=list(q_list),
            )
        )
        if q_notes:
            notes.append(f"{star.identifiers[0].value}: {q_notes}")
    return LiteratureContribution(metadata=metadata, stars=stars, notes=notes)
