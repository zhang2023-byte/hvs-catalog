"""Cross-process arXiv throttle gate shared per OS user."""

from __future__ import annotations

import json
import math
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ._io import (
    LOCK_WAIT_POLL_SECONDS,
    atomic_write_json,
    lock_file,
    monotonic_now,
    try_lock_file,
    unlock_file,
)

MIN_REQUEST_INTERVAL = 3.0
STATE_VERSION = 3
WAIT_RECHECK_SECONDS = 1.0

_STATE_FILE_NAME = "arxiv-rate-gate.json"
_CACHE_DIR_NAME = "hvs-catalog"


class Clock(Protocol):
    """Injectable wall clock with sleep support for deterministic testing."""

    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Production wall clock using monotonic deadlines for sleep completion."""

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        remaining = max(0.0, float(seconds))
        deadline = time.monotonic() + remaining
        while remaining > 0:
            time.sleep(remaining)
            remaining = deadline - time.monotonic()


def default_rate_gate_state_path() -> Path:
    """Return the per-user shared arXiv throttle state path without creating files."""
    override = os.environ.get("HVS_CATALOG_ARXIV_RATE_STATE")
    if override:
        return Path(override)
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Caches"
    elif sys.platform == "win32":  # pragma: no cover - platform-specific
        local = os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
        return Path(local) / _CACHE_DIR_NAME / "Cache" / _STATE_FILE_NAME
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", str(home / ".cache")))
    return base / _CACHE_DIR_NAME / _STATE_FILE_NAME


class RateLimitError(RuntimeError):
    """Raised when a throttle wait exceeds the caller's allowed wait budget."""

    def __init__(self, message: str, *, wait_seconds: float | None = None) -> None:
        super().__init__(message)
        self.wait_seconds = wait_seconds


class RateLimitStateError(RuntimeError):
    """Raised when persisted throttle state is corrupt or has an incompatible version."""


@dataclass(frozen=True)
class RateGateSnapshot:
    """Read-only diagnostic view of the throttle gate state."""

    next_allowed_at: float | None
    cooldown_until: float | None
    updated_at: float | None
    state_error: str | None = None


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite_or_zero(value: object) -> float:
    if not _is_number(value):
        return 0.0
    number = float(value)
    return number if math.isfinite(number) else 0.0


def _effective_base(state: dict[str, Any]) -> float:
    return max(
        _finite_or_zero(state.get("next_allowed_at")),
        _finite_or_zero(state.get("cooldown_until")),
    )


class TransferLease:
    """Exclusive HTTP connection lease issued by RateLimitGate.transfer."""

    def __init__(
        self, gate: RateLimitGate, state: dict[str, Any], granted_at: float
    ) -> None:
        self._gate = gate
        self._state = state
        self.granted_at = granted_at
        self._active = True

    def record_cooldown(self, until: float) -> None:
        """Persist a server-mandated cooldown deadline while holding the lease lock."""
        if not self._active:
            raise RuntimeError(
                "Cannot record cooldown after the transfer lease has ended."
            )
        self._gate._record_cooldown_locked(self._state, until)


class RateLimitGate:
    """Cross-process arXiv throttle gate enforcing single-connection >= 3s spacing.

    Uses an OS advisory file lock on a sibling `.lock` file so at most one local
    connection is active at any time. Pre-registers `next_allowed_at` before yielding
    and updates it on completion; crashes release the OS lock automatically while the
    pre-registered spacing guards the next request. Corrupt state fails closed and
    preserves bytes untouched.
    """

    def __init__(
        self,
        state_path: str | os.PathLike[str],
        *,
        min_interval: float = MIN_REQUEST_INTERVAL,
        clock: Clock | None = None,
    ) -> None:
        interval = float(min_interval)
        if not math.isfinite(interval) or interval < MIN_REQUEST_INTERVAL:
            raise ValueError(
                f"min_interval cannot be below {MIN_REQUEST_INTERVAL}s: {min_interval!r}; "
                "inject a fake clock for fast tests instead."
            )
        self.state_path = Path(state_path)
        self.min_interval = interval
        self.clock: Clock = clock if clock is not None else SystemClock()

    def _lock_path(self) -> Path:
        return self.state_path.with_name(self.state_path.name + ".lock")

    def _open_lock_fd(self) -> int:
        lock_path = self._lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)

    def _acquire_lock(self, fd: int, *, deadline: float | None) -> None:
        if deadline is None:
            lock_file(fd)
            return
        while not try_lock_file(fd):
            budget_left = deadline - monotonic_now(self.clock)
            if budget_left <= 0:
                raise RateLimitError(
                    "Timed out waiting for the arXiv coordination lock.",
                    wait_seconds=0.0,
                )
            self.clock.sleep(min(budget_left, LOCK_WAIT_POLL_SECONDS))
        if monotonic_now(self.clock) > deadline:
            unlock_file(fd)
            raise RateLimitError(
                "Coordination lock acquired past the wait budget.",
                wait_seconds=0.0,
            )

    def _read_state_file(self) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return None
        try:
            raw = self.state_path.read_bytes()
        except OSError as exc:
            raise RateLimitStateError(
                f"Cannot read throttle state file {self.state_path}: {exc}"
            ) from exc
        if not raw:
            raise RateLimitStateError(
                f"Throttle state file is empty (corrupt); preserved at {self.state_path}"
            )
        try:
            state = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RateLimitStateError(
                f"Corrupt throttle state JSON at {self.state_path}: {exc}"
            ) from exc
        if not isinstance(state, dict):
            raise RateLimitStateError(
                f"Throttle state root must be a JSON object: {self.state_path}"
            )
        version = state.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise RateLimitStateError(
                f"Invalid throttle state version type at {self.state_path}: {version!r}"
            )
        if version != STATE_VERSION:
            raise RateLimitStateError(
                f"Incompatible throttle state version {version} (expected {STATE_VERSION}) "
                f"at {self.state_path}"
            )
        for key in ("next_allowed_at", "cooldown_until", "updated_at"):
            value = state.get(key)
            if value is None:
                continue
            if not _is_number(value) or not math.isfinite(float(value)):
                raise RateLimitStateError(
                    f"Invalid throttle state field {key}={value!r} at {self.state_path}"
                )
        return state

    def _write_state_file(self, state: dict[str, Any]) -> None:
        atomic_write_json(
            self.state_path, {"version": STATE_VERSION, **state}, indent=None
        )

    def _record_cooldown_locked(self, state: dict[str, Any], until: float) -> None:
        value = float(until)
        if not math.isfinite(value):
            raise ValueError(f"Cooldown deadline must be a finite number: {until!r}")
        current = state.get("cooldown_until")
        merged = value if not _is_number(current) else max(float(current), value)
        state["cooldown_until"] = merged
        state["updated_at"] = self.clock.now()
        self._write_state_file(state)

    @contextmanager
    def transfer(self, *, max_wait: float | None = None) -> Iterator[TransferLease]:
        """Acquire an exclusive arXiv connection lease honoring spacing and cooldown."""
        if max_wait is not None:
            max_wait = float(max_wait)
            if not math.isfinite(max_wait) or max_wait < 0:
                raise ValueError(
                    f"max_wait must be a finite non-negative number or None: {max_wait!r}"
                )
        deadline = None if max_wait is None else monotonic_now(self.clock) + max_wait
        fd = self._open_lock_fd()
        try:
            if max_wait is None:
                self._acquire_lock(fd, deadline=None)
            elif max_wait > 0:
                self._acquire_lock(fd, deadline=deadline)
            elif not try_lock_file(fd):
                raise RateLimitError(
                    "arXiv coordination lock is busy under zero wait budget.",
                    wait_seconds=0.0,
                )
            try:
                while True:
                    state = self._read_state_file() or {}
                    now = self.clock.now()
                    base = _effective_base(state)
                    if base <= now:
                        if (
                            max_wait is not None
                            and max_wait > 0
                            and monotonic_now(self.clock) > deadline
                        ):
                            raise RateLimitError(
                                "Wait budget expired before transfer admission.",
                                wait_seconds=0.0,
                            )
                        break
                    required = base - now
                    budget_left = (
                        None
                        if deadline is None
                        else deadline - monotonic_now(self.clock)
                    )
                    if budget_left is not None:
                        if required > budget_left:
                            raise RateLimitError(
                                f"Throttle requires waiting {required:.3f}s, exceeding "
                                f"remaining budget {max(budget_left, 0.0):.3f}s.",
                                wait_seconds=required,
                            )
                        step = min(required, WAIT_RECHECK_SECONDS, budget_left)
                    else:
                        step = min(required, WAIT_RECHECK_SECONDS)
                    unlock_file(fd)
                    try:
                        self.clock.sleep(step)
                    finally:
                        self._acquire_lock(fd, deadline=deadline)

                granted = self.clock.now()
                state["next_allowed_at"] = max(
                    _finite_or_zero(state.get("next_allowed_at")),
                    granted + self.min_interval,
                )
                state["updated_at"] = granted
                self._write_state_file(state)

                lease = TransferLease(self, state, granted)
                try:
                    yield lease
                finally:
                    lease._active = False
                    completed = self.clock.now()
                    state["next_allowed_at"] = max(
                        _finite_or_zero(state.get("next_allowed_at")),
                        completed + self.min_interval,
                    )
                    state["updated_at"] = completed
                    self._write_state_file(state)
            finally:
                unlock_file(fd)
        finally:
            os.close(fd)

    def record_cooldown(self, until: float) -> None:
        """Persist a server-mandated cooldown deadline outside an active lease."""
        fd = self._open_lock_fd()
        try:
            lock_file(fd)
            try:
                state = self._read_state_file() or {}
                self._record_cooldown_locked(state, until)
            finally:
                unlock_file(fd)
        finally:
            os.close(fd)

    def snapshot(self) -> RateGateSnapshot:
        """Return a read-only diagnostic snapshot without modifying state on disk."""
        fd = self._open_lock_fd()
        try:
            lock_file(fd)
            try:
                try:
                    state = self._read_state_file()
                except RateLimitStateError as exc:
                    return RateGateSnapshot(None, None, None, state_error=str(exc))
            finally:
                unlock_file(fd)
        finally:
            os.close(fd)
        if state is None:
            return RateGateSnapshot(None, None, None, state_error=None)

        def _pick(key: str) -> float | None:
            val = state.get(key)
            return float(val) if _is_number(val) else None

        return RateGateSnapshot(
            next_allowed_at=_pick("next_allowed_at"),
            cooldown_until=_pick("cooldown_until"),
            updated_at=_pick("updated_at"),
            state_error=None,
        )
