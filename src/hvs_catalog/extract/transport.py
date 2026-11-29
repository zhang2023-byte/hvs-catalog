"""Unified OpenAI-compatible HTTP/SSE transport with 4 clocks, upload gate, and secret redaction."""

from __future__ import annotations

import codecs
import json
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import IO, Any, Protocol

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util import Timeout

from .config import RuntimeConfig, validate_endpoint_url
from .validation import normalize_tool_arguments, strict_json

_UPLOAD_LOCK = threading.Lock()
_UPLOAD_GATES: dict[int, threading.BoundedSemaphore] = {}

_RETAINED_HEADERS = frozenset(
    {
        "content-type",
        "x-request-id",
        "request-id",
        "x-trace-id",
        "trace-id",
        "retry-after",
        "tokendance-recovery-action",
    }
)


def _upload_semaphore(limit: int) -> threading.BoundedSemaphore:
    with _UPLOAD_LOCK:
        gate = _UPLOAD_GATES.get(limit)
        if gate is None:
            gate = threading.BoundedSemaphore(limit)
            _UPLOAD_GATES[limit] = gate
        return gate


def redact_secrets(value: Any, secret: str) -> Any:
    """Recursively replace credential occurrences with [REDACTED]."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, dict):
        return {
            redact_secrets(str(k), secret): redact_secrets(v, secret)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(v, secret) for v in value]
    return value


def parse_retry_after(value: str | None) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into non-negative seconds."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return max(0.0, (dt - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError):
            return None


def token_usage(body: dict[str, Any]) -> dict[str, int | None]:
    """Extract normalized token usage counters, keeping unknown values as None."""
    usage = body.get("usage")
    if not isinstance(usage, dict):
        usage = {}

    def _count(*values: Any) -> int | None:
        return next((v for v in values if type(v) is int and v >= 0), None)

    inputs = _count(usage.get("prompt_tokens"), usage.get("input_tokens"))
    outputs = _count(usage.get("completion_tokens"), usage.get("output_tokens"))
    total = _count(usage.get("total_tokens"))
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    prompt_details = usage.get("prompt_tokens_details")
    comp_details = usage.get("completion_tokens_details")
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "cached_tokens": _count(
            prompt_details.get("cached_tokens")
            if isinstance(prompt_details, dict)
            else None,
            usage.get("prompt_cache_hit_tokens"),
        ),
        "reasoning_tokens": _count(
            comp_details.get("reasoning_tokens")
            if isinstance(comp_details, dict)
            else None,
        ),
        "total_tokens": total,
    }


def _exception_facts(exc: BaseException) -> list[dict[str, Any]]:
    """Preserve exception types and errno without URLs, headers, or credentials."""
    result: list[dict[str, Any]] = []
    seen: set[int] = set()

    def walk(err: Any) -> None:
        if not isinstance(err, BaseException) or id(err) in seen:
            return
        seen.add(id(err))
        result.append(
            {"type": type(err).__name__, "errno": getattr(err, "errno", None)}
        )
        for child in (
            *err.args,
            getattr(err, "reason", None),
            err.__cause__,
            err.__context__,
        ):
            walk(child)

    walk(exc)
    return result


class RawResponseSpool:
    """Redact secrets across arbitrary chunk boundaries before writing raw spool."""

    def __init__(self, stream: IO[bytes], secret: str) -> None:
        self._stream = stream
        self._secret = secret.encode("utf-8")
        self._pending = b""

    def write(self, chunk: bytes, *, final: bool = False) -> None:
        buf = self._pending + chunk
        if not self._secret:
            safe = buf
            self._pending = b""
        else:
            end = len(buf) if final else max(0, len(buf) - len(self._secret) + 1)
            parts: list[bytes] = []
            start = 0
            while start < end:
                found = buf.find(self._secret, start)
                if found < 0 or found >= end:
                    parts.append(buf[start:end])
                    start = end
                else:
                    parts.append(buf[start:found])
                    parts.append(b"[REDACTED]")
                    start = found + len(self._secret)
            self._pending = buf[start:]
            safe = b"".join(parts)
        if safe:
            self._stream.write(safe)


class SSEDecoder:
    """Incremental UTF-8 & CR/LF SSE frame decoder; natively ignores : keep-alive comments."""

    def __init__(self, consume: Any) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._line = ""
        self._data: list[str] = []
        self._consume = consume
        self._after_cr = False

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(chunk, final=final)
        start = 0
        for i, char in enumerate(text):
            if self._after_cr:
                self._after_cr = False
                if char == "\n":
                    start = i + 1
                    continue
            if char in "\r\n":
                self._line += text[start:i]
                self._flush_line()
                start = i + 1
                self._after_cr = char == "\r"
        self._line += text[start:]
        if final:
            self._flush_line()
            self._flush_line()

    def _flush_line(self) -> None:
        line, self._line = self._line, ""
        # Comment lines (e.g. ": keep-alive") and empty lines without buffered data are ignored.
        if line.startswith("data:"):
            self._data.append(line[5:].lstrip(" "))
        elif not line and self._data:
            self._consume("\n".join(self._data))
            self._data.clear()


class SSEBody:
    """Accumulate OpenAI Chat Completions SSE deltas into a single choice message."""

    def __init__(self) -> None:
        self.body: dict[str, Any] = {}
        self.message: dict[str, list[str]] = {"content": [], "reasoning_content": []}
        self.tools: dict[int, dict[str, Any]] = {}
        self.finish: str | None = None
        self.done: bool = False
        self.error: str | None = None
        self.events: int = 0

    def add(self, event: str) -> None:
        self.events += 1
        if event == "[DONE]":
            self.done = True
            return
        try:
            self._add(strict_json(event))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            self.error = type(exc).__name__

    def _add(self, part: Any) -> None:
        if not isinstance(part, dict) or "error" in part:
            raise ValueError("invalid_stream_event")
        for key in ("id", "model", "usage", "created"):
            if key in part and part[key] is not None:
                self.body[key] = part[key]
        choices = part.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("invalid_choices")
        if not choices:
            return
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise ValueError("invalid_choice_index")
        self.finish = choice.get("finish_reason") or self.finish
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise TypeError("invalid_delta")
        for key in self.message:
            value = delta.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise TypeError("invalid_delta")
                self.message[key].append(value)
        for tool in delta.get("tool_calls") or []:
            if not isinstance(tool, dict):
                raise TypeError("invalid_tool_delta")
            idx = tool.get("index", 0)
            if type(idx) is not int or idx < 0:
                raise TypeError("invalid_tool_delta")
            current = self.tools.setdefault(
                idx,
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": [], "arguments": []},
                },
            )
            if tool.get("id"):
                current["id"] = tool["id"]
            fn = tool.get("function") or {}
            if not isinstance(fn, dict):
                raise TypeError("invalid_tool_delta")
            for key in ("name", "arguments"):
                value = fn.get(key)
                if value is not None:
                    if not isinstance(value, str):
                        raise TypeError("invalid_tool_delta")
                    current["function"][key].append(value)

    def result(self) -> dict[str, Any]:
        msg: dict[str, Any] = {
            key: "".join(chunks)
            for key, chunks in self.message.items()
            if key == "content" or chunks
        }
        if self.tools:
            msg["tool_calls"] = [
                {
                    "id": self.tools[idx]["id"],
                    "type": self.tools[idx]["type"],
                    "function": {
                        field: "".join(chunks)
                        for field, chunks in self.tools[idx]["function"].items()
                    },
                }
                for idx in sorted(self.tools)
            ]
        return {
            **self.body,
            "choices": [{"index": 0, "message": msg, "finish_reason": self.finish}],
        }


class _UploadAdapter(HTTPAdapter):
    """Keep connect, body upload, and response reading on separate timeouts."""

    def __init__(
        self,
        runtime: RuntimeConfig,
        on_phase: Any,
        register_socket: Any,
        release_upload: Any,
        deadline: float,
    ) -> None:
        class _TrackedConn:
            def _new_conn(self):
                sock = super()._new_conn()
                register_socket(sock)
                return sock

            def connect(self):
                on_phase("connect")
                super().connect()
                if getattr(self, "sock", None) is not None:
                    register_socket(self.sock)

            def request(self, *args, **kwargs):
                try:
                    if getattr(self, "sock", None) is None:
                        self.connect()
                    on_phase("upload")
                    self.timeout = min(
                        runtime.upload_timeout,
                        max(0.001, deadline - time.monotonic()),
                    )
                    super().request(*args, **kwargs)
                    on_phase("response_headers")
                finally:
                    release_upload()

        class _HTTP(_TrackedConn, HTTPConnection):
            pass

        class _HTTPS(_TrackedConn, HTTPSConnection):
            pass

        class _HTTPPool(HTTPConnectionPool):
            ConnectionCls = _HTTP

        class _HTTPSPool(HTTPSConnectionPool):
            ConnectionCls = _HTTPS

        super().__init__(max_retries=0)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _HTTPPool,
            "https": _HTTPSPool,
        }


@dataclass
class TransportOutcome:
    """Structured result of one physical HTTP/SSE attempt (always redacted)."""

    status_code: int | None
    headers: dict[str, str]
    body: dict[str, Any] | None
    message: dict[str, Any] | None
    effective_message: dict[str, Any] | None
    finish_reason: str | None
    returned_model: str | None
    service_request_id: str | None
    usage: dict[str, int | None]
    error: str | None
    uncertain: bool
    retryable: bool
    retry_after: float | None
    normalization: dict[str, Any] | None
    transport: dict[str, Any] = field(default_factory=dict)
    raw_bytes: bytes | None = None


def network_retry_allowed(outcome: TransportOutcome, runtime: RuntimeConfig) -> bool:
    """Return True only when this archived physical failure is eligible for automatic retry."""
    if outcome.error is None:
        return False
    if outcome.retryable and not outcome.uncertain:
        return True
    if not runtime.retry_post_send_network_errors:
        return False
    if outcome.error == "http_error":
        status = outcome.status_code
        return type(status) is int and (status >= 500 or status in {408, 499})
    if outcome.error == "stream_incomplete":
        return outcome.transport.get("phase") == "decode"
    if outcome.error == "completion_unknown":
        return outcome.transport.get("phase") in {
            "connect",
            "upload",
            "response_headers",
            "read",
        } and bool(
            outcome.transport.get("exceptions")
            or outcome.transport.get("total_deadline_expired")
        )
    return False


def is_proven_unsent(response_record: dict[str, Any]) -> bool:
    """Return True only when an archived response proves the request never reached execution."""
    error = response_record.get("error")
    if error in {"upload_queue_expired", "quota_wait_expired"}:
        return not response_record.get("uncertain")
    if error in {"connection_failed", "rate_limited"}:
        return (
            not response_record.get("uncertain")
            and response_record.get("retryable") is True
        )
    transport = response_record.get("transport") or {}
    exc_types = {item.get("type") for item in transport.get("exceptions", [])}
    return (
        error == "completion_unknown"
        and transport.get("phase") == "connect"
        and transport.get("request_started") is not True
        and transport.get("response_bytes") == 0
        and bool(exc_types & {"ReadTimeout", "ConnectTimeout", "NewConnectionError"})
    )


def is_auth_circuit_break(outcome: TransportOutcome) -> bool:
    """Return True when an authentication/authorization failure must halt queued requests."""
    return outcome.status_code in {401, 403}


def _parse_chat_body(
    body: dict[str, Any],
    *,
    expected_tool: str,
    response_policy: str | None,
    transport_diag: dict[str, Any],
    stream: bool,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    str | None,
    dict[str, Any] | None,
    str | None,
]:
    """Parse one 200 Chat Completions body; returns (raw_msg, effective_msg, finish, norm, error)."""
    choices = body.get("choices")
    if (
        not isinstance(choices, list)
        or len(choices) != 1
        or not isinstance(choices[0], dict)
    ):
        return None, None, None, None, "invalid_choices"
    choice = choices[0]
    finish = choice.get("finish_reason")
    raw_msg = choice.get("message")
    if not isinstance(raw_msg, dict):
        return None, None, finish, None, "invalid_message"

    effective_msg, norm = normalize_tool_arguments(
        raw_msg,
        finish_reason=finish,
        expected_tool=expected_tool,
        response_policy=response_policy,
        body_complete=bool(transport_diag.get("response_body_complete", True)),
        sse_done=bool(transport_diag.get("sse_done", True)),
        stream=stream,
        raw_truncated=bool(transport_diag.get("raw_response_truncated", False)),
    )
    if finish == "length":
        return raw_msg, effective_msg, finish, norm, "truncated"
    if finish not in ("stop", "tool_calls"):
        return raw_msg, effective_msg, finish, norm, "invalid_finish_reason"

    calls = effective_msg.get("tool_calls") or []
    if not isinstance(calls, list) or len(calls) != 1:
        return raw_msg, effective_msg, finish, norm, "missing_or_multiple_tool_calls"
    if not isinstance(calls[0], dict) or calls[0].get("type", "function") != "function":
        return raw_msg, effective_msg, finish, norm, "invalid_message"
    fn = calls[0].get("function")
    if not isinstance(fn, dict):
        return raw_msg, effective_msg, finish, norm, "invalid_tool_arguments"
    if fn.get("name") != expected_tool:
        return raw_msg, effective_msg, finish, norm, "wrong_tool"
    try:
        args = fn.get("arguments", "")
        if not isinstance(args, str):
            raise TypeError("arguments must be string")
        strict_json(args)
    except (ValueError, TypeError):
        return raw_msg, effective_msg, finish, norm, "invalid_tool_arguments"

    return raw_msg, effective_msg, finish, norm, None


class LlmTransport(Protocol):
    """Seam for sending one OpenAI-compatible chat-completion request."""

    def send(
        self,
        *,
        base_url: str,
        allowed_base_url: str,
        wire_bytes: bytes,
        stream: bool,
        expected_tool: str,
        response_policy: str | None,
        runtime: RuntimeConfig,
        credential: str,
    ) -> TransportOutcome: ...


class OpenAIChatTransport:
    """Production HTTP/SSE adapter shared by official direct endpoints and Token Dance."""

    def send(
        self,
        *,
        base_url: str,
        allowed_base_url: str,
        wire_bytes: bytes,
        stream: bool,
        expected_tool: str,
        response_policy: str | None,
        runtime: RuntimeConfig,
        credential: str,
    ) -> TransportOutcome:
        endpoint = validate_endpoint_url(base_url, allowed_base_url=allowed_base_url)
        if credential and credential.encode("utf-8") in wire_bytes:
            raise ValueError("Credential value must not appear in model request body.")
        started = time.monotonic()
        deadline = started + runtime.total_timeout
        expired = threading.Event()
        sockets_lock = threading.Lock()
        sockets: list[Any] = []
        phase_started = started
        diagnostics: dict[str, Any] = {
            "phase": "upload_queue",
            "phase_seconds": {},
            "request_bytes": len(wire_bytes),
            "request_started": False,
            "response_bytes": 0,
            "response_body_complete": False,
            "raw_response_truncated": False,
            "total_deadline_expired": False,
            "exceptions": [],
        }

        spool = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115
        raw_writer = RawResponseSpool(spool, credential)
        merged = SSEBody()
        decoder = SSEDecoder(merged.add)
        parse_error: Exception | None = None
        gate = _upload_semaphore(runtime.upload_concurrency)
        held = False

        def set_phase(name: str) -> None:
            nonlocal phase_started
            now = time.monotonic()
            prev = diagnostics["phase"]
            times = diagnostics["phase_seconds"]
            times[prev] = times.get(prev, 0.0) + (now - phase_started)
            diagnostics["phase"] = name
            if name == "upload":
                diagnostics["request_started"] = True
            phase_started = now

        def release_upload() -> None:
            nonlocal held
            if held:
                held = False
                gate.release()

        def register_socket(sock: Any) -> None:
            with sockets_lock:
                sockets.append(sock)
                already_expired = expired.is_set()
            if already_expired:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def expire() -> None:
            with sockets_lock:
                expired.set()
                snapshot = tuple(sockets)
            for sock in snapshot:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        timer = threading.Timer(runtime.total_timeout, expire)
        timer.daemon = True
        session = requests.Session()
        session.trust_env = False
        adapter = _UploadAdapter(
            runtime, set_phase, register_socket, release_upload, deadline
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        status_code: int | None = None
        headers: dict[str, str] = {}
        body: dict[str, Any] | None = None
        response: requests.Response | None = None

        def _finish_outcome(
            *,
            error: str | None,
            uncertain: bool = False,
            retryable: bool = False,
            retry_after: float | None = None,
            raw_msg: dict[str, Any] | None = None,
            effective_msg: dict[str, Any] | None = None,
            finish_reason: str | None = None,
            normalization: dict[str, Any] | None = None,
        ) -> TransportOutcome:
            raw_writer.write(b"", final=True)
            spool.flush()
            diagnostics["elapsed_seconds"] = round(time.monotonic() - started, 4)
            diagnostics["total_deadline_expired"] = expired.is_set()
            if stream and status_code == 200:
                diagnostics["sse_events"] = merged.events
                diagnostics["sse_done"] = merged.done
            keep_raw = bool(error or normalization)
            raw_data: bytes | None = None
            if keep_raw:
                spool.seek(0)
                data = spool.read()
                if data:
                    raw_data = data
            safe_body = redact_secrets(body, credential)
            safe_headers = redact_secrets(headers, credential)
            safe_raw_msg = redact_secrets(raw_msg, credential)
            safe_eff_msg = redact_secrets(effective_msg, credential)
            safe_norm = redact_secrets(normalization, credential)
            usage = (
                token_usage(safe_body)
                if isinstance(safe_body, dict)
                else {
                    "input_tokens": None,
                    "output_tokens": None,
                    "cached_tokens": None,
                    "reasoning_tokens": None,
                    "total_tokens": None,
                }
            )
            svc_req_id = safe_headers.get("x-request-id") or (
                safe_body.get("id") if isinstance(safe_body, dict) else None
            )
            ret_model = safe_body.get("model") if isinstance(safe_body, dict) else None
            return TransportOutcome(
                status_code=status_code,
                headers=safe_headers,
                body=safe_body if isinstance(safe_body, dict) else None,
                message=safe_raw_msg,
                effective_message=safe_eff_msg,
                finish_reason=finish_reason,
                returned_model=ret_model if isinstance(ret_model, str) else None,
                service_request_id=svc_req_id if isinstance(svc_req_id, str) else None,
                usage=usage,
                error=error,
                uncertain=uncertain,
                retryable=retryable,
                retry_after=retry_after,
                normalization=safe_norm,
                transport=redact_secrets(diagnostics, credential),
                raw_bytes=raw_data,
            )

        timer.start()
        try:
            held = gate.acquire(timeout=max(0.0, deadline - time.monotonic()))
            if not held or expired.is_set():
                return _finish_outcome(error="upload_queue_expired")
            set_phase("connect")
            response = session.post(
                endpoint + "/chat/completions",
                data=wire_bytes,
                headers={
                    "Authorization": "Bearer " + credential,
                    "Content-Type": "application/json",
                },
                stream=True,
                allow_redirects=False,
                timeout=Timeout(
                    connect=runtime.connect_timeout, read=runtime.idle_timeout
                ),
            )
            status_code = response.status_code
            headers = {
                k.lower(): v
                for k, v in response.headers.items()
                if k.lower() in _RETAINED_HEADERS
            }
            set_phase("read")
            for chunk in response.iter_content(chunk_size=8192):
                if expired.is_set() or time.monotonic() >= deadline:
                    return _finish_outcome(error="completion_unknown", uncertain=True)
                remaining = max(
                    0, runtime.max_response_bytes - diagnostics["response_bytes"]
                )
                raw_writer.write(chunk[:remaining])
                diagnostics["response_bytes"] += len(chunk)
                if diagnostics["response_bytes"] > runtime.max_response_bytes:
                    diagnostics["raw_response_truncated"] = True
                    return _finish_outcome(error="response_limit", uncertain=True)
                if stream and status_code == 200 and parse_error is None:
                    try:
                        decoder.feed(chunk)
                    except (ValueError, TypeError, KeyError, AttributeError) as exc:
                        parse_error = exc
            diagnostics["response_body_complete"] = True
            if expired.is_set():
                return _finish_outcome(error="completion_unknown", uncertain=True)
            set_phase("decode")
            raw_writer.write(b"", final=True)
            spool.flush()
            spool.seek(0)
            if status_code != 200:
                try:
                    parsed_err = json.loads(
                        spool.read().decode("utf-8", errors="replace")
                    )
                    if isinstance(parsed_err, dict):
                        body = parsed_err
                except ValueError:
                    pass
                return _finish_outcome(
                    error="rate_limited" if status_code == 429 else "http_error",
                    uncertain=status_code >= 500 or status_code in {408, 499},
                    retryable=status_code == 429,
                    retry_after=parse_retry_after(headers.get("retry-after")),
                )
            if stream:
                if parse_error is None:
                    decoder.feed(b"", final=True)
                if parse_error is not None or merged.error:
                    return _finish_outcome(error="invalid_response")
                if not merged.done:
                    body = merged.result()
                    return _finish_outcome(error="stream_incomplete", uncertain=True)
                body = merged.result()
            else:
                decoded = strict_json(spool.read().decode("utf-8"))
                if not isinstance(decoded, dict):
                    return _finish_outcome(error="invalid_response")
                body = decoded

            set_phase("complete")
            raw_msg, eff_msg, finish, norm, parse_err = _parse_chat_body(
                body,
                expected_tool=expected_tool,
                response_policy=response_policy,
                transport_diag=diagnostics,
                stream=stream,
            )
            return _finish_outcome(
                error=parse_err,
                raw_msg=raw_msg,
                effective_msg=eff_msg,
                finish_reason=finish,
                normalization=norm,
            )
        except requests.RequestException as exc:
            diagnostics["exceptions"] = _exception_facts(exc)
            reason = getattr(exc.args[0], "reason", None) if exc.args else None
            known_unsent = (
                diagnostics["phase"] == "connect"
                and not diagnostics.get("request_started", False)
                and (
                    isinstance(exc, (requests.ConnectTimeout, requests.ReadTimeout))
                    or isinstance(reason, NewConnectionError)
                )
            )
            return _finish_outcome(
                error="connection_failed" if known_unsent else "completion_unknown",
                uncertain=not known_unsent,
                retryable=known_unsent,
            )
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
            diagnostics["exceptions"] = _exception_facts(exc)
            return _finish_outcome(error="invalid_response")
        finally:
            release_upload()
            timer.cancel()
            if response is not None:
                response.close()
            session.close()
            spool.close()
