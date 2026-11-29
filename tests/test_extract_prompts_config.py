"""Black-box behavioral tests for extract config, models registry, prompts, and tool schemas."""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path

import pytest

from hvs_catalog.extract import (
    ExtractionConfig,
    ExtractionConfigError,
    PromptError,
    StageModelConfig,
    assemble_system_prompt,
    check_extraction_config,
    list_models,
    load_extraction_config,
    preview_prompt,
    quantities_tool_schema,
    resolve_credential,
    roster_tool_schema,
)
from hvs_catalog.storage import (
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    write_prepared_paper,
)


def _png_bytes(width: int = 1, height: int = 1, seed: int = 0) -> bytes:
    """Create a valid minimal PNG image with distinct bytes per seed."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + bytes([(seed * 37) % 256, (seed * 73) % 256, (seed * 19) % 256])
    idat = zlib.compress(raw)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _make_prepared(
    tmp_path: Path,
    *,
    arxiv_id: str = "2401.01234",
    blocks: list[PreparedBlock] | None = None,
    images: dict[str, bytes] | None = None,
):
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    if blocks is None:
        img_bytes = _png_bytes(seed=1)
        img_sha = hashlib.sha256(img_bytes).hexdigest()
        images = {"images/p1_table.png": img_bytes}
        blocks = [
            PreparedBlock(
                page=1,
                block_id="p1-b0",
                block_type="title",
                text="Discovery of HVS1",
            ),
            PreparedBlock(
                page=1,
                block_id="p1-b1",
                block_type="table",
                text="<table><tr><td>HVS1</td><td>853 km/s</td></tr></table>",
                images=[
                    PreparedImage(
                        path="images/p1_table.png",
                        sha256=img_sha,
                        media_type="image/png",
                    )
                ],
            ),
        ]
    metadata = PreparedMetadata(
        arxiv_id=arxiv_id,
        arxiv_version="v1",
        title="Discovery of HVS1",
        authors=["A. Astronomer"],
        pdf_sha256=pdf_sha,
        origin={"source": "test"},
    )
    document = PreparedDocument(
        arxiv_id=arxiv_id,
        arxiv_version="v1",
        pdf_sha256=pdf_sha,
        blocks=blocks,
    )
    return write_prepared_paper(
        tmp_path / arxiv_id.replace("/", "_"),
        pdf_bytes=pdf_bytes,
        metadata=metadata,
        document=document,
        images=images or {},
    )


def test_default_config_targets_deepseek_official_flash_max_and_low() -> None:
    cfg = ExtractionConfig()
    assert cfg.max_format_corrections == 2
    assert cfg.roster.channel == "deepseek"
    assert cfg.roster.model == "deepseek-flash"
    assert cfg.roster.input_mode == "text_and_images"
    assert cfg.roster.parameters == {
        "max_tokens": 393216,
        "thinking_type": "enabled",
        "reasoning_effort": "max",
    }
    assert cfg.quantities.channel == "deepseek"
    assert cfg.quantities.model == "deepseek-flash"
    assert cfg.quantities.parameters["reasoning_effort"] == "low"
    assert cfg.effective_concurrency("deepseek") == 200
    assert cfg.effective_rpm("deepseek") is None

    checked = check_extraction_config(cfg)
    assert len(checked["steps"]) == 2
    assert checked["steps"][0]["step"] == "roster"
    assert checked["steps"][0]["channel"] == "deepseek"
    assert checked["steps"][0]["base_url"] == "https://api.deepseek.com"
    assert "temperature" in checked["steps"][0]["parameters"]["omitted"]
    assert (
        checked["steps"][0]["parameters"]["unreported_server_effective_values"]
        == "unknown"
    )


def test_models_registry_covers_deepseek_official_and_all_tokendance_routes() -> None:
    models = list_models()
    keys = {(m["channel"], m["model"]) for m in models}
    assert ("deepseek", "deepseek-flash") in keys
    assert ("deepseek", "deepseek-v4-pro") in keys
    assert ("tokendance", "deepseek-v4.1-flash") in keys
    assert ("tokendance", "deepseek-v4.1-flash-1017") in keys
    assert ("tokendance", "glm-5.3-flash") in keys
    assert ("tokendance", "mimo-v2.6-flash") in keys
    assert ("tokendance", "qwen3.8-flash") in keys
    assert ("tokendance", "deepseek-v4-flash-0731") in keys
    assert ("tokendance", "deepseek-v4-flash") in keys

    flash = next(
        m
        for m in models
        if (m["channel"], m["model"]) == ("deepseek", "deepseek-flash")
    )
    assert flash["account_concurrency"] == 2500
    assert flash["maximum_images"] == 600
    assert flash["routing_style"] == "direct"

    pro = next(
        m
        for m in models
        if (m["channel"], m["model"]) == ("deepseek", "deepseek-v4-pro")
    )
    assert pro["account_concurrency"] == 500
    assert pro["maximum_images"] == 0


def test_config_rejects_text_and_images_on_text_only_model_and_conflicting_params() -> (
    None
):
    with pytest.raises(ValueError, match="text_only"):
        StageModelConfig(
            channel="deepseek",
            model="deepseek-v4-pro",
            input_mode="text_and_images",
        )
    # Default input_mode for text-only model resolves to text_only automatically.
    pro_cfg = StageModelConfig(channel="deepseek", model="deepseek-v4-pro")
    assert pro_cfg.input_mode == "text_only"

    with pytest.raises(ValueError, match="conflicts with enabled thinking"):
        StageModelConfig(
            channel="deepseek",
            model="deepseek-flash",
            parameters={"thinking_type": "enabled", "reasoning_effort": "none"},
        )

    with pytest.raises(ValueError, match="mutually exclusive"):
        StageModelConfig(
            channel="tokendance",
            model="qwen3.8-flash",
            parameters={"thinking_budget": 1000, "reasoning_effort": "high"},
        )

    with pytest.raises(ValueError, match="unsupported parameter"):
        StageModelConfig(
            channel="deepseek",
            model="deepseek-flash",
            parameters={"unknown_param": 1},
        )

    with pytest.raises(ValueError, match="expects int"):
        StageModelConfig(
            channel="deepseek",
            model="deepseek-flash",
            parameters={"max_tokens": True},
        )

    # Explicit empty dict deliberately omits all optional parameters.
    bare = StageModelConfig(channel="deepseek", model="deepseek-flash", parameters={})
    assert bare.parameters == {}


def test_config_supports_cross_channel_mixing_and_per_channel_concurrency(
    tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "extraction.json"
    cfg_file.write_text(
        """{
  "max_format_corrections": 1,
  "roster": {
    "channel": "deepseek",
    "model": "deepseek-flash",
    "parameters": {"max_tokens": 393216, "thinking_type": "enabled", "reasoning_effort": "max"}
  },
  "quantities": {
    "channel": "tokendance",
    "model": "glm-5.3-flash"
  },
  "runtime": {
    "channels": {
      "deepseek": {"concurrency": 400},
      "tokendance": {"concurrency": 80, "rpm": 1000}
    }
  }
}
""",
        encoding="utf-8",
    )
    cfg = load_extraction_config(cfg_file)
    assert cfg.effective_concurrency("deepseek") == 400
    assert cfg.effective_rpm("deepseek") is None
    assert cfg.effective_concurrency("tokendance") == 80
    assert cfg.effective_rpm("tokendance") == 1000


def test_resolve_credential_precedence_and_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        'export DEEPSEEK_API_KEY="from-file-secret"\nTOKENDANCE_API_KEY=td-secret\n',
        encoding="utf-8",
    )
    assert (
        resolve_credential(
            "DEEPSEEK_API_KEY", explicit="explicit-key", env_file=env_file, environ={}
        )
        == "explicit-key"
    )
    assert (
        resolve_credential(
            "DEEPSEEK_API_KEY",
            env_file=env_file,
            environ={"DEEPSEEK_API_KEY": "from-env"},
        )
        == "from-env"
    )
    assert (
        resolve_credential("DEEPSEEK_API_KEY", env_file=env_file, environ={})
        == "from-file-secret"
    )
    with pytest.raises(ExtractionConfigError):
        resolve_credential("MISSING_KEY", env_file=env_file, environ={})


def test_tool_schemas_have_expected_root_fields_and_defs() -> None:
    r_schema = roster_tool_schema()
    assert set(r_schema["properties"]) == {"stars", "notes"}
    assert "EvidenceList" in r_schema["$defs"]
    assert "Star" in r_schema["$defs"]
    assert "title" not in r_schema

    q_schema = quantities_tool_schema()
    assert set(q_schema["properties"]) == {"quantities", "notes"}
    assert "Quantity" in q_schema["$defs"]
    assert "Value" in q_schema["$defs"]
    assert "oneOf" in q_schema["$defs"]["Value"]


def test_preview_prompt_selects_tables_first_and_sorts_back_to_paper_order(
    tmp_path: Path,
) -> None:
    # Build a paper with 55 images: indices 0..49 are figure images, indices 50..54 are table images.
    # On glm-5.3-flash (limit 50), all 5 tables (indices 50..54) + first 45 figures (0..44) must be selected,
    # and sent in ORIGINAL paper order: 0..44 followed by 50..54 (omitting 45..49).
    blocks: list[PreparedBlock] = []
    images: dict[str, bytes] = {}
    for i in range(55):
        img_bytes = _png_bytes(seed=i + 1)
        path = f"images/img_{i:02d}.png"
        images[path] = img_bytes
        is_table = i >= 50
        blocks.append(
            PreparedBlock(
                page=i + 1,
                block_id=f"p{i + 1}-b0",
                block_type="table" if is_table else "image",
                text=f"Caption {i}" if i == 0 else "",
                images=[
                    PreparedImage(
                        path=path,
                        sha256=hashlib.sha256(img_bytes).hexdigest(),
                        media_type="image/png",
                    )
                ],
            )
        )
    paper = _make_prepared(tmp_path, blocks=blocks, images=images)
    cfg = ExtractionConfig(
        roster=StageModelConfig(channel="tokendance", model="glm-5.3-flash"),
        quantities=StageModelConfig(channel="tokendance", model="glm-5.3-flash"),
    )
    preview = preview_prompt(paper, cfg, step="roster")
    assert preview["images"]["available"] == 55
    assert preview["images"]["sent"] == 50
    assert preview["images"]["omission_reason"] == "model_limit"
    expected_selected = [
        f"LOCATION I:p{i + 1}-b0" for i in (*range(45), *range(50, 55))
    ]
    expected_omitted = [f"LOCATION I:p{i + 1}-b0" for i in range(45, 50)]
    assert preview["images"]["selected"] == expected_selected
    assert preview["images"]["omitted"] == expected_omitted
    # Omitted image locations must NOT appear in allowed_locations.
    assert "I:p46-b0" not in preview["allowed_locations"]
    assert "I:p51-b0" in preview["allowed_locations"]
    assert "T:p1-b0" in preview["allowed_locations"]
    # Wire payload for tokendance includes provider.only; direct deepseek omits it.
    assert preview["wire_payload"]["provider"] == {
        "only": ["bigmodel"],
        "allow_fallbacks": False,
    }


def test_preview_prompt_direct_deepseek_omits_provider_and_text_only_omits_images(
    tmp_path: Path,
) -> None:
    paper = _make_prepared(tmp_path)
    cfg = ExtractionConfig(
        roster=StageModelConfig(channel="deepseek", model="deepseek-flash"),
        quantities=StageModelConfig(
            channel="deepseek",
            model="deepseek-flash",
            input_mode="text_only",
            parameters={
                "max_tokens": 393216,
                "thinking_type": "enabled",
                "reasoning_effort": "low",
            },
        ),
    )
    r_prev = preview_prompt(paper, cfg, step="roster")
    assert "provider" not in r_prev["wire_payload"]
    assert r_prev["wire_payload"]["thinking"] == {"type": "enabled"}
    assert r_prev["wire_payload"]["reasoning_effort"] == "max"
    assert r_prev["images"]["sent"] == 1

    q_prev = preview_prompt(paper, cfg, step="quantities", identifiers=["HVS1"])
    assert q_prev["images"]["sent"] == 0
    assert q_prev["images"]["omission_reason"] == "text_only"
    assert "I:p1-b1" not in q_prev["allowed_locations"]
    assert q_prev["wire_payload"]["messages"][2] == {
        "role": "user",
        "content": '{"identifiers": ["HVS1"]}',
    }

    # Text-only on a paper with zero text blocks must fail fast.
    img_bytes = _png_bytes(seed=9)
    image_only = _make_prepared(
        tmp_path / "imgonly",
        arxiv_id="2402.00001",
        blocks=[
            PreparedBlock(
                page=1,
                block_id="p1-b0",
                block_type="image",
                text="",
                images=[
                    PreparedImage(
                        path="images/only.png",
                        sha256=hashlib.sha256(img_bytes).hexdigest(),
                        media_type="image/png",
                    )
                ],
            )
        ],
        images={"images/only.png": img_bytes},
    )
    with pytest.raises(PromptError):
        preview_prompt(image_only, cfg, step="quantities", identifiers=["HVS1"])


def test_system_prompts_assemble_all_four_combinations() -> None:
    for step in ("roster", "quantities"):
        for mode in ("text_and_images", "text_only"):
            text = assemble_system_prompt(step, mode)
            assert "# Task" in text
            assert "# Scientific rules" in text
            assert "# Materials" in text
            assert "# Submission" in text
            if mode == "text_only":
                assert "LOCATION I:" not in text
            else:
                assert "LOCATION I:" in text
