"""Zero-SQLite cross-process JSON rate limiter bucketed per channel/account group."""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from ._io import atomic_write_json, lock_file, unlock_file

LLM_RATE_STATE_ENV = "HVS_CATALOG_LLM_RATE_STATE"


class RateLimitError(RuntimeError):
    """Raised when rate-limit acquisition fails or its state file is corrupted."""


class Clock(Protocol):
    """Wall-clock and sleep abstraction for deterministic offline tests."""

    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Default wall-clock implementation."""

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


def default_llm_rate_state_path() -> Path:
    """Return the per-user OS cache file for cross-process LLM rate-limit coordination."""
    override = os.environ.get(LLM_RATE_STATE_ENV)
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "hvs-catalog" / "llm-rate-limit.json"


class LlmRateLimiter:
    """Cross-process per-group concurrency leases, optional 60s RPM window, and cooldowns."""

    def __init__(
        self,
        state_path: Path | None = None,
        *,
        clock: Clock | None = None,
    ) -> None:
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else default_llm_rate_state_path()
        )
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        self.clock: Clock = clock if clock is not None else SystemClock()

    @contextmanager
    def _locked_state(self) -> Iterator[tuple[dict[str, Any], list[bool]]]:
        """Yield (state, [dirty]); writes/fsyncs disk only when dirty[0] is set True."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            lock_file(fd)
            state = self._read_state()
            dirty = [False]
            yield state, dirty
            if dirty[0]:
                atomic_write_json(self.state_path, state, indent=2)
        finally:
            try:
                unlock_file(fd)
            finally:
                os.close(fd)

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"groups": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RateLimitError(
                f"Corrupted LLM rate-limit state file {self.state_path}: {exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
            raise RateLimitError(
                f"Invalid LLM rate-limit state file format: {self.state_path}"
            )
        return data

    def _bucket(self, state: dict[str, Any], group: str) -> dict[str, Any]:
        groups = state["groups"]
        bucket = groups.get(group)
        if bucket is None:
            bucket = {"cooldown_until": 0.0, "calls": [], "leases": {}}
            groups[group] = bucket
        if (
            not isinstance(bucket, dict)
            or not isinstance(bucket.get("calls"), list)
            or not isinstance(bucket.get("leases"), dict)
        ):
            raise RateLimitError(f"Corrupted bucket {group!r} in {self.state_path}")
        return bucket

    def acquire(
        self,
        group: str,
        *,
        concurrency: int,
        rpm: int | None,
        lease_ttl: float,
        wait_timeout: float,
    ) -> str:
        """Acquire one concurrency lease and optional RPM slot, waiting up to wait_timeout."""
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if rpm is not None and rpm < 1:
            raise ValueError("rpm must be >= 1 when set")
        deadline = self.clock.now() + max(0.0, wait_timeout)

        while True:
            now = self.clock.now()
            wait_for: float | None = None
            with self._locked_state() as (state, dirty):
                bucket = self._bucket(state, group)
                new_leases = {
                    lid: exp
                    for lid, exp in bucket["leases"].items()
                    if isinstance(exp, (int, float)) and exp > now
                }
                new_calls = [
                    ts
                    for ts in bucket["calls"]
                    if isinstance(ts, (int, float)) and ts > now - 60.0
                ]
                if len(new_leases) != len(bucket["leases"]) or len(new_calls) != len(
                    bucket["calls"]
                ):
                    bucket["leases"] = new_leases
                    bucket["calls"] = new_calls
                    dirty[0] = True
                cooldown_until = float(bucket.get("cooldown_until", 0.0))
                if cooldown_until > now:
                    wait_for = cooldown_until - now
                elif len(bucket["leases"]) >= concurrency:
                    wait_for = 0.05
                elif rpm is not None and len(bucket["calls"]) >= rpm:
                    oldest = min(bucket["calls"])
                    wait_for = max(0.05, (oldest + 60.0) - now)
                else:
                    lease_id = uuid.uuid4().hex
                    bucket["leases"][lease_id] = now + max(1.0, lease_ttl)
                    if rpm is not None:
                        bucket["calls"].append(now)
                    dirty[0] = True
                    return lease_id

            remaining = deadline - self.clock.now()
            if remaining <= 0:
                raise TimeoutError(
                    f"LLM rate-limit wait expired for group {group!r} before sending."
                )
            self.clock.sleep(min(wait_for or 0.05, 0.25, remaining))

    def release(self, group: str, lease_id: str) -> None:
        """Release a previously acquired concurrency lease."""
        with self._locked_state() as (state, dirty):
            bucket = self._bucket(state, group)
            if bucket["leases"].pop(lease_id, None) is not None:
                dirty[0] = True

    def cooldown(self, group: str, seconds: float) -> None:
        """Extend the shared cooldown timestamp for one rate-limit group."""
        until = self.clock.now() + max(0.0, seconds)
        with self._locked_state() as (state, dirty):
            bucket = self._bucket(state, group)
            current = float(bucket.get("cooldown_until", 0.0))
            if until > current:
                bucket["cooldown_until"] = until
                dirty[0] = True
