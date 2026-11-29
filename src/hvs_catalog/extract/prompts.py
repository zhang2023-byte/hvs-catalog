"""Prompt assembly, PreparedPaper material formatting, image selection, and offline preview."""

from __future__ import annotations

import base64
import json
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any, Literal

from ..science import load_rules
from ..storage import LoadedPreparedPaper
from ._io import detect_image_media_type, sha256_bytes, sha256_text
from .config import ExtractionConfig, InputMode, StageModelConfig, StepName
from .schemas import quantities_tool_schema, roster_tool_schema

MAX_SINGLE_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_DATA_URL_BYTES = 45 * 1024 * 1024
MAX_MULTIMODAL_REQUEST_BYTES = 48 * 1024 * 1024


class PromptError(ValueError):
    """Raised when paper materials or prompt inputs violate extraction limits."""


@dataclass(frozen=True)
class SelectedImage:
    """One prepared image eligible for multimodal prompt inclusion."""

    location: str
    path: str
    sha256: str
    media_type: str
    kind: Literal["image", "table"]
    data_url: str

    @property
    def label(self) -> str:
        return f"LOCATION {self.location}"

    def manifest(self) -> dict[str, str]:
        return {
            "location": self.location,
            "path": self.path,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class PaperMaterial:
    """Verified manuscript text, text-block map, and inlineable images from one PreparedPaper."""

    manuscript: str
    manuscript_sha256: str
    text_blocks: dict[str, str]
    images: tuple[SelectedImage, ...]

    def select_images(self, stage: StageModelConfig) -> tuple[list[int], str]:
        """Select tables first on overflow, then sort selected indices into original paper order."""
        if stage.input_mode == "text_only":
            return [], "text_only"
        limit = stage.profile().maximum_images
        total = len(self.images)
        if total <= limit:
            return list(range(total)), "model_limit"
        prioritized = sorted(
            range(total), key=lambda idx: self.images[idx].kind != "table"
        )[:limit]
        # Preserve original paper order among selected images.
        prioritized.sort()
        return prioritized, "model_limit"


@lru_cache(maxsize=1)
def _load_prompts_toml() -> dict[str, Any]:
    text = (resources.files("hvs_catalog.extract") / "prompts.toml").read_text(
        encoding="utf-8"
    )
    return tomllib.loads(text)


@lru_cache(maxsize=1)
def prompts_sha256() -> str:
    """Return SHA-256 digest of the bundled prompts.toml file."""
    raw = (resources.files("hvs_catalog.extract") / "prompts.toml").read_bytes()
    return sha256_bytes(raw)


def tool_description(step: StepName) -> str:
    """Return the tool description string for roster or quantities."""
    return str(_load_prompts_toml()["steps"][step]["tool_description"])


def assemble_system_prompt(
    step: StepName, input_mode: InputMode = "text_and_images"
) -> str:
    """Assemble one of the 4 canonical English System Prompts from prompts.toml and rules.toml."""
    if step not in ("roster", "quantities"):
        raise PromptError(f"Unknown extraction step: {step!r}.")
    if input_mode not in ("text_and_images", "text_only"):
        raise PromptError(f"Unknown input mode: {input_mode!r}.")

    prompts = _load_prompts_toml()
    step_cfg = prompts["steps"][step]
    shared_materials = prompts["materials"][input_mode]
    intro_key = (
        "intro_text_only" if input_mode == "text_only" else "intro_text_and_images"
    )
    materials = f"{step_cfg[intro_key]}{step_cfg['intro_separator']}{shared_materials}"

    rules = load_rules()
    quantity_table = rules.render_quantity_table()
    science = "\n\n".join(
        f"## {rules.rule(rid).title}\n\n"
        + rules.rule(rid).text.replace("{{quantity_table}}", quantity_table)
        for rid in step_cfg["rules"]
    )
    return "\n\n".join(
        [
            "# Task\n\n" + step_cfg["task"],
            "# Scientific rules\n\n" + science,
            "# Materials\n\n" + materials,
            "# Submission\n\n" + step_cfg["submission"],
        ]
    )


def build_paper_material(paper: LoadedPreparedPaper) -> PaperMaterial:
    """Build deterministic prompt manuscript and validated inline images from a PreparedPaper."""
    blocks_out: list[str] = []
    text_blocks: dict[str, str] = {}
    images_out: list[SelectedImage] = []

    for block in paper.document.blocks:
        t_loc = f"T:{block.block_id}"
        if block.text:
            text_blocks[t_loc] = block.text
            blocks_out.append(
                f"LOCATION {t_loc} ({block.block_type})\n"
                f"{block.text}\n"
                f"END LOCATION {t_loc}"
            )
        i_loc = f"I:{block.block_id}"
        kind: Literal["image", "table"] = (
            "table" if block.block_type == "table" else "image"
        )
        for img in block.images:
            raw = paper.read_image(img)
            if len(raw) > MAX_SINGLE_IMAGE_BYTES:
                raise PromptError(
                    f"Image {img.path} exceeds the {MAX_SINGLE_IMAGE_BYTES}-byte limit."
                )
            detected = detect_image_media_type(raw)
            if detected is None or detected != img.media_type:
                raise PromptError(
                    f"Image {img.path} media_type {img.media_type!r} does not match file signature {detected!r}."
                )
            encoded = base64.b64encode(raw).decode("ascii")
            data_url = f"data:{img.media_type};base64,{encoded}"
            if len(data_url) > MAX_IMAGE_DATA_URL_BYTES:
                raise PromptError(
                    f"Inline data URL for {img.path} exceeds the {MAX_IMAGE_DATA_URL_BYTES}-byte limit."
                )
            images_out.append(
                SelectedImage(
                    location=i_loc,
                    path=img.path,
                    sha256=img.sha256,
                    media_type=img.media_type,
                    kind=kind,
                    data_url=data_url,
                )
            )

    if not blocks_out and not images_out:
        raise PromptError("PreparedPaper has no readable text or images.")

    manuscript = "\n\n".join(blocks_out)
    return PaperMaterial(
        manuscript=manuscript,
        manuscript_sha256=sha256_text(manuscript),
        text_blocks=text_blocks,
        images=tuple(images_out),
    )


@dataclass(frozen=True)
class PreparedStageRequest:
    """Exact wire payload and auditable metadata for one logical LLM call."""

    step: StepName
    stage_model: StageModelConfig
    system_prompt: str
    system_prompt_sha256: str
    manuscript_sha256: str
    selected_images: tuple[SelectedImage, ...]
    omitted_images: tuple[SelectedImage, ...]
    omission_reason: str
    allowed_text_locations: dict[str, str]
    allowed_image_locations: frozenset[str]
    wire_payload: dict[str, Any]
    wire_bytes: bytes
    wire_sha256: str
    response_policy: str | None


def build_stage_request(
    material: PaperMaterial,
    stage: StageModelConfig,
    *,
    step: StepName,
    identifiers: list[str] | None = None,
    correction_messages: list[dict[str, Any]] | None = None,
) -> PreparedStageRequest:
    """Assemble the exact OpenAI-compatible wire payload and allowed citation locations."""
    if step == "quantities" and not identifiers:
        raise PromptError("Quantities stage requires target star identifiers.")
    assert stage.input_mode is not None
    if stage.input_mode == "text_only" and not material.manuscript.strip():
        raise PromptError("Text-only input requires readable text blocks.")

    selected_indices, omission_reason = material.select_images(stage)
    selected_set = set(selected_indices)
    selected = tuple(material.images[i] for i in selected_indices)
    omitted = tuple(
        img for i, img in enumerate(material.images) if i not in selected_set
    )

    system_prompt = assemble_system_prompt(step, stage.input_mode)
    if selected:
        user_content: str | list[dict[str, Any]] = []
        if material.manuscript:
            user_content.append({"type": "text", "text": material.manuscript})
        for img in selected:
            user_content.append({"type": "text", "text": img.label})
            user_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": img.data_url, "detail": "high"},
                }
            )
    else:
        user_content = material.manuscript

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    if step == "quantities":
        messages.append(
            {
                "role": "user",
                "content": json.dumps(
                    {"identifiers": list(identifiers or [])}, ensure_ascii=False
                ),
            }
        )
    if correction_messages:
        messages.extend(correction_messages)

    profile = stage.profile()
    channel = stage.channel_profile()
    payload: dict[str, Any] = {
        "model": stage.model,
        "messages": messages,
        "stream": stage.stream,
    }
    if channel.routing_style == "tokendance":
        payload["provider"] = {
            "only": [profile.provider],
            "allow_fallbacks": False,
        }

    params = dict(stage.parameters or {})
    thinking: dict[str, Any] = {}
    if "thinking_type" in params:
        thinking["type"] = params.pop("thinking_type")
    if "clear_thinking" in params:
        thinking["clear_thinking"] = params.pop("clear_thinking")
    if thinking:
        payload["thinking"] = thinking
    payload.update(params)

    if stage.stream:
        payload["stream_options"] = {"include_usage": True}

    tool_schema = roster_tool_schema() if step == "roster" else quantities_tool_schema()
    payload["tools"] = [
        {
            "type": "function",
            "function": {
                "name": f"submit_{step}",
                "description": tool_description(step),
                "parameters": tool_schema,
            },
        }
    ]
    payload["tool_choice"] = "auto"

    wire_bytes = json.dumps(payload, allow_nan=False).encode("utf-8")
    if selected and len(wire_bytes) > MAX_MULTIMODAL_REQUEST_BYTES:
        raise PromptError(
            f"Multimodal request ({len(wire_bytes)} bytes) exceeds {MAX_MULTIMODAL_REQUEST_BYTES}-byte limit."
        )

    return PreparedStageRequest(
        step=step,
        stage_model=stage,
        system_prompt=system_prompt,
        system_prompt_sha256=sha256_text(system_prompt),
        manuscript_sha256=material.manuscript_sha256,
        selected_images=selected,
        omitted_images=omitted,
        omission_reason=omission_reason,
        allowed_text_locations=dict(material.text_blocks),
        allowed_image_locations=frozenset(img.location for img in selected),
        wire_payload=payload,
        wire_bytes=wire_bytes,
        wire_sha256=sha256_bytes(wire_bytes),
        response_policy=profile.response_policy,
    )


def preview_prompt(
    paper: LoadedPreparedPaper,
    config: ExtractionConfig,
    *,
    step: StepName,
    identifiers: list[str] | None = None,
) -> dict[str, Any]:
    """Offline preview of the assembled System Prompt, image selection, locations, and wire payload."""
    material = build_paper_material(paper)
    stage = config.stage_model(step)
    req = build_stage_request(material, stage, step=step, identifiers=identifiers)
    allowed_locations = sorted(
        [*req.allowed_text_locations.keys(), *req.allowed_image_locations]
    )
    return {
        "step": step,
        "channel": stage.channel,
        "model": stage.model,
        "input_mode": stage.input_mode,
        "system_prompt": req.system_prompt,
        "system_prompt_sha256": req.system_prompt_sha256,
        "manuscript_sha256": req.manuscript_sha256,
        "allowed_locations": allowed_locations,
        "images": {
            "available": len(material.images),
            "sent": len(req.selected_images),
            "omission_reason": req.omission_reason if req.omitted_images else None,
            "selected": [img.label for img in req.selected_images],
            "omitted": [img.label for img in req.omitted_images],
        },
        "estimated_request_bytes": len(req.wire_bytes),
        "wire_sha256": req.wire_sha256,
        "wire_payload": req.wire_payload,
    }
