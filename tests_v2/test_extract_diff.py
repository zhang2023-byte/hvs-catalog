"""Differential tests (hvs_v2.extract vs legacy hvs_catalog) and AST architecture redline checks."""

from __future__ import annotations

import ast
import hashlib
import json
import struct
import zlib
from pathlib import Path

from _arch import assert_allowed_imports

from hvs_catalog.llm.config import ImageURL as LegacyImageURL
from hvs_catalog.llm.config import ModelConfig as LegacyModelConfig
from hvs_catalog.llm.prompts import (
    PromptImage as LegacyPromptImage,
)
from hvs_catalog.llm.prompts import (
    PromptInput as LegacyPromptInput,
)
from hvs_catalog.llm.prompts import (
    assemble_blueprint as legacy_assemble_blueprint,
)
from hvs_catalog.pipeline.feedback import (
    correction_instruction as legacy_correction_instruction,
)
from hvs_catalog.pipeline.feedback import (
    submission_feedback as legacy_submission_feedback,
)
from hvs_catalog.records import quantity_validation as legacy_qval
from hvs_catalog.records import roster_validation as legacy_rval
from hvs_catalog.records.quantity_input import (
    quantity_input_schema as legacy_quantity_input_schema,
)
from hvs_catalog.records.response import (
    apply_response_policy as legacy_apply_response_policy,
)
from hvs_catalog.records.roster_input import (
    roster_input_schema as legacy_roster_input_schema,
)
from hvs_v2.extract import (
    SINGLE_TRAILING_BRACE,
    ExtractionConfig,
    StageModelConfig,
    assemble_system_prompt,
    check_quantities_message,
    check_roster_message,
    correction_instruction,
    normalize_tool_arguments,
    preview_prompt,
    quantities_tool_schema,
    roster_tool_schema,
    select_quantities_partial,
    select_roster_partial,
    submission_feedback,
)
from hvs_v2.storage import (
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    write_prepared_paper,
)


def _png_bytes(seed: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + bytes([seed % 256, 33, 44]))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def test_diff_all_four_system_prompts_match_legacy_byte_for_byte() -> None:
    for step in ("roster", "quantities"):
        for mode in ("text_and_images", "text_only"):
            legacy_bp = legacy_assemble_blueprint(step, mode)
            new_system = assemble_system_prompt(step, mode)
            assert new_system == legacy_bp.system, f"Mismatch on {step}/{mode}"


def test_diff_both_tool_schemas_match_legacy_exactly() -> None:
    assert roster_tool_schema() == legacy_roster_input_schema()
    assert quantities_tool_schema() == legacy_quantity_input_schema()


def test_diff_correction_instructions_match_legacy_verbatim() -> None:
    assert correction_instruction("submit_roster") == legacy_correction_instruction(
        "submit_roster"
    )
    assert correction_instruction("submit_quantities") == legacy_correction_instruction(
        "submit_quantities"
    )


def test_diff_roster_validation_partial_and_feedback_match_legacy() -> None:
    legacy_locations = {
        "T:p1-b0": {"text": "HVS1 and HVS2 appear here."},
        "I:p2-b0": {"images": [{"path": "images/a.png", "sha256": "0" * 64}]},
    }
    allowed_text = {"T:p1-b0": "HVS1 and HVS2 appear here."}
    allowed_images = frozenset({"I:p2-b0"})

    payload = {
        "stars": [
            {
                "identifiers": [
                    {
                        "value": "HVS1",
                        "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}],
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
                        "evidence": [{"location": "I:p9-b0"}],
                    }
                ],
                "contribution_type": {
                    "value": "follow_up",
                    "evidence": [{"location": "T:p1-b0", "quote": "HVS2"}],
                },
            },
        ],
        "notes": "Two stars examined.",
    }
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_r",
                "type": "function",
                "function": {
                    "name": "submit_roster",
                    "arguments": json.dumps(payload),
                },
            }
        ],
    }
    legacy_chk = legacy_rval.check_message(msg, legacy_locations, quote_warnings=True)
    new_chk = check_roster_message(msg, allowed_text, allowed_images)

    assert new_chk.readable == legacy_chk.readable
    assert new_chk.passed == legacy_chk.passed
    assert [i.to_dict() for i in new_chk.issues] == [
        i.model_dump() for i in legacy_chk.issues
    ]

    l_stars, l_idx, l_rej, l_notes = legacy_rval.select_partial(
        legacy_chk, legacy_locations
    )
    n_stars, n_idx, n_rej, n_notes = select_roster_partial(
        new_chk, allowed_text, allowed_images
    )
    assert [s.model_dump(mode="json") for s in n_stars] == [
        s.model_dump(mode="json") for s in l_stars
    ]
    assert n_idx == l_idx
    assert {k: [i.to_dict() for i in v] for k, v in n_rej.items()} == {
        k: [i.model_dump() for i in v] for k, v in l_rej.items()
    }
    assert n_notes == l_notes

    assert submission_feedback(
        msg, new_chk.issues, tool="submit_roster"
    ) == legacy_submission_feedback(msg, legacy_chk.issues, tool="submit_roster")


def test_diff_quantities_validation_partial_and_feedback_match_legacy() -> None:
    legacy_locations = {"T:p1-b0": {"text": "rv = 853 +/- 12 km/s; d > 50 kpc"}}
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
                        "value": "900",
                        "lower_bound": "800",
                        "evidence": [{"location": "T:p1-b0", "quote": "853"}],
                    },
                ],
            }
        ],
        "notes": "Table 1.",
    }
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_q",
                "type": "function",
                "function": {
                    "name": "submit_quantities",
                    "arguments": json.dumps(payload),
                },
            }
        ],
    }
    legacy_chk = legacy_rval.check_message(
        msg,
        legacy_locations,
        tool="submit_quantities",
        key="quantities",
        validator=legacy_qval.payload_issues,
        quote_warnings=True,
    )
    new_chk = check_quantities_message(msg, allowed_text, frozenset())

    assert [i.to_dict() for i in new_chk.issues] == [
        i.model_dump() for i in legacy_chk.issues
    ]

    l_q, l_paths, l_rej, l_notes = legacy_qval.select_partial(
        legacy_chk, legacy_locations
    )
    n_q, n_paths, n_rej, n_notes = select_quantities_partial(
        new_chk, allowed_text, frozenset()
    )
    assert [q.model_dump(mode="json") for q in n_q] == [
        q.model_dump(mode="json") for q in l_q
    ]
    assert n_paths == l_paths
    assert {k: [i.to_dict() for i in v] for k, v in n_rej.items()} == {
        k: [i.model_dump() for i in v] for k, v in l_rej.items()
    }
    assert n_notes == l_notes
    assert submission_feedback(
        msg, new_chk.issues, tool="submit_quantities"
    ) == legacy_submission_feedback(msg, legacy_chk.issues, tool="submit_quantities")


def test_diff_single_trailing_brace_matches_legacy_audit_record() -> None:
    raw_args = '{"stars":[],"notes":""}}'
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "submit_roster", "arguments": raw_args},
            }
        ],
    }
    legacy_exchange = {
        "body": {
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": msg}]
        },
        "transport": {
            "response_body_complete": True,
            "sse_done": True,
            "raw_response_truncated": False,
        },
    }
    legacy_prepared = {
        "adapter": "tokendance",
        "protocol": "openai:chat-completions",
        "response_policy": SINGLE_TRAILING_BRACE,
        "payload": {
            "model": "deepseek-v4.1-flash",
            "provider": {"only": ["deepseek"], "allow_fallbacks": False},
            "stream": True,
            "tools": [{"type": "function", "function": {"name": "submit_roster"}}],
        },
    }
    legacy_apply_response_policy(legacy_exchange, legacy_prepared)
    _, new_record = normalize_tool_arguments(
        msg,
        finish_reason="tool_calls",
        expected_tool="submit_roster",
        response_policy=SINGLE_TRAILING_BRACE,
    )
    assert new_record == legacy_exchange["tool_arguments_normalization"]


def test_diff_deliberate_change_overflow_images_sent_in_original_paper_order(
    tmp_path: Path,
) -> None:
    import base64

    blocks: list[PreparedBlock] = []
    images: dict[str, bytes] = {}
    legacy_imgs: list[LegacyPromptImage] = []
    for i in range(52):
        raw = _png_bytes(seed=i + 1)
        path = f"images/img_{i:02d}.png"
        images[path] = raw
        is_table = i >= 50
        blocks.append(
            PreparedBlock(
                page=i + 1,
                block_id=f"p{i + 1}-b0",
                block_type="table" if is_table else "image",
                text="Text" if i == 0 else "",
                images=[
                    PreparedImage(
                        path=path,
                        sha256=hashlib.sha256(raw).hexdigest(),
                        media_type="image/png",
                    )
                ],
            )
        )
        legacy_imgs.append(
            LegacyPromptImage(
                label=f"LOCATION I:p{i + 1}-b0",
                kind="table" if is_table else "image",
                image_url=LegacyImageURL(
                    url="data:image/png;base64," + base64.b64encode(raw).decode("ascii")
                ),
            )
        )

    pdf = b"%PDF-1.4\n%%EOF\n"
    pdf_sha = hashlib.sha256(pdf).hexdigest()
    paper = write_prepared_paper(
        tmp_path / "2409.00001",
        pdf_bytes=pdf,
        metadata=PreparedMetadata(
            arxiv_id="2409.00001",
            arxiv_version="v1",
            title="Images",
            authors=["A. Author"],
            pdf_sha256=pdf_sha,
            origin={"source": "test"},
        ),
        document=PreparedDocument(
            arxiv_id="2409.00001",
            arxiv_version="v1",
            pdf_sha256=pdf_sha,
            blocks=blocks,
        ),
        images=images,
    )

    # Legacy puts tables first ([50, 51, 0, ..., 47]).
    legacy_indices = LegacyPromptInput(
        manuscript="Text", images=legacy_imgs
    ).image_indices(LegacyModelConfig(model="glm-5.3-flash"))
    assert legacy_indices[:2] == [50, 51]

    # Approved Change: new extract keeps the SAME set of 50 images, sorted back into original paper order!
    cfg = ExtractionConfig(
        roster=StageModelConfig(channel="tokendance", model="glm-5.3-flash"),
        quantities=StageModelConfig(channel="tokendance", model="glm-5.3-flash"),
    )
    preview = preview_prompt(paper, cfg, step="roster")
    expected_new = [f"LOCATION I:p{i + 1}-b0" for i in sorted(legacy_indices)]
    assert preview["images"]["selected"] == expected_new


def test_architecture_redline_extract_imports_only_science_and_storage_and_no_sqlite_or_langgraph() -> (
    None
):
    extract_dir = Path(__file__).resolve().parents[1] / "src" / "hvs_v2" / "extract"
    assert_allowed_imports(
        extract_dir,
        allowed_hvs_v2_modules=frozenset({"science", "storage"}),
    )
    forbidden = {"sqlite3", "langgraph"}
    for py_file in sorted(extract_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (
                        f"{py_file} imports forbidden {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, (
                    f"{py_file} imports forbidden {node.module}"
                )
