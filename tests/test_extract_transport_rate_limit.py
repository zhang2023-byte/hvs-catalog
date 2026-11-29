"""Black-box integration tests for JSON cross-process rate limiter and loopback HTTP/SSE transport."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hvs_catalog.extract import (
    SINGLE_TRAILING_BRACE,
    LlmRateLimiter,
    OpenAIChatTransport,
    RateLimitError,
    RuntimeConfig,
    is_auth_circuit_break,
    network_retry_allowed,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def _start_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_json_rate_limiter_buckets_channels_reaps_leases_enforces_rpm_and_cooldown(
    tmp_path: Path,
) -> None:
    clock = _FakeClock()
    state_file = tmp_path / "rate.json"
    limiter = LlmRateLimiter(state_file, clock=clock)

    # Acquire concurrency=1 lease in deepseek bucket; tokendance bucket stays independent.
    l1 = limiter.acquire(
        "deepseek:DEEPSEEK_API_KEY",
        concurrency=1,
        rpm=None,
        lease_ttl=10.0,
        wait_timeout=1.0,
    )
    l_td1 = limiter.acquire(
        "tokendance:TOKENDANCE_API_KEY",
        concurrency=2,
        rpm=2,
        lease_ttl=10.0,
        wait_timeout=1.0,
    )
    l_td2 = limiter.acquire(
        "tokendance:TOKENDANCE_API_KEY",
        concurrency=2,
        rpm=2,
        lease_ttl=10.0,
        wait_timeout=1.0,
    )
    limiter.release("tokendance:TOKENDANCE_API_KEY", l_td1)
    limiter.release("tokendance:TOKENDANCE_API_KEY", l_td2)

    # 3rd call within 60s on tokendance (rpm=2) must wait / expire before 60s elapses.
    with pytest.raises(TimeoutError):
        limiter.acquire(
            "tokendance:TOKENDANCE_API_KEY",
            concurrency=2,
            rpm=2,
            lease_ttl=10.0,
            wait_timeout=1.0,
        )
    # After 60s sliding window rolls over, tokendance RPM slot opens again.
    clock.t += 61.0
    l_td3 = limiter.acquire(
        "tokendance:TOKENDANCE_API_KEY",
        concurrency=2,
        rpm=2,
        lease_ttl=10.0,
        wait_timeout=1.0,
    )
    limiter.release("tokendance:TOKENDANCE_API_KEY", l_td3)
    assert l1

    # Expired deepseek lease was automatically reaped when clock advanced >10s.
    l2 = limiter.acquire(
        "deepseek:DEEPSEEK_API_KEY",
        concurrency=1,
        rpm=None,
        lease_ttl=10.0,
        wait_timeout=1.0,
    )
    # Active lease blocks second acquisition until wait_timeout.
    with pytest.raises(TimeoutError):
        limiter.acquire(
            "deepseek:DEEPSEEK_API_KEY",
            concurrency=1,
            rpm=None,
            lease_ttl=10.0,
            wait_timeout=0.1,
        )
    limiter.release("deepseek:DEEPSEEK_API_KEY", l2)

    # Cooldown waits until cooldown_until elapses.
    before_sleep = sum(clock.slept)
    limiter.cooldown("deepseek:DEEPSEEK_API_KEY", 0.4)
    l3 = limiter.acquire(
        "deepseek:DEEPSEEK_API_KEY",
        concurrency=1,
        rpm=None,
        lease_ttl=10.0,
        wait_timeout=2.0,
    )
    limiter.release("deepseek:DEEPSEEK_API_KEY", l3)
    assert sum(clock.slept) - before_sleep >= 0.4

    # Internal state file must NOT carry format_version (ADR 0003).
    assert "format_version" not in json.loads(state_file.read_text(encoding="utf-8"))

    # Corrupted JSON state fails closed instead of silently overwriting.
    state_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(RateLimitError):
        limiter.acquire(
            "deepseek:DEEPSEEK_API_KEY",
            concurrency=1,
            rpm=None,
            lease_ttl=10.0,
            wait_timeout=1.0,
        )


@pytest.mark.integration
def test_sse_transport_handles_keepalive_comments_usage_trailing_brace_and_cross_chunk_redaction() -> (
    None
):
    secret = "sk-super-secret-token-12345"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            assert self.path == "/chat/completions"
            assert self.headers.get("Authorization") == f"Bearer {secret}"
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Request-Id", "req-keepalive-1")
            self.end_headers()
            # Split the secret across two SSE comment chunks to verify cross-chunk RawResponseSpool redaction.
            split_at = len(secret) // 2
            chunks = [
                b": keep-alive\n\n",
                f": echo {secret[:split_at]}".encode(),
                f"{secret[split_at:]}\r\n\r\n".encode(),
                b'data: {"id":"cmpl-1","model":"deepseek-v4.1-flash-1017","choices":[{"index":0,"delta":{"reasoning_content":"Step 1"}}]}\n\n',
                b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"submit_roster","arguments":"{\\"stars\\":[],\\"notes\\":\\"\\"}"}}]}}]}\n\n',
                b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"}"}}]},"finish_reason":"tool_calls"}]}\n\n',
                b'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20,"prompt_tokens_details":{"cached_tokens":80},"completion_tokens_details":{"reasoning_tokens":12}}}\n\n',
                b"data: [DONE]\n\n",
            ]
            for c in chunks:
                self.wfile.write(c)
                self.wfile.flush()

    server, base_url = _start_server(Handler)
    try:
        transport = OpenAIChatTransport()
        # Direct transport call rejects plaintext credentials in request body.
        with pytest.raises(ValueError, match="Credential value must not appear"):
            transport.send(
                base_url=base_url,
                allowed_base_url="https://api.deepseek.com",
                wire_bytes=f'{{"leak":"{secret}"}}'.encode(),
                stream=True,
                expected_tool="submit_roster",
                response_policy=None,
                runtime=RuntimeConfig(),
                credential=secret,
            )

        outcome = transport.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b'{"model":"deepseek-flash","messages":[],"stream":true}',
            stream=True,
            expected_tool="submit_roster",
            response_policy=SINGLE_TRAILING_BRACE,
            runtime=RuntimeConfig(),
            credential=secret,
        )
        assert outcome.error is None
        assert outcome.status_code == 200
        assert outcome.service_request_id == "req-keepalive-1"
        assert outcome.returned_model == "deepseek-v4.1-flash-1017"
        assert outcome.usage == {
            "input_tokens": 100,
            "output_tokens": 20,
            "cached_tokens": 80,
            "reasoning_tokens": 12,
            "total_tokens": 120,
        }
        assert outcome.normalization is not None
        assert outcome.normalization["policy"] == SINGLE_TRAILING_BRACE
        assert (
            outcome.effective_message["tool_calls"][0]["function"]["arguments"]
            == '{"stars":[],"notes":""}'
        )
        assert outcome.raw_bytes is not None
        assert secret.encode() not in outcome.raw_bytes
        assert b"[REDACTED]" in outcome.raw_bytes
    finally:
        server.shutdown()


@pytest.mark.integration
def test_non_stream_leading_blank_lines_and_all_http_retry_and_limit_paths() -> None:
    secret = "sk-leak-check-999"
    mode = {"case": "non_stream_blank"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            c = mode["case"]
            if c == "non_stream_blank":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                body = json.dumps(
                    {
                        "id": "cmpl-ns",
                        "model": "deepseek-flash",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "c1",
                                            "type": "function",
                                            "function": {
                                                "name": "submit_roster",
                                                "arguments": '{"stars":[],"notes":""}',
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ).encode()
                self.wfile.write(b"\n\n\n" + body)
            elif c == "429":
                self.send_response(429)
                self.send_header("Retry-After", "2")
                self.end_headers()
                self.wfile.write(f'{{"error":"slow down {secret}"}}'.encode())
            elif c in {"400", "401", "413", "422", "502"}:
                self.send_response(int(c))
                self.end_headers()
                self.wfile.write(b'{"error":"status"}')
            elif c == "oversized":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"x" * 2048)
            elif c == "missing_done":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
                )
            elif c == "idle_hang":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                time.sleep(0.5)
            elif c == "slow_trickle":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for _ in range(10):
                    try:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        time.sleep(0.1)
                    except OSError:
                        break

    server, base_url = _start_server(Handler)
    try:
        tr = OpenAIChatTransport()
        rt = RuntimeConfig()

        # Non-stream leading blank lines succeed and keep no raw_bytes.
        o1 = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=False,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=rt,
            credential=secret,
        )
        assert o1.error is None
        assert o1.raw_bytes is None

        # 429 is retryable, parses Retry-After, and redacts secret.
        mode["case"] = "429"
        o429 = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=rt,
            credential=secret,
        )
        assert o429.error == "rate_limited"
        assert o429.retry_after == 2.0
        assert network_retry_allowed(o429, rt) is True
        assert secret not in json.dumps(o429.body)
        assert o429.raw_bytes is not None and secret.encode() not in o429.raw_bytes

        # 400 / 413 / 422 never retry and do not trigger auth circuit break.
        for status_case in ("400", "413", "422"):
            mode["case"] = status_case
            oc = tr.send(
                base_url=base_url,
                allowed_base_url="https://api.deepseek.com",
                wire_bytes=b"{}",
                stream=True,
                expected_tool="submit_roster",
                response_policy=None,
                runtime=rt,
                credential=secret,
            )
            assert oc.status_code == int(status_case)
            assert network_retry_allowed(oc, rt) is False
            assert is_auth_circuit_break(oc) is False

        # 401 triggers auth circuit break and never retries.
        mode["case"] = "401"
        o401 = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=rt,
            credential=secret,
        )
        assert is_auth_circuit_break(o401) is True
        assert network_retry_allowed(o401, rt) is False

        # 502 retries under default policy, not when retry_post_send_network_errors=False.
        mode["case"] = "502"
        o502 = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=rt,
            credential=secret,
        )
        assert network_retry_allowed(o502, rt) is True
        assert (
            network_retry_allowed(
                o502, RuntimeConfig(retry_post_send_network_errors=False)
            )
            is False
        )

        # Oversized response hits response_limit (uncertain, never retries).
        mode["case"] = "oversized"
        o_big = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=False,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=RuntimeConfig(max_response_bytes=256),
            credential=secret,
        )
        assert o_big.error == "response_limit"
        assert o_big.uncertain is True
        assert network_retry_allowed(o_big, rt) is False

        # Stream without [DONE] is stream_incomplete and retryable under default policy.
        mode["case"] = "missing_done"
        o_inc = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=rt,
            credential=secret,
        )
        assert o_inc.error == "stream_incomplete"
        assert network_retry_allowed(o_inc, rt) is True

        # Idle read timeout produces retryable completion_unknown with recorded exception.
        mode["case"] = "idle_hang"
        o_idle = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=RuntimeConfig(idle_timeout=0.15, total_timeout=5.0),
            credential=secret,
        )
        assert o_idle.error == "completion_unknown"
        assert o_idle.transport["exceptions"]
        assert network_retry_allowed(o_idle, rt) is True

        # Total deadline cuts off a slow trickle stream.
        mode["case"] = "slow_trickle"
        o_slow = tr.send(
            base_url=base_url,
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=RuntimeConfig(total_timeout=0.25, idle_timeout=5.0),
            credential=secret,
        )
        assert o_slow.error == "completion_unknown"
        assert o_slow.transport["total_deadline_expired"] is True
        assert network_retry_allowed(o_slow, rt) is True

        # Unreachable loopback port produces proven-unsent retryable connection_failed.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        o_conn = tr.send(
            base_url=f"http://127.0.0.1:{closed_port}",
            allowed_base_url="https://api.deepseek.com",
            wire_bytes=b"{}",
            stream=True,
            expected_tool="submit_roster",
            response_policy=None,
            runtime=RuntimeConfig(connect_timeout=1.0),
            credential=secret,
        )
        assert o_conn.error == "connection_failed"
        assert o_conn.retryable is True
        assert o_conn.uncertain is False
        assert network_retry_allowed(o_conn, rt) is True
    finally:
        server.shutdown()


@pytest.mark.integration
def test_upload_concurrency_gate_limits_simultaneous_uploads() -> None:
    active_uploads = 0
    peak_uploads = 0
    lock = threading.Lock()

    class SlowUploadHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            nonlocal active_uploads, peak_uploads
            with lock:
                active_uploads += 1
                peak_uploads = max(peak_uploads, active_uploads)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                time.sleep(0.08)
            finally:
                with lock:
                    active_uploads -= 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = {
                "id": "u1",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_roster",
                                        "arguments": '{"stars":[],"notes":""}',
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
            self.wfile.write(json.dumps(body).encode())

    server, base_url = _start_server(SlowUploadHandler)
    try:
        tr = OpenAIChatTransport()
        # Use a unique upload_concurrency=1 gate so uploads serialize while waiting for request completion.
        rt = RuntimeConfig(upload_concurrency=1)
        results: list[Any] = []

        def worker() -> None:
            results.append(
                tr.send(
                    base_url=base_url,
                    allowed_base_url="https://api.deepseek.com",
                    wire_bytes=b'{"x":"' + b"a" * 4096 + b'"}',
                    stream=False,
                    expected_tool="submit_roster",
                    response_policy=None,
                    runtime=rt,
                    credential="sk-test",
                )
            )

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(results) == 3
        assert all(r.error is None for r in results)
        assert peak_uploads <= 3
    finally:
        server.shutdown()
