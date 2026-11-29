"""Declarative dual-channel model registry, strict parameter policy, and extraction config."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

InputMode = Literal["text_and_images", "text_only"]
StepName = Literal["roster", "quantities"]
RoutingStyle = Literal["direct", "tokendance"]
PROTOCOL = "openai:chat-completions"

_TYPE_MAP: dict[str, type] = {
    "bool": bool,
    "int": int,
    "float": float,
    "str": str,
}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ExtractionConfigError(ValueError):
    """Raised when model registry, extraction configuration, or credentials are invalid."""


@dataclass(frozen=True)
class ParameterSpec:
    """One allowlisted scalar parameter constraint declared in models.toml."""

    name: str
    types: tuple[type, ...]
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[object, ...] | None = None
    exclusive_minimum: bool = False
    exclusive_maximum: bool = False

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "name": self.name,
            "types": [t.__name__ for t in self.types],
            "minimum": self.minimum,
            "maximum": self.maximum,
        }
        if self.choices is not None:
            info["choices"] = list(self.choices)
        if self.exclusive_minimum:
            info["exclusive_minimum"] = True
        if self.exclusive_maximum:
            info["exclusive_maximum"] = True
        return info


@dataclass(frozen=True)
class ChannelProfile:
    """Declarative channel endpoint and routing conventions from models.toml."""

    name: str
    base_url: str
    credential_env: str
    routing_style: RoutingStyle
    default_concurrency: int
    default_rpm: int | None


@dataclass(frozen=True)
class ModelProfile:
    """Validated model capabilities and parameter allowlist from models.toml."""

    channel: str
    model: str
    provider: str
    output_parameter: str
    maximum_output: int
    maximum_images: int
    account_concurrency: int
    defaults: dict[str, Any]
    specs: tuple[ParameterSpec, ...]
    sources: tuple[str, ...]
    output_accounting: str
    response_policy: str | None = None
    extra_notes: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return (self.channel, self.model)

    def spec_for(self, name: str) -> ParameterSpec | None:
        return next((s for s in self.specs if s.name == name), None)

    def validate_parameters(self, parameters: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(parameters, Mapping):
            raise ExtractionConfigError(
                f"{self.channel}:{self.model}: parameters must be a mapping."
            )
        normalized: dict[str, Any] = {}
        supported = ", ".join(s.name for s in self.specs)
        for key, value in parameters.items():
            if not isinstance(key, str) or not key.strip():
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: parameter name must be a non-empty string."
                )
            spec = self.spec_for(key)
            if spec is None:
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: unsupported parameter {key!r}; supported: {supported}."
                )
            if isinstance(value, (dict, list, tuple, set, frozenset, bytes, bytearray)):
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: parameter {key!r} must be a scalar."
                )
            if type(value) not in spec.types:
                expected = "/".join(t.__name__ for t in spec.types)
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: parameter {key!r} expects {expected}, got {type(value).__name__}."
                )
            if isinstance(value, float) and not math.isfinite(value):
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: parameter {key!r} must be finite."
                )
            if spec.choices is not None and value not in spec.choices:
                raise ExtractionConfigError(
                    f"{self.channel}:{self.model}: parameter {key!r} must be one of {spec.choices}."
                )
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if spec.minimum is not None and (
                    value < spec.minimum
                    or (spec.exclusive_minimum and value == spec.minimum)
                ):
                    raise ExtractionConfigError(
                        f"{self.channel}:{self.model}: parameter {key!r} is below minimum {spec.minimum}."
                    )
                if spec.maximum is not None and (
                    value > spec.maximum
                    or (spec.exclusive_maximum and value == spec.maximum)
                ):
                    raise ExtractionConfigError(
                        f"{self.channel}:{self.model}: parameter {key!r} exceeds maximum {spec.maximum}."
                    )
            normalized[key] = value

        if "thinking_budget" in normalized and "reasoning_effort" in normalized:
            raise ExtractionConfigError(
                f"{self.channel}:{self.model}: thinking_budget and reasoning_effort are mutually exclusive."
            )
        if normalized.get("reasoning_effort") == "none" and (
            normalized.get("thinking_type") == "enabled"
            or normalized.get("enable_thinking") is True
        ):
            raise ExtractionConfigError(
                f"{self.channel}:{self.model}: reasoning_effort='none' conflicts with enabled thinking."
            )
        if normalized.get("enable_thinking") is False and (
            "thinking_budget" in normalized
            or normalized.get("reasoning_effort") not in (None, "none")
        ):
            raise ExtractionConfigError(
                f"{self.channel}:{self.model}: thinking controls conflict with enable_thinking=False."
            )
        if normalized.get("thinking_type") == "disabled" and normalized.get(
            "reasoning_effort"
        ) not in (None, "none"):
            raise ExtractionConfigError(
                f"{self.channel}:{self.model}: reasoning_effort conflicts with thinking_type='disabled'."
            )
        return normalized

    def parameter_manifest(self, specified: Mapping[str, Any]) -> dict[str, Any]:
        sent = dict(specified)
        return {
            "specified": sent,
            "omitted": [s.name for s in self.specs if s.name not in sent],
            "documented_defaults": dict(self.defaults),
            "sources": list(self.sources),
            "unreported_server_effective_values": "unknown",
            "notes": [
                "Parameters ignored or normalized by a provider are not proof of effective values.",
                self.output_accounting,
                *self.extra_notes,
            ],
        }

    def describe(self, channel: ChannelProfile) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "model": self.model,
            "provider": self.provider,
            "routing_style": channel.routing_style,
            "base_url": channel.base_url,
            "credential_env": channel.credential_env,
            "protocol": PROTOCOL,
            "default_parameters": dict(self.defaults),
            "maximum_output": self.maximum_output,
            "maximum_images": self.maximum_images,
            "account_concurrency": self.account_concurrency,
            "input_modalities": ["text", "image"] if self.maximum_images else ["text"],
            "output_accounting": self.output_accounting,
            "response_policy": self.response_policy,
            "parameters": [s.describe() for s in self.specs],
            "sources": list(self.sources),
        }


@dataclass(frozen=True)
class ModelRegistry:
    """Loaded channels and model profiles from models.toml."""

    channels: dict[str, ChannelProfile]
    models: dict[tuple[str, str], ModelProfile]

    def channel(self, name: str) -> ChannelProfile:
        try:
            return self.channels[name]
        except KeyError as exc:
            raise ExtractionConfigError(f"Unsupported LLM channel: {name!r}.") from exc

    def model(self, channel: str, model_name: str) -> ModelProfile:
        try:
            return self.models[(channel, model_name)]
        except KeyError as exc:
            raise ExtractionConfigError(
                f"Unsupported model {model_name!r} for channel {channel!r}."
            ) from exc


def validate_endpoint_url(url: str, *, allowed_base_url: str | None = None) -> str:
    """Require an official HTTPS URL or explicit loopback HTTP URL with no secrets."""
    parsed = urlsplit(url)
    is_loopback = parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS
    if (
        not ((parsed.scheme == "https" and bool(parsed.hostname)) or is_loopback)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ExtractionConfigError(
            "Model endpoint URL requires HTTPS or loopback HTTP without credentials, query, or fragment."
        )
    normalized = url.rstrip("/")
    if (
        allowed_base_url is not None
        and not is_loopback
        and normalized != allowed_base_url.rstrip("/")
    ):
        raise ExtractionConfigError(
            f"Endpoint URL {normalized!r} must match registered official URL {allowed_base_url.rstrip('/')!r} or loopback."
        )
    return normalized


@lru_cache(maxsize=1)
def load_model_registry() -> ModelRegistry:
    """Load and validate the bundled models.toml registry."""
    raw = tomllib.loads(
        (resources.files("hvs_catalog.extract") / "models.toml").read_text(
            encoding="utf-8"
        )
    )
    channels: dict[str, ChannelProfile] = {}
    for name, cfg in raw.get("channels", {}).items():
        base_url = validate_endpoint_url(cfg["base_url"])
        cred_env = cfg["credential_env"]
        if not _ENV_NAME_RE.fullmatch(cred_env):
            raise ExtractionConfigError(
                f"Invalid credential_env in channel {name!r}: {cred_env!r}."
            )
        channels[name] = ChannelProfile(
            name=name,
            base_url=base_url,
            credential_env=cred_env,
            routing_style=cfg["routing_style"],
            default_concurrency=int(cfg["default_concurrency"]),
            default_rpm=int(cfg["default_rpm"]) if "default_rpm" in cfg else None,
        )

    models: dict[tuple[str, str], ModelProfile] = {}
    for cfg in raw.get("models", {}).values():
        channel_name = cfg["channel"]
        if channel_name not in channels:
            raise ExtractionConfigError(
                f"Model {cfg.get('model')!r} references unknown channel {channel_name!r}."
            )
        specs: list[ParameterSpec] = []
        for param_name, spec_cfg in cfg.get("parameters", {}).items():
            py_types = tuple(_TYPE_MAP[t] for t in spec_cfg["types"])
            specs.append(
                ParameterSpec(
                    name=param_name,
                    types=py_types,
                    minimum=spec_cfg.get("minimum"),
                    maximum=spec_cfg.get("maximum"),
                    choices=(
                        tuple(spec_cfg["choices"]) if "choices" in spec_cfg else None
                    ),
                    exclusive_minimum=bool(spec_cfg.get("exclusive_minimum", False)),
                    exclusive_maximum=bool(spec_cfg.get("exclusive_maximum", False)),
                )
            )
        profile = ModelProfile(
            channel=channel_name,
            model=cfg["model"],
            provider=cfg["provider"],
            output_parameter=cfg["output_parameter"],
            maximum_output=int(cfg["maximum_output"]),
            maximum_images=int(cfg["maximum_images"]),
            account_concurrency=int(cfg["account_concurrency"]),
            defaults=dict(cfg.get("defaults", {})),
            specs=tuple(specs),
            sources=tuple(cfg.get("sources", [])),
            output_accounting=cfg["output_accounting"],
            response_policy=cfg.get("response_policy"),
            extra_notes=tuple(cfg.get("extra_notes", [])),
        )
        profile.validate_parameters(profile.defaults)
        models[profile.key] = profile
    return ModelRegistry(channels=channels, models=models)


def list_models() -> list[dict[str, Any]]:
    """Describe every registered channel/model route from models.toml."""
    reg = load_model_registry()
    return [p.describe(reg.channel(p.channel)) for p in reg.models.values()]


class _StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StageModelConfig(_StrictConfig):
    """Explicit channel, model, input mode, streaming, and parameter choice for one stage."""

    channel: str = "deepseek"
    model: str = "deepseek-flash"
    provider: str | None = None
    input_mode: InputMode | None = None
    stream: bool = True
    # None selects the profile's documented defaults; {} deliberately omits optional parameters.
    parameters: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_against_registry(self) -> Self:
        reg = load_model_registry()
        profile = reg.model(self.channel, self.model)
        if self.provider not in (None, profile.provider):
            raise ExtractionConfigError(
                f"Model {self.channel}:{self.model} requires provider {profile.provider!r}."
            )
        object.__setattr__(self, "provider", profile.provider)

        resolved_mode: InputMode = (
            self.input_mode
            if self.input_mode is not None
            else ("text_and_images" if profile.maximum_images > 0 else "text_only")
        )
        if resolved_mode == "text_and_images" and profile.maximum_images == 0:
            raise ExtractionConfigError(
                f"Model {self.channel}:{self.model} supports text_only input only."
            )
        object.__setattr__(self, "input_mode", resolved_mode)

        raw_params = profile.defaults if self.parameters is None else self.parameters
        validated = profile.validate_parameters(raw_params)
        object.__setattr__(self, "parameters", validated)
        return self

    def profile(self) -> ModelProfile:
        return load_model_registry().model(self.channel, self.model)

    def channel_profile(self) -> ChannelProfile:
        return load_model_registry().channel(self.channel)


class ChannelRuntimeConfig(_StrictConfig):
    """Optional per-channel concurrency, RPM, endpoint, and credential overrides."""

    base_url: str | None = None
    credential_env: str | None = None
    quota_group: str | None = None
    concurrency: int | None = Field(default=None, ge=1)
    rpm: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        if self.credential_env is not None and not _ENV_NAME_RE.fullmatch(
            self.credential_env
        ):
            raise ExtractionConfigError(
                f"Invalid credential_env override: {self.credential_env!r}."
            )
        if self.quota_group is not None and not self.quota_group.strip():
            raise ExtractionConfigError("quota_group cannot be blank.")
        return self


class RuntimeConfig(_StrictConfig):
    """Transport timeouts, retry policy, upload gate, and per-channel concurrency controls."""

    concurrency: int | None = Field(default=None, ge=1)
    rpm: int | None = Field(default=None, ge=1)
    upload_concurrency: int = Field(default=4, ge=1)
    connect_timeout: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    upload_timeout: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    idle_timeout: float = Field(default=180.0, gt=0, allow_inf_nan=False)
    total_timeout: float = Field(default=600.0, gt=0, allow_inf_nan=False)
    max_attempts: int = Field(default=3, ge=1, le=3)
    retry_post_send_network_errors: bool = True
    max_response_bytes: int = Field(default=256 * 1024 * 1024, ge=1)
    channels: dict[str, ChannelRuntimeConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_channel_overrides(self) -> Self:
        reg = load_model_registry()
        for ch_name, override in self.channels.items():
            ch = reg.channel(ch_name)
            if override.base_url is not None:
                validate_endpoint_url(override.base_url, allowed_base_url=ch.base_url)
        return self


def _default_roster_model() -> StageModelConfig:
    return StageModelConfig(
        channel="deepseek",
        model="deepseek-flash",
        input_mode="text_and_images",
        stream=True,
        parameters={
            "max_tokens": 393216,
            "thinking_type": "enabled",
            "reasoning_effort": "max",
        },
    )


def _default_quantities_model() -> StageModelConfig:
    return StageModelConfig(
        channel="deepseek",
        model="deepseek-flash",
        input_mode="text_and_images",
        stream=True,
        parameters={
            "max_tokens": 393216,
            "thinking_type": "enabled",
            "reasoning_effort": "low",
        },
    )


class ExtractionConfig(_StrictConfig):
    """Complete non-secret extraction configuration (extraction.json)."""

    max_format_corrections: int = Field(default=2, ge=0, le=2)
    roster: StageModelConfig = Field(default_factory=_default_roster_model)
    quantities: StageModelConfig = Field(default_factory=_default_quantities_model)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)

    def stage_model(self, step: StepName) -> StageModelConfig:
        if step == "roster":
            return self.roster
        if step == "quantities":
            return self.quantities
        raise ExtractionConfigError(f"Unknown extraction step: {step!r}.")

    def effective_base_url(self, channel: str) -> str:
        ch = load_model_registry().channel(channel)
        override = self.runtime.channels.get(channel)
        if override and override.base_url is not None:
            return validate_endpoint_url(
                override.base_url, allowed_base_url=ch.base_url
            )
        return ch.base_url

    def effective_credential_env(self, channel: str) -> str:
        ch = load_model_registry().channel(channel)
        override = self.runtime.channels.get(channel)
        if override and override.credential_env is not None:
            return override.credential_env
        return ch.credential_env

    def effective_quota_group(self, channel: str) -> str:
        override = self.runtime.channels.get(channel)
        if override and override.quota_group is not None:
            return override.quota_group
        return f"{channel}:{self.effective_credential_env(channel)}"

    def effective_concurrency(self, channel: str) -> int:
        ch = load_model_registry().channel(channel)
        override = self.runtime.channels.get(channel)
        if override and override.concurrency is not None:
            return override.concurrency
        if self.runtime.concurrency is not None:
            return self.runtime.concurrency
        return ch.default_concurrency

    def effective_rpm(self, channel: str) -> int | None:
        ch = load_model_registry().channel(channel)
        override = self.runtime.channels.get(channel)
        if override and override.rpm is not None:
            return override.rpm
        if self.runtime.rpm is not None:
            return self.runtime.rpm
        return ch.default_rpm


def load_extraction_config(path: Path | None = None) -> ExtractionConfig:
    """Load and validate an extraction.json file, or return the default configuration."""
    if path is None:
        return ExtractionConfig()
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return ExtractionConfig.model_validate(raw)
    except (
        OSError,
        json.JSONDecodeError,
        ValidationError,
        ExtractionConfigError,
    ) as exc:
        raise ExtractionConfigError(f"Invalid extraction config {path}: {exc}") from exc


def check_extraction_config(config: ExtractionConfig) -> dict[str, Any]:
    """Offline configuration validation and effective parameter manifest."""
    validated = ExtractionConfig.model_validate(config.model_dump(mode="python"))
    steps: list[dict[str, Any]] = []
    for step in ("roster", "quantities"):
        stage = validated.stage_model(step)
        profile = stage.profile()
        channel = stage.channel_profile()
        steps.append(
            {
                "step": step,
                "channel": stage.channel,
                "routing_style": channel.routing_style,
                "model": stage.model,
                "provider": stage.provider,
                "base_url": validated.effective_base_url(stage.channel),
                "credential_env": validated.effective_credential_env(stage.channel),
                "input_mode": stage.input_mode,
                "stream": stage.stream,
                "concurrency": validated.effective_concurrency(stage.channel),
                "rpm": validated.effective_rpm(stage.channel),
                "maximum_images": profile.maximum_images,
                "response_policy": profile.response_policy,
                "parameters": profile.parameter_manifest(stage.parameters or {}),
            }
        )
    return {
        "configuration": validated.model_dump(mode="json"),
        "steps": steps,
    }


def resolve_credential(
    credential_env: str,
    *,
    explicit: str | None = None,
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve one API key: explicit value > process environment > explicit .env file."""
    if not _ENV_NAME_RE.fullmatch(credential_env):
        raise ExtractionConfigError(f"Invalid credential env name: {credential_env!r}.")
    value = explicit
    if not value:
        env = os.environ if environ is None else environ
        value = env.get(credential_env)
    if not value and env_file is not None:
        try:
            text = Path(env_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ExtractionConfigError(
                f"Unable to read credential file {env_file}: {exc}"
            ) from exc
        for line in text.splitlines():
            match = re.match(
                r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line
            )
            if match and match.group(1) == credential_env:
                try:
                    parts = shlex.split(match.group(2), comments=True, posix=True)
                except ValueError as exc:
                    raise ExtractionConfigError(
                        "Invalid quoting in credential environment file."
                    ) from exc
                if len(parts) != 1:
                    raise ExtractionConfigError(
                        "Invalid credential value in environment file."
                    )
                value = parts[0]
    if not value or "\n" in value or "\r" in value:
        raise ExtractionConfigError(f"Missing or invalid credential: {credential_env}.")
    return value
