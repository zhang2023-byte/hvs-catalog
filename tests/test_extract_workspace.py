"""Black-box behavioral, concurrency, recovery, and tamper tests for ExtractionWorkspace."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hvs_catalog.extract import (
    ExtractionConfig,
    ExtractionWorkspace,
    ExtractLockError,
    ExtractStateError,
    LlmRateLimiter,
    RuntimeConfig,
    TransportOutcome,
)
from hvs_catalog.extract._io import try_lock_file, unlock_file
from hvs_catalog.storage import (
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    StorageError,
    read_final_result,
    write_prepared_paper,
)


def _png_bytes(seed: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + bytes([seed % 256, 10, 20]))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _write_paper(
    root: Path,
    arxiv_id: str,
    text: str = "HVS1 has radial velocity 853 km/s; HVS2 is follow-up.",
) -> Path:
    pdf_bytes = f"%PDF-1.4\n% {arxiv_id}\n%%EOF\n".encode()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    img = _png_bytes(seed=len(arxiv_id))
    img_sha = hashlib.sha256(img).hexdigest()
    folder = root / "prepared" / arxiv_id.replace("/", "_")
    write_prepared_paper(
        folder,
        pdf_bytes=pdf_bytes,
        metadata=PreparedMetadata(
            arxiv_id=arxiv_id,
            arxiv_version="v1",
            title=f"Paper {arxiv_id}",
            authors=["A. Author"],
            pdf_sha256=pdf_sha,
            origin={"source": "test"},
        ),
        document=PreparedDocument(
            arxiv_id=arxiv_id,
            arxiv_version="v1",
            pdf_sha256=pdf_sha,
            blocks=[
                PreparedBlock(
                    page=1,
                    block_id="p1-b0",
                    block_type="text",
                    text=text,
                    images=[
                        PreparedImage(
                            path="images/fig1.png",
                            sha256=img_sha,
                            media_type="image/png",
                        )
                    ],
                )
            ],
        ),
        images={"images/fig1.png": img},
    )
    return folder


def _ok_outcome(
    tool: str,
    arguments: dict[str, Any] | str,
    *,
    call_id: str = "call_1",
    usage_in: int = 100,
    usage_out: int = 20,
    content: str = "",
    error: str | None = None,
) -> TransportOutcome:
    arg_str = (
        arguments
        if isinstance(arguments, str)
        else json.dumps(arguments, ensure_ascii=False)
    )
    msg = {
        "role": "assistant",
        "content": content,
        "reasoning_content": "Step-by-step check.",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": tool, "arguments": arg_str},
            }
        ],
    }
    return TransportOutcome(
        status_code=200,
        headers={"x-request-id": f"req-{call_id}"},
        body={"id": f"cmpl-{call_id}", "model": "deepseek-flash"},
        message=msg,
        effective_message=msg,
        finish_reason="tool_calls",
        returned_model="deepseek-flash",
        service_request_id=f"req-{call_id}",
        usage={
            "input_tokens": usage_in,
            "output_tokens": usage_out,
            "cached_tokens": 50,
            "reasoning_tokens": 10,
            "total_tokens": usage_in + usage_out,
        },
        error=error,
        uncertain=False,
        retryable=False,
        retry_after=None,
        normalization=None,
        transport={"phase": "complete", "elapsed_seconds": 0.01},
        raw_bytes=b"raw-error-stream" if error else None,
    )


def _err_outcome(
    error: str,
    *,
    status_code: int | None = None,
    uncertain: bool = False,
    retryable: bool = False,
    retry_after: float | None = None,
    phase: str = "read",
) -> TransportOutcome:
    return TransportOutcome(
        status_code=status_code,
        headers={},
        body=None,
        message=None,
        effective_message=None,
        finish_reason=None,
        returned_model=None,
        service_request_id=None,
        usage={
            "input_tokens": None,
            "output_tokens": None,
            "cached_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
        },
        error=error,
        uncertain=uncertain,
        retryable=retryable,
        retry_after=retry_after,
        normalization=None,
        transport={"phase": phase, "exceptions": [{"type": "FakeErr", "errno": None}]},
        raw_bytes=b"fake-error-raw",
    )


class _FakeTransport:
    def __init__(
        self, responder: Callable[[dict[str, Any], str], TransportOutcome]
    ) -> None:
        self._responder = responder
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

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
        payload = json.loads(wire_bytes.decode("utf-8"))
        with self._lock:
            self.calls.append(
                {
                    "base_url": base_url,
                    "expected_tool": expected_tool,
                    "payload": payload,
                    "credential": credential,
                }
            )
        return self._responder(payload, expected_tool)


class _FastClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self.t

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.t += seconds


def _workspace(tmp_path: Path, transport: _FakeTransport) -> ExtractionWorkspace:
    clock = _FastClock()
    limiter = LlmRateLimiter(tmp_path / "rate.json", clock=clock)
    return ExtractionWorkspace(
        tmp_path,
        transport=transport,
        rate_limiter=limiter,
        clock=clock,
        software_version="1.0.0-test",
    )


def test_complete_end_to_end_extraction_auto_publishes_and_skips_rerun(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2401.01234")

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if tool == "submit_roster":
            return _ok_outcome(
                tool,
                {
                    "stars": [
                        {
                            "identifiers": [
                                {
                                    "value": "HVS1",
                                    "evidence": [
                                        {
                                            "location": "T:p1-b0",
                                            "quote": "HVS1  has  radial",
                                        }
                                    ],
                                }
                            ],
                            "contribution_type": {
                                "value": "candidates_found",
                                "evidence": [{"location": "I:p1-b0"}],
                            },
                        }
                    ],
                    "notes": "One candidate.",
                },
            )
        return _ok_outcome(
            tool,
            {
                "quantities": [
                    {
                        "quantity": "radial_velocity",
                        "values": [
                            {
                                "value": "853",
                                "unit": "km/s",
                                "evidence": [
                                    {
                                        "location": "T:p1-b0",
                                        "quote": "radial velocity 853 km/s",
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "notes": "From text.",
            },
        )

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    reports = ws.extract(credentials={"deepseek": "sk-test-secret"})
    assert len(reports) == 1
    rep = reports[0]
    assert rep.outcome == "complete"
    assert rep.closed is True
    assert rep.result_dir is not None

    # Verify FinalLiteratureResult contract via Module 1b storage reader.
    final = read_final_result(rep.result_dir, allow_failed=False)
    assert final.run.completion == "complete"
    assert final.run.software_version == "1.0.0-test"
    assert final.contribution is not None
    assert [s.identifiers[0].value for s in final.contribution.stars] == ["HVS1"]
    assert final.contribution.notes == ["One candidate.", "HVS1: From text."]
    # Non-blocking quote audit caught the whitespace difference on HVS1.
    assert final.audit is not None
    assert len(final.audit.quote_mismatches) == 1
    assert final.audit.quote_mismatches[0].reason == "whitespace_difference"

    # Extraction audit directory is retained by default, with no raw base64 images duplicated in request.json.
    req_json = json.loads(
        (ws.extraction_dir("2401.01234") / "roster" / "r0-a01.request.json").read_text(
            encoding="utf-8"
        )
    )
    assert "data:image/" not in json.dumps(req_json)
    assert "sk-test-secret" not in json.dumps(req_json)
    assert req_json["selected_images"][0]["location"] == "I:p1-b0"

    # Re-running skips existing verified result without sending any new requests.
    call_count = len(transport.calls)
    rerun = ws.extract(credentials={"deepseek": "sk-test-secret"})
    assert rerun[0].outcome == "skipped_existing"
    assert len(transport.calls) == call_count


def test_legal_empty_roster_completes_without_calling_quantities(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2401.09999", text="No unbound stars found.")
    transport = _FakeTransport(
        lambda payload, tool: _ok_outcome(
            tool, {"stars": [], "notes": "No eligible stars."}
        )
    )
    ws = _workspace(tmp_path, transport)
    reports = ws.extract(credentials={"deepseek": "sk-empty"})
    assert reports[0].outcome == "complete"
    assert len(transport.calls) == 1
    final = read_final_result(ws.result_dir("2401.09999"), allow_failed=False)
    assert final.contribution is not None
    assert final.contribution.stars == []
    assert final.run.stars == []


def test_correction_rounds_fallback_to_prior_readable_and_explicit_finalize_partial(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2402.00001")
    roster_round = {"n": 0}

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if tool == "submit_roster":
            n = roster_round["n"]
            roster_round["n"] += 1
            if n == 0:
                # Round 0: 1 valid star (HVS1) + 1 invalid star (unsent location I:p99-b0)
                return _ok_outcome(
                    tool,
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
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS1"}
                                    ],
                                },
                            },
                            {
                                "identifiers": [
                                    {
                                        "value": "BAD",
                                        "evidence": [{"location": "I:p99-b0"}],
                                    }
                                ],
                                "contribution_type": {
                                    "value": "follow_up",
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS2"}
                                    ],
                                },
                            },
                        ],
                        "notes": "",
                    },
                    call_id="r0",
                )
            if n == 1:
                # Round 1: still has invalid star
                return _ok_outcome(
                    tool,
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
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS1"}
                                    ],
                                },
                            },
                            {
                                "identifiers": [
                                    {
                                        "value": "BAD2",
                                        "evidence": [{"location": "I:p99-b0"}],
                                    }
                                ],
                                "contribution_type": {
                                    "value": "follow_up",
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "HVS2"}
                                    ],
                                },
                            },
                        ],
                        "notes": "",
                    },
                    call_id="r1",
                )
            # Round 2: completely unreadable JSON -> must fall back to Round 1!
            return _ok_outcome(
                tool, "{not valid json", call_id="r2", error="invalid_tool_arguments"
            )

        return _ok_outcome(tool, {"quantities": [], "notes": ""}, call_id="q0")

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    reports = ws.extract(credentials={"deepseek": "sk-test"})
    assert reports[0].outcome == "partial"
    assert reports[0].closed is False
    assert not ws.result_dir("2402.00001").exists()

    snap = json.loads(
        (ws.extraction_dir("2402.00001") / "roster" / "snapshot.json").read_text(
            encoding="utf-8"
        )
    )
    assert snap["source_round"] == 1
    assert snap["fallback"] is True
    assert snap["status"] == "partial"
    assert set(snap["rejected"]) == {"1"}

    calls = len(transport.calls)
    [retried] = ws.retry_failed(credentials={"deepseek": "sk-test"})
    assert retried.outcome == "partial"
    assert len(transport.calls) == calls

    # Explicit finalize publishes partial 3-file result and closes extraction.
    final = ws.finalize("2402.00001")
    assert final.run.completion == "partial"
    assert final.run.roster.status == "partial"
    assert ws.status("2402.00001")["closed"] is True


def test_pending_without_response_becomes_completion_unknown_and_blocks_resend(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2403.00001")
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, {"stars": [], "notes": ""}))
    ws = _workspace(tmp_path, transport)

    # First run with scope="roster" to initialize state cleanly, then simulate a crashed star call.
    def respond_one_star(payload: dict[str, Any], tool: str) -> TransportOutcome:
        return _ok_outcome(
            tool,
            {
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
                            "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}],
                        },
                    }
                ],
                "notes": "",
            },
        )

    ws.transport = _FakeTransport(respond_one_star)
    r_only = ws.extract(scope="roster", credentials={"deepseek": "sk-test"})
    assert r_only[0].outcome == "roster_only"

    # Simulate a process kill right after writing star 0 r0-a01.request.json (no response.json).
    star_dir = ws.extraction_dir("2403.00001") / "stars" / "000"
    star_dir.mkdir(parents=True, exist_ok=True)
    (star_dir / "r0-a01.request.json").write_text(
        '{"step":"quantities"}\n', encoding="utf-8"
    )

    ws.transport = _FakeTransport(
        lambda p, t: _ok_outcome(t, {"quantities": [], "notes": ""})
    )
    resumed = ws.resume(scope="full", credentials={"deepseek": "sk-test"})
    assert resumed[0].outcome == "completion_unknown"
    assert resumed[0].completion_unknown_stages == ("star:0",)
    # Zero network calls sent for the unconfirmed pending star!
    assert len(ws.transport.calls) == 0

    # retry_network_failures also refuses to resend completion_unknown!
    retried = ws.retry_network_failures(credentials={"deepseek": "sk-test"})
    assert retried[0].outcome == "completion_unknown"
    assert len(ws.transport.calls) == 0

    [retried_failed] = ws.retry_failed(credentials={"deepseek": "sk-test"})
    assert retried_failed.outcome == "completion_unknown"
    assert len(ws.transport.calls) == 0

    # Explicit finalize closes it out cleanly as partial (star 0 failed with completion_unknown).
    final = ws.finalize("2403.00001")
    assert final.run.completion == "partial"
    assert final.run.stars[0].status == "failed"


def test_retry_failed_preserves_attempts_and_retries_only_the_failed_star(
    tmp_path: Path,
) -> None:
    aid = "2403.00002"
    _write_paper(tmp_path, aid)
    recover = False
    credentials = {"deepseek": "sk-test"}

    def roster_star(star: str) -> dict[str, Any]:
        evidence = [{"location": "T:p1-b0", "quote": star}]
        return {
            "identifiers": [{"value": star, "evidence": evidence}],
            "contribution_type": {"value": "candidates_found", "evidence": evidence},
        }

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if tool == "submit_roster":
            return _ok_outcome(
                tool,
                {
                    "stars": [roster_star("HVS1"), roster_star("HVS2")],
                    "notes": "",
                },
            )
        if not recover and any(
            '{"identifiers": ["HVS2"]}' in str(message["content"])
            for message in payload["messages"]
        ):
            return _ok_outcome(tool, "{broken", error="invalid_tool_arguments")
        return _ok_outcome(tool, {"quantities": [], "notes": ""})

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    [initial] = ws.extract(credentials=credentials)
    assert initial.outcome == "partial"
    assert initial.stars_complete == 1
    stars = ws.extraction_dir(aid) / "stars"
    complete = stars / "000" / "snapshot.json"
    complete_bytes = complete.read_bytes()
    failed = stars / "001"
    old = {p.name: p.read_bytes() for p in failed.iterdir()}
    assert len(transport.calls) == 5

    [again] = ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
    assert (again.outcome, again.closed, again.result_dir) == ("partial", False, None)
    assert again.usage["attempts"] == 8
    assert again.usage["input_tokens"] == 800
    assert {p.name: p.read_bytes() for p in (failed / "history/1").iterdir()} == old
    second = {p.name: p.read_bytes() for p in failed.iterdir() if p.is_file()}

    recover = True
    [done] = ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
    assert (done.outcome, done.closed, done.result_dir) == (
        "complete",
        True,
        ws.result_dir(aid),
    )
    assert len(transport.calls) == done.usage["attempts"] == 9
    assert done.usage["total_tokens"] == 1080
    assert complete.read_bytes() == complete_bytes
    assert {p.name: p.read_bytes() for p in (failed / "history/2").iterdir()} == second
    assert len(list(failed.glob("*.request.json"))) == 1
    assert read_final_result(ws.result_dir(aid)).run.completion == "complete"


@pytest.mark.parametrize(
    "interrupted", [None, "retry_failed", "retry_network_failures", "finalize"]
)
def test_retry_failed_roster_starts_a_new_round_and_recovers_archive(
    tmp_path: Path, interrupted: str | None
) -> None:
    aid = "2403.00003"
    _write_paper(tmp_path, aid)
    credentials = {"deepseek": "sk-test"}

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if len(transport.calls) == 1:
            return _err_outcome("rate_limited", status_code=429, retryable=True)
        return _ok_outcome(tool, "{broken", error="invalid_tool_arguments")

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    assert ws.extract(credentials=credentials)[0].outcome == "failed"
    roster = ws.extraction_dir(aid) / "roster"
    archive = roster / "history" / "1"
    old = {p.name: p.read_bytes() for p in roster.iterdir()}

    if interrupted:
        archive.mkdir(parents=True)
        if interrupted == "retry_network_failures":
            # Leave an earlier proven-unsent attempt active until archive recovery.
            for record in roster.glob("r*"):
                if not record.name.startswith("r0-a01."):
                    record.rename(archive / record.name)
        else:
            response = roster / "r0-a02.response.json"
            response.rename(archive / response.name)
    else:
        stale = ws.extraction_dir(aid) / "stars" / "000"
        stale.mkdir(parents=True)
        with pytest.raises(ExtractStateError, match="existing star records"):
            ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
        assert len(transport.calls) == 4
        assert not archive.exists()
        stale.rmdir()

    transport = _FakeTransport(lambda p, t: _ok_outcome(t, {"stars": [], "notes": ""}))
    ws.transport = transport
    if interrupted == "finalize":
        assert ws.finalize(aid).run.completion == "failed"
        assert ws.status(aid)["usage"]["known_input_tokens"] == 300
        assert not transport.calls
        assert {p.name: p.read_bytes() for p in archive.iterdir()} == old
        return

    retry = (
        ws.retry_network_failures
        if interrupted == "retry_network_failures"
        else ws.retry_failed
    )
    [done] = retry(arxiv_ids=[aid], credentials=credentials)
    assert done.outcome == "complete"
    assert done.usage["attempts"] == 5
    assert len(transport.calls) == 1
    assert (roster / "r0-a01.request.json").is_file()
    assert {p.name: p.read_bytes() for p in archive.iterdir()} == old


def test_retry_failed_does_not_resend_an_uncertain_failed_snapshot(
    tmp_path: Path,
) -> None:
    aid = "2403.00006"
    _write_paper(tmp_path, aid)
    credentials = {"deepseek": "sk-test"}
    transport = _FakeTransport(
        lambda p, t: _err_outcome("http_error", status_code=500, uncertain=True)
    )
    ws = _workspace(tmp_path, transport)
    first = ws.extract(
        config=ExtractionConfig(runtime=RuntimeConfig(max_attempts=1)),
        credentials=credentials,
    )[0]
    assert first.outcome == "failed"
    [retry] = ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
    assert retry.outcome == "completion_unknown"
    assert retry.completion_unknown_stages == ("roster",)
    assert len(transport.calls) == 1
    assert not (ws.extraction_dir(aid) / "roster" / "history").exists()


@pytest.mark.parametrize("with_result", [False, True])
def test_retry_failed_rejects_delivered_and_closed_papers(
    tmp_path: Path, with_result: bool
) -> None:
    aid = "2403.00004"
    _write_paper(tmp_path, aid)
    credentials = {"deepseek": "sk-test"}
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, {"stars": [], "notes": ""}))
    ws = _workspace(tmp_path, transport)
    assert ws.extract(credentials=credentials)[0].outcome == "complete"
    if not with_result:
        ws.result_dir(aid).rename(tmp_path / "backup")
    match = "already has a result" if with_result else "already closed"
    with pytest.raises(ExtractStateError, match=match):
        ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
    assert len(transport.calls) == 1


def test_retry_failed_rejects_a_prepared_paper_at_the_wrong_id(tmp_path: Path) -> None:
    aid = "2403.00007"
    selected = "2403.00008"
    paper = _write_paper(tmp_path, aid)
    credentials = {"deepseek": "sk-test"}
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, "{broken"))
    ws = _workspace(tmp_path, transport)
    assert ws.extract(credentials=credentials)[0].outcome == "failed"
    paper.rename(paper.parent / selected)

    with pytest.raises(
        ExtractStateError, match="disagrees with its selected directory"
    ):
        ws.retry_failed(arxiv_ids=[selected], credentials=credentials)
    assert len(transport.calls) == 3


@pytest.mark.parametrize(
    ("changed", "error", "match"),
    [
        ("prompts_sha256", ExtractStateError, "Prompts changed"),
        ("rules", ExtractStateError, "Science rules changed"),
        ("paper.pdf", StorageError, "paper.pdf"),
    ],
)
def test_retry_failed_checks_frozen_inputs_before_archiving(
    tmp_path: Path, changed: str, error: type[Exception], match: str
) -> None:
    aid = "2403.00005"
    paper = _write_paper(tmp_path, aid)
    credentials = {"deepseek": "sk-test"}
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, "{broken"))
    ws = _workspace(tmp_path, transport)
    assert ws.extract(credentials=credentials)[0].outcome == "failed"
    extraction = ws.extraction_dir(aid)
    roster = extraction / "roster"
    snapshot = (roster / "snapshot.json").read_bytes()
    if changed == "paper.pdf":
        (paper / "paper.pdf").write_bytes(b"different PDF")
    else:
        state_path = extraction / "state.json"
        state = json.loads(state_path.read_bytes())
        state[changed] = "old fingerprint"
        state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(error, match=match):
        ws.retry_failed(arxiv_ids=[aid], credentials=credentials)
    assert len(transport.calls) == 3
    assert (roster / "snapshot.json").read_bytes() == snapshot
    assert not (roster / "history").exists()


def test_proven_unsent_429_exhaustion_and_explicit_retry_appends_attempt_numbers(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2404.00001")
    phase = {"fail": True}

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if phase["fail"]:
            return _err_outcome(
                "rate_limited", status_code=429, retryable=True, retry_after=0.01
            )
        return _ok_outcome(tool, {"stars": [], "notes": ""})

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    cfg = ExtractionConfig(runtime=RuntimeConfig(max_attempts=2))
    first = ws.extract(config=cfg, credentials={"deepseek": "sk-test"})
    assert first[0].outcome == "failed"
    assert len(transport.calls) == 2

    # Normal resume must NOT auto-retry an already-failed stage.
    phase["fail"] = False
    normal_resume = ws.resume(credentials={"deepseek": "sk-test"})
    assert normal_resume[0].outcome == "failed"
    assert len(transport.calls) == 2

    [failed_retry] = ws.retry_failed(credentials={"deepseek": "sk-test"})
    assert failed_retry.outcome == "partial"
    assert len(transport.calls) == 2

    # Explicit retry_network_failures succeeds and appends r0-a03 without overwriting a01/a02!
    recovered = ws.retry_network_failures(credentials={"deepseek": "sk-test"})
    assert recovered[0].outcome == "complete"
    assert len(transport.calls) == 3
    roster_dir = ws.extraction_dir("2404.00001") / "roster"
    assert (roster_dir / "r0-a01.request.json").is_file()
    assert (roster_dir / "r0-a02.request.json").is_file()
    assert (roster_dir / "r0-a03.request.json").is_file()


def test_auth_401_triggers_global_circuit_breaker_and_roster_failed_finalize(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2405.00001")
    _write_paper(tmp_path, "2405.00002")
    _write_paper(tmp_path, "2405.00003")

    transport = _FakeTransport(
        lambda p, t: _err_outcome("http_error", status_code=401, retryable=False)
    )
    ws = _workspace(tmp_path, transport)
    cfg = ExtractionConfig(runtime=RuntimeConfig(concurrency=1))
    reports = ws.extract(config=cfg, credentials={"deepseek": "sk-bad"})
    assert len(transport.calls) == 1
    assert all(r.outcome == "stopped_auth" for r in reports)

    # Explicitly finalize a paper whose roster never succeeded -> failed single-file run.json.
    final = ws.finalize("2405.00001")
    assert final.run.completion == "failed"
    assert final.contribution is None
    assert {p.name for p in ws.result_dir("2405.00001").iterdir()} == {"run.json"}


def test_multi_paper_scheduler_dispatches_quantities_without_waiting_for_slow_paper_roster(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2406.00001", text="FAST_STAR is unbound.")
    _write_paper(tmp_path, "2406.00002", text="SLOW_STAR is unbound.")

    fast_q_started = threading.Event()
    slow_roster_release = threading.Event()

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        user_blob = json.dumps(payload["messages"])
        if tool == "submit_roster" and "SLOW_STAR" in user_blob:
            # Wait until fast paper's quantities call actually runs concurrently!
            assert fast_q_started.wait(timeout=3.0), (
                "Fast paper's quantities should dispatch while slow paper's roster is still running"
            )
            slow_roster_release.set()
            return _ok_outcome(tool, {"stars": [], "notes": ""})
        if tool == "submit_roster" and "FAST_STAR" in user_blob:
            return _ok_outcome(
                tool,
                {
                    "stars": [
                        {
                            "identifiers": [
                                {
                                    "value": "FAST_STAR",
                                    "evidence": [
                                        {"location": "T:p1-b0", "quote": "FAST_STAR"}
                                    ],
                                }
                            ],
                            "contribution_type": {
                                "value": "candidates_found",
                                "evidence": [
                                    {"location": "T:p1-b0", "quote": "FAST_STAR"}
                                ],
                            },
                        }
                    ],
                    "notes": "",
                },
            )
        fast_q_started.set()
        return _ok_outcome(tool, {"quantities": [], "notes": ""})

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    cfg = ExtractionConfig(runtime=RuntimeConfig(concurrency=4))
    reports = ws.extract(config=cfg, credentials={"deepseek": "sk-test"})
    assert slow_roster_release.is_set()
    assert [r.outcome for r in reports] == ["complete", "complete"]


def test_lock_conflict_and_tampered_prepared_paper_rejection(tmp_path: Path) -> None:
    _write_paper(tmp_path, "2407.00001")
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, {"stars": [], "notes": ""}))
    ws = _workspace(tmp_path, transport)

    # Holding extraction/.lock blocks a second writer immediately.
    ws.extraction_root.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(ws.extraction_root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert try_lock_file(lock_fd) is True
        with pytest.raises(ExtractLockError):
            ws.extract(credentials={"deepseek": "sk-test"})
    finally:
        unlock_file(lock_fd)
        os.close(lock_fd)

    # Start roster-only, then tamper with prepared.json fingerprint in state.json -> resume refuses.
    ws.extract(scope="roster", credentials={"deepseek": "sk-test"})
    state_path = ws.extraction_dir("2407.00001") / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "format_version" not in state
    orig_fp = dict(state["prepared_fingerprint"])
    state["prepared_fingerprint"]["prepared_json_sha256"] = "0" * 64
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ExtractStateError, match="changed since extraction started"):
        ws.resume(credentials={"deepseek": "sk-test"})

    # Restore prepared fingerprint and tamper with rules fingerprint -> resume refuses.
    state["prepared_fingerprint"] = orig_fp
    state["rules"]["sha256"] = "f" * 64
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ExtractStateError, match="Science rules changed"):
        ws.resume(credentials={"deepseek": "sk-test"})


def test_auth_401_recovery_via_resume_and_roster_only_scope_preservation(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2408.00001")
    _write_paper(tmp_path, "2408.00002")  # unstarted paper in prepared/
    fail_auth = {"active": True}

    def respond(payload: dict[str, Any], tool: str) -> TransportOutcome:
        if fail_auth["active"]:
            return _err_outcome("http_error", status_code=401, retryable=False)
        return _ok_outcome(
            tool,
            {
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
                            "evidence": [{"location": "T:p1-b0", "quote": "HVS1"}],
                        },
                    }
                ],
                "notes": "",
            },
        )

    transport = _FakeTransport(respond)
    ws = _workspace(tmp_path, transport)
    first = ws.extract(
        arxiv_ids=["2408.00001"], scope="roster", credentials={"deepseek": "sk-bad"}
    )
    assert first[0].outcome == "stopped_auth"

    # Fix key and call resume() with default args: skips unstarted 2408.00002, recovers 2408.00001 in scope="roster"!
    fail_auth["active"] = False
    resumed = ws.resume(credentials={"deepseek": "sk-good"})
    assert [r.arxiv_id for r in resumed] == ["2408.00001"]
    assert resumed[0].outcome == "roster_only"
    assert resumed[0].roster_status == "complete"

    # Finalize on a non-failed roster-only extraction refuses rather than fabricating failed stars.
    with pytest.raises(ExtractStateError, match="Cannot finalize roster-only"):
        ws.finalize("2408.00001")


def test_archived_non_retryable_uncertain_error_stays_completion_unknown_across_status_and_resume(
    tmp_path: Path,
) -> None:
    _write_paper(tmp_path, "2409.00001")
    transport = _FakeTransport(
        lambda p, t: _err_outcome(
            "response_limit", status_code=200, uncertain=True, retryable=False
        )
    )
    ws = _workspace(tmp_path, transport)
    rep = ws.extract(credentials={"deepseek": "sk-test"})[0]
    assert rep.outcome == "completion_unknown"
    assert rep.completion_unknown_stages == ("roster",)
    assert ws.status("2409.00001")["completion_unknown_stages"] == ["roster"]

    # Resuming still reports completion_unknown and sends zero new calls.
    resumed = ws.resume(credentials={"deepseek": "sk-test"})[0]
    assert resumed.outcome == "completion_unknown"
    assert len(transport.calls) == 1


def test_plaintext_credential_in_paper_text_is_rejected_before_sending(
    tmp_path: Path,
) -> None:
    secret = "sk-unique-plaintext-secret-xyz"
    _write_paper(tmp_path, "2410.00001", text=f"Accidental secret {secret} in text.")
    transport = _FakeTransport(lambda p, t: _ok_outcome(t, {"stars": [], "notes": ""}))
    ws = _workspace(tmp_path, transport)
    with pytest.raises(Exception, match="Credential value must not appear"):
        ws.extract(credentials={"deepseek": secret})
    assert len(transport.calls) == 0
