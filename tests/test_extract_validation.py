"""Black-box behavioral tests for strict JSON, DeepSeek normalization, validation, correction, and assembly."""

from __future__ import annotations

import json

import pytest

from hvs_catalog.extract import (
    SINGLE_TRAILING_BRACE,
    assemble_contribution,
    build_correction_messages,
    check_quantities_message,
    check_roster_message,
    normalize_tool_arguments,
    select_quantities_partial,
    select_roster_partial,
    strict_json,
)
from hvs_catalog.science import LiteratureMetadata


def _tool_msg(
    tool: str,
    arguments: str,
    *,
    call_id: str = "call_1",
    content: str | None = "",
    reasoning: str | None = None,
) -> dict:
    msg: dict = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": tool, "arguments": arguments},
            }
        ],
    }
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    return msg


def test_strict_json_rejects_duplicate_keys_and_non_finite_numbers() -> None:
    assert strict_json('{"a": 1, "b": "ok"}') == {"a": 1, "b": "ok"}
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        strict_json('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="Non-finite"):
        strict_json('{"a": NaN}')
    with pytest.raises(ValueError, match="Non-finite"):
        strict_json('{"a": Infinity}')


def test_deepseek_single_trailing_brace_normalization_and_audit_boundaries() -> None:
    raw_args = '{"stars": [], "notes": ""}}'
    msg = _tool_msg("submit_roster", raw_args)
    eff, audit = normalize_tool_arguments(
        msg,
        finish_reason="tool_calls",
        expected_tool="submit_roster",
        response_policy=SINGLE_TRAILING_BRACE,
    )
    assert audit is not None
    assert audit["policy"] == SINGLE_TRAILING_BRACE
    assert audit["removed_character"] == "}"
    assert audit["effective_arguments"] == '{"stars": [], "notes": ""}'
    assert eff["tool_calls"][0]["function"]["arguments"] == '{"stars": [], "notes": ""}'
    # Original message is not mutated.
    assert msg["tool_calls"][0]["function"]["arguments"] == raw_args

    # Two trailing braces must NOT be normalized.
    msg2 = _tool_msg("submit_roster", '{"stars": [], "notes": ""}}}')
    eff2, audit2 = normalize_tool_arguments(
        msg2,
        finish_reason="tool_calls",
        expected_tool="submit_roster",
        response_policy=SINGLE_TRAILING_BRACE,
    )
    assert audit2 is None
    assert eff2 is msg2

    # Unapproved policy or truncated stream must NOT normalize.
    _, audit_none = normalize_tool_arguments(
        msg,
        finish_reason="tool_calls",
        expected_tool="submit_roster",
        response_policy=None,
    )
    assert audit_none is None
    _, audit_incomplete = normalize_tool_arguments(
        msg,
        finish_reason="tool_calls",
        expected_tool="submit_roster",
        response_policy=SINGLE_TRAILING_BRACE,
        sse_done=False,
    )
    assert audit_incomplete is None


def test_roster_validation_non_blocking_quote_audit_and_drop_invalid() -> None:
    allowed_text = {"T:p1-b0": "We discover HVS1 and HVS2 in Table 1."}
    allowed_images = frozenset({"I:p2-b0"})
    payload = {
        "stars": [
            {
                "identifiers": [
                    {
                        "value": "HVS1",
                        "evidence": [
                            {"location": "T:p1-b0", "quote": "We  discover  HVS1"}
                        ],
                    }
                ],
                "contribution_type": {
                    "value": "candidates_found",
                    "evidence": [{"location": "I:p2-b0"}],
                },
            },
            {
                "identifiers": [
                    {
                        "value": "HVS2",
                        "evidence": [
                            {"location": "I:p99-b0"}  # unsent image -> hard error!
                        ],
                    }
                ],
                "contribution_type": {
                    "value": "candidates_found",
                    "evidence": [{"location": "T:p1-b0", "quote": "HVS2"}],
                },
            },
        ],
        "notes": "Checked both stars.",
    }
    check = check_roster_message(
        _tool_msg("submit_roster", json.dumps(payload)),
        allowed_text,
        allowed_images,
    )
    assert check.readable is True
    assert check.passed is False
    # Whitespace quote difference is recorded as a warning, NOT a hard issue.
    assert len(check.warnings) == 1
    assert check.warnings[0].reason == "whitespace_difference"
    assert len(check.issues) == 1
    assert check.issues[0].path == "/stars/1/identifiers/0/evidence/0/location"

    kept, indices, rejected, notes = select_roster_partial(
        check, allowed_text, allowed_images
    )
    assert [s.identifiers[0].value for s in kept] == ["HVS1"]
    assert indices == [0]
    assert set(rejected) == {"1"}
    assert notes == "Checked both stars."


def test_roster_validation_rejects_duplicate_identifiers_and_extra_content() -> None:
    allowed_text = {"T:p1-b0": "HVS1"}
    star = {
        "identifiers": [
            {"value": "HVS1", "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}]}
        ],
        "contribution_type": {
            "value": "follow_up",
            "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}],
        },
    }
    check = check_roster_message(
        _tool_msg(
            "submit_roster",
            json.dumps({"stars": [star, star], "notes": ""}),
            content="Extra prose",
        ),
        allowed_text,
        frozenset(),
    )
    paths = {i.path for i in check.issues}
    assert "/content" in paths
    assert "/stars/0/identifiers" in paths
    assert "/stars/1/identifiers" in paths


def test_quantities_validation_and_partial_value_drop() -> None:
    allowed_text = {"T:p1-b0": "rv = 853 +/- 12 km/s; d > 50 kpc"}
    payload = {
        "quantities": [
            {
                "quantity": "radial_velocity",
                "values": [
                    {
                        "value": "853",
                        "error": "12",
                        "unit": "km/s",
                        "evidence": [
                            {"location": "T:p1-b0", "quote": "853 +/- 12 km/s"}
                        ],
                    },
                    {
                        # Invalid: mixes value and lower_bound
                        "value": "800",
                        "lower_bound": "700",
                        "evidence": [{"location": "T:p1-b0", "quote": "853"}],
                    },
                ],
            },
            {
                "quantity": "distance",
                "values": [
                    {
                        "lower_bound": "50",
                        "unit": "kpc",
                        "evidence": [{"location": "T:p1-b0", "quote": "d > 50 kpc"}],
                    }
                ],
            },
        ],
        "notes": "Radial velocity from Table 1.",
    }
    check = check_quantities_message(
        _tool_msg("submit_quantities", json.dumps(payload)),
        allowed_text,
        frozenset(),
    )
    assert check.readable is True
    assert check.passed is False
    kept, paths, rejected, notes = select_quantities_partial(
        check, allowed_text, frozenset()
    )
    assert [q.quantity for q in kept] == ["radial_velocity", "distance"]
    assert len(kept[0].values) == 1
    assert kept[0].values[0].value == "853"
    assert paths == ["/quantities/0/values/0", "/quantities/1/values/0"]
    assert set(rejected) == {"/quantities/0/values/1"}
    assert notes == "Radial velocity from Table 1."


def test_correction_messages_preserve_tool_call_id_and_handle_malformed_envelope() -> (
    None
):
    allowed_text = {"T:p1-b0": "HVS1"}
    prior = _tool_msg(
        "submit_roster",
        '{"stars": []}',  # missing required notes
        call_id="call_abc",
        reasoning="Thinking...",
    )
    check = check_roster_message(prior, allowed_text, frozenset())
    msgs = build_correction_messages(prior, check.issues, tool="submit_roster")
    assert [m["role"] for m in msgs] == ["assistant", "tool", "user"]
    assert msgs[0]["reasoning_content"] == "Thinking..."
    assert msgs[1]["tool_call_id"] == "call_abc"
    fb = json.loads(msgs[1]["content"])
    assert fb["errors"][0]["kind"] == "schema"
    assert fb["errors"][0]["missing"] == ["notes"]
    assert "Call submit_roster once with the complete result." in msgs[2]["content"]

    # Malformed prior with no tool calls: never invent a fake tool_call_id.
    bad_prior = {"role": "assistant", "content": "I forgot the tool"}
    bad_check = check_roster_message(bad_prior, allowed_text, frozenset())
    bad_msgs = build_correction_messages(
        bad_prior, bad_check.issues, tool="submit_roster"
    )
    assert [m["role"] for m in bad_msgs] == ["assistant", "user"]
    assert "tool_calls" not in bad_msgs[0]
    assert '"kind":"protocol"' in bad_msgs[1]["content"]


def test_assemble_contribution_orders_notes_canonically() -> None:
    allowed_text = {"T:p1-b0": "HVS1 and HVS2"}
    check = check_roster_message(
        _tool_msg(
            "submit_roster",
            json.dumps(
                {
                    "stars": [
                        {
                            "identifiers": [
                                {
                                    "value": "HVS1",
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS1"}
                                    ],
                                }
                            ],
                            "contribution_type": {
                                "value": "candidates_found",
                                "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}],
                            },
                        },
                        {
                            "identifiers": [
                                {
                                    "value": "HVS2",
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS2"}
                                    ],
                                }
                            ],
                            "contribution_type": {
                                "value": "follow_up",
                                "evidence": [{"location": "T:p1-b0", "quote": "HVS2"}],
                            },
                        },
                    ],
                    "notes": "Roster note.",
                }
            ),
        ),
        allowed_text,
        frozenset(),
    )
    stars, indices, _, r_notes = select_roster_partial(check, allowed_text, frozenset())
    meta = LiteratureMetadata(
        arxiv_id="2401.01234",
        version="v1",
        title="Test",
        authors=["A. Author"],
    )
    contrib = assemble_contribution(
        meta,
        roster_stars=stars,
        roster_indices=indices,
        roster_notes=r_notes,
        quantities_by_index={0: ([], ""), 1: ([], "Quantity note for HVS2.")},
    )
    assert contrib.notes == ["Roster note.", "HVS2: Quantity note for HVS2."]
    assert len(contrib.stars) == 2
