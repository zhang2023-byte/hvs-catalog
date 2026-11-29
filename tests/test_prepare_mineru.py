"""Black-box tests for MinerU v4 ZIP mapping, offline packaging, and cloud batching."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter

from hvs_catalog.prepare.mineru import (
    MAX_MINERU_OUTPUT_BYTES,
    MINERU_API_URL,
    MinerUClient,
    MinerUConfig,
    MinerUError,
    MinerUHttpResponse,
    MinerUUnknownBatchError,
    parse_mineru_zip,
    prepare_from_mineru_zip,
    resolve_mineru_token,
)
from hvs_catalog.storage import PreparedMetadata, read_prepared_paper

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png-content"
JPEG_BYTES = b"\xff\xd8\xff\xe0fake-jpeg-content"


def _make_pdf(pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_mineru_zip(
    layout: dict[str, Any],
    *,
    markdown: str = "# Title\n\nBody text.\n",
    images: dict[str, bytes] | None = None,
    layout_name: str = "layout.json",
    extra_members: dict[str, bytes] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(layout_name, json.dumps(layout))
        zf.writestr("full.md", markdown)
        for name, data in (images or {}).items():
            zf.writestr(name, data)
        for name, data in (extra_members or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _sample_layout() -> dict[str, Any]:
    return {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [600, 800],
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [10, 10, 500, 100],
                        "lines": [
                            {
                                "spans": [
                                    {"content": "HVS1 has v_GRF = 700 km/s."},
                                ]
                            }
                        ],
                    },
                    {
                        "type": "image",
                        "bbox": [10, 120, 500, 400],
                        "blocks": [
                            {
                                "type": "image_body",
                                "bbox": [10, 120, 500, 350],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "content": "AI GENERATED DESCRIPTION MUST BE DROPPED",
                                                "image_path": "images/fig1.png",
                                            }
                                        ]
                                    }
                                ],
                            },
                            {
                                "type": "image_caption",
                                "bbox": [10, 360, 500, 395],
                                "lines": [
                                    {
                                        "spans": [
                                            {"content": "Figure 1: Velocity histogram."}
                                        ]
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "type": "table",
                        "bbox": [10, 420, 500, 700],
                        "blocks": [
                            {
                                "type": "table_caption",
                                "bbox": [10, 420, 500, 450],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "content": "Table 1: Candidate parameters."
                                            }
                                        ]
                                    }
                                ],
                            },
                            {
                                "type": "table_body",
                                "bbox": [10, 460, 500, 700],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "html": "<table><tr><td>HVS1</td><td>700</td></tr></table>",
                                                "image_path": "images/tab1.jpg",
                                            }
                                        ]
                                    }
                                ],
                            },
                        ],
                    },
                ],
            },
            {
                "page_idx": 1,
                "page_size": [600, 800],
                "para_blocks": [],
            },
        ]
    }


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.current = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.current

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds


class FakeMinerUHttp:
    """In-memory fake HTTP adapter implementing MinerU v4 batch endpoints."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.batches: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, bytes] = {}
        self.zip_payloads: dict[str, bytes] = {}
        self.create_responses: list[Any] = []
        self.put_failures: dict[str, Exception] = {}
        self.poll_states: dict[str, list[dict[str, dict[str, Any]]]] = {}
        self._batch_seq = 0

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        data: bytes | None = None,
        timeout: tuple[float, float] | float = (30, 120),
        max_bytes: int = MAX_MINERU_OUTPUT_BYTES,
    ) -> MinerUHttpResponse:
        self.calls.append((method, url))
        if method == "POST" and url.endswith("/file-urls/batch"):
            if self.create_responses:
                nxt = self.create_responses.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                if isinstance(nxt, MinerUHttpResponse):
                    return nxt
            self._batch_seq += 1
            batch_id = f"batch-{self._batch_seq}"
            files = json_body["files"]
            urls = [
                f"https://upload.mineru.test/{batch_id}/{f['data_id']}" for f in files
            ]
            self.batches[batch_id] = {
                "files": files,
                "urls": urls,
                "uploaded": set(),
            }
            payload = {"code": 0, "data": {"batch_id": batch_id, "file_urls": urls}}
            return MinerUHttpResponse(200, json.dumps(payload).encode("utf-8"))

        if method == "PUT" and url.startswith("https://upload.mineru.test/"):
            if url in self.put_failures:
                raise self.put_failures.pop(url)
            parts = url.removeprefix("https://upload.mineru.test/").split("/", 1)
            batch_id, data_id = parts[0], parts[1]
            self.uploads[data_id] = data or b""
            self.batches[batch_id]["uploaded"].add(data_id)
            return MinerUHttpResponse(200, b"")

        if method == "GET" and "/extract-results/batch/" in url:
            batch_id = url.rsplit("/extract-results/batch/", 1)[1]
            if self.poll_states.get(batch_id):
                override = self.poll_states[batch_id].pop(0)
                rows = [
                    {"data_id": f["data_id"], **override[f["data_id"]]}
                    for f in self.batches[batch_id]["files"]
                ]
            else:
                rows = []
                for f in self.batches[batch_id]["files"]:
                    did = f["data_id"]
                    if did in self.batches[batch_id]["uploaded"]:
                        rows.append(
                            {
                                "data_id": did,
                                "state": "done",
                                "full_zip_url": f"https://dl.mineru.test/{did}.zip",
                            }
                        )
                    else:
                        rows.append({"data_id": did, "state": "waiting-file"})
            return MinerUHttpResponse(
                200,
                json.dumps({"code": 0, "data": {"extract_result": rows}}).encode(
                    "utf-8"
                ),
            )

        if method == "GET" and url.startswith("https://dl.mineru.test/"):
            did = url.removeprefix("https://dl.mineru.test/").removesuffix(".zip")
            return MinerUHttpResponse(200, self.zip_payloads[did])

        raise AssertionError(f"Unexpected request: {method} {url}")


# --- ZIP mapping & offline prepare tests ---


def test_parse_mineru_zip_drops_ai_descriptions_preserves_captions_tables_and_images():
    raw_zip = _make_mineru_zip(
        _sample_layout(),
        markdown="# Paper\n\n![missing](images/missing.png)\n",
        images={"images/fig1.png": PNG_BYTES, "images/tab1.jpg": JPEG_BYTES},
    )
    mapped = parse_mineru_zip(raw_zip, page_count=2)

    assert len(mapped.blocks) == 3
    assert mapped.blocks[0].block_id == "p1-b0"
    assert mapped.blocks[0].text == "HVS1 has v_GRF = 700 km/s."

    # AI-generated image_body description must be dropped; author caption & image kept
    fig_block = mapped.blocks[1]
    assert fig_block.block_id == "p1-b1"
    assert "AI GENERATED" not in fig_block.text
    assert fig_block.text == "Figure 1: Velocity histogram."
    assert len(fig_block.images) == 1
    assert fig_block.images[0].path == "images/fig1.png"
    assert fig_block.images[0].media_type == "image/png"

    # Table keeps caption, HTML, and image
    tab_block = mapped.blocks[2]
    assert tab_block.block_id == "p1-b2"
    assert "Table 1: Candidate parameters." in tab_block.text
    assert "<table><tr><td>HVS1</td><td>700</td></tr></table>" in tab_block.text
    assert tab_block.images[0].path == "images/tab1.jpg"
    assert tab_block.images[0].media_type == "image/jpeg"

    # Non-blocking preparation issues collected for empty page 2 & missing markdown image
    assert any("page 2" in issue for issue in mapped.preparation_issues)
    assert any("missing.png" in issue for issue in mapped.preparation_issues)


def test_parse_mineru_zip_rejects_traversal_bad_images_and_invalid_pages():
    bad_zip = _make_mineru_zip(
        _sample_layout(),
        extra_members={"../escape.txt": b"boom"},
    )
    with pytest.raises(MinerUError, match="member names"):
        parse_mineru_zip(bad_zip, page_count=2)

    bad_img_zip = _make_mineru_zip(
        _sample_layout(),
        images={"images/fig1.png": b"not-an-image", "images/tab1.jpg": JPEG_BYTES},
    )
    with pytest.raises(MinerUError, match="Unsupported image"):
        parse_mineru_zip(bad_img_zip, page_count=2)

    # Page out of bounds (page 2 in layout, but PDF only has 1 page)
    good_zip = _make_mineru_zip(
        _sample_layout(),
        images={"images/fig1.png": PNG_BYTES, "images/tab1.jpg": JPEG_BYTES},
    )
    with pytest.raises(MinerUError, match="page"):
        parse_mineru_zip(good_zip, page_count=1)


def test_prepare_from_mineru_zip_writes_verified_prepared_paper(tmp_path: Path):
    pdf_bytes = _make_pdf(pages=2)
    raw_zip = _make_mineru_zip(
        _sample_layout(),
        images={"images/fig1.png": PNG_BYTES, "images/tab1.jpg": JPEG_BYTES},
    )
    meta = PreparedMetadata(
        arxiv_id="2401.12345",
        arxiv_version="v1",
        title="Test HVS Paper",
        authors=["A. Author"],
        pdf_sha256=hashlib.sha256(pdf_bytes).hexdigest(),
        origin={"kind": "local_import", "provenance": "manual"},
    )
    out_dir = tmp_path / "prepared" / "2401.12345"
    loaded = prepare_from_mineru_zip(
        out_dir,
        pdf_bytes=pdf_bytes,
        mineru_zip=raw_zip,
        metadata=meta,
        parser_info=MinerUConfig().as_record(),
    )
    reloaded = read_prepared_paper(out_dir)
    assert reloaded == loaded
    assert reloaded.has_mineru_zip is True
    assert reloaded.document.parser["model_version"] == "vlm"
    assert any("page 2" in i for i in reloaded.document.preparation_issues)


# --- Token resolution & cloud batch client tests ---


def test_resolve_mineru_token_precedence_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    monkeypatch.delenv("MINERU_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('export MINERU_TOKEN="from-env-file"\n', encoding="utf-8")
    assert resolve_mineru_token(env_file=env_file) == "from-env-file"

    monkeypatch.setenv("MINERU_TOKEN", "from-process-env")
    assert resolve_mineru_token(env_file=env_file) == "from-process-env"
    assert (
        resolve_mineru_token(token="explicit-token", env_file=env_file)
        == "explicit-token"
    )

    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    with pytest.raises(MinerUError):
        resolve_mineru_token()


def test_mineru_cloud_client_batches_two_phase_429_unknown_creation_and_resume(
    tmp_path: Path,
):
    assert MINERU_API_URL == "https://mineru.net/api/v4"
    state_dir = tmp_path / "mineru"
    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    pdf_bytes = _make_pdf(pages=2)
    pdf_a.write_bytes(pdf_bytes)
    pdf_b.write_bytes(pdf_bytes)  # identical bytes to test unique data_id

    raw_zip = _make_mineru_zip(
        _sample_layout(),
        images={"images/fig1.png": PNG_BYTES, "images/tab1.jpg": JPEG_BYTES},
    )
    digest = hashlib.sha256(pdf_bytes).hexdigest()

    # 1. HTTP 429 on creation retries once after 60s and succeeds
    http = FakeMinerUHttp()
    http.create_responses = [MinerUHttpResponse(429, b"rate limited")]
    http.zip_payloads = {f"{digest}-0": raw_zip, f"{digest}-1": raw_zip}
    clock = FakeClock()
    client = MinerUClient(
        state_dir,
        token="secret-token-xyz",
        http=http,
        clock=clock,
    )
    results = client.parse_batch([(pdf_a, 2), (pdf_b, 2)])
    assert clock.sleeps == [60.0]
    assert not isinstance(results[pdf_a.resolve()], Exception)
    assert not isinstance(results[pdf_b.resolve()], Exception)

    # 2. Unknown batch creation (network crash during POST) MUST fail closed & print state path
    state_dir_2 = tmp_path / "mineru_unknown"
    http2 = FakeMinerUHttp()
    http2.create_responses = [MinerUError("network dropped mid-POST")]
    client2 = MinerUClient(
        state_dir_2, token="secret-token-xyz", http=http2, clock=FakeClock()
    )
    res1 = client2.parse_batch([(pdf_a, 2)])
    assert isinstance(res1[pdf_a.resolve()], MinerUError)

    # Re-running MUST NOT call POST again; must raise MinerUUnknownBatchError naming the state file
    http2_retry = FakeMinerUHttp()
    client2_retry = MinerUClient(
        state_dir_2, token="secret-token-xyz", http=http2_retry, clock=FakeClock()
    )
    res2 = client2_retry.parse_batch([(pdf_a, 2)])
    err = res2[pdf_a.resolve()]
    assert isinstance(err, MinerUUnknownBatchError)
    assert str(state_dir_2) in str(err)
    assert "secret-token-xyz" not in str(err)
    assert http2_retry.calls == []

    # 3. Polling timeout preserves batch_id; resuming polls the SAME batch_id without re-creating
    state_dir_3 = tmp_path / "mineru_timeout"
    http3 = FakeMinerUHttp()
    http3.zip_payloads = {f"{digest}-0": raw_zip}
    http3.poll_states["batch-1"] = [
        {f"{digest}-0": {"state": "running"}},
        {f"{digest}-0": {"state": "running"}},
    ]
    client3 = MinerUClient(
        state_dir_3,
        token="secret-token-xyz",
        http=http3,
        clock=FakeClock(),
        poll_interval=5.0,
        timeout_seconds=6.0,
    )
    timeout_res = client3.parse_batch([(pdf_a, 2)])
    assert isinstance(timeout_res[pdf_a.resolve()], MinerUError)
    assert "timed out" in str(timeout_res[pdf_a.resolve()])

    # Resume: no new POST or PUT; immediately polls batch-1 and downloads ZIP
    http3.calls.clear()
    resumed = client3.parse_batch([(pdf_a, 2)])
    assert not isinstance(resumed[pdf_a.resolve()], Exception)
    methods = [m for m, _ in http3.calls]
    assert "POST" not in methods
    assert "PUT" not in methods
    assert methods == ["GET", "GET"]


def test_mineru_enforces_https_second_429_clears_state_put_resume_and_zip_isolation(
    tmp_path: Path,
):
    # 1. HTTPS enforcement on config, upload_urls, and full_zip_url
    with pytest.raises(MinerUError, match="HTTPS"):
        MinerUConfig(api_url="http://mineru.net/api/v4")

    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    bytes_a = _make_pdf(pages=1)
    bytes_b = _make_pdf(pages=2)
    pdf_a.write_bytes(bytes_a)
    pdf_b.write_bytes(bytes_b)
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    sha_b = hashlib.sha256(bytes_b).hexdigest()

    # 2. Second consecutive 429 clears creation_started so next run can re-group
    state_429 = tmp_path / "m_429"
    http_429 = FakeMinerUHttp()
    http_429.create_responses = [
        MinerUHttpResponse(429, b"rate limit 1"),
        MinerUHttpResponse(429, b"rate limit 2"),
    ]
    clk = FakeClock()
    client_429 = MinerUClient(state_429, token="tok", http=http_429, clock=clk)
    res_429 = client_429.parse_batch([(pdf_a, 1)])
    assert isinstance(res_429[pdf_a.resolve()], MinerUError)
    assert list(state_429.glob("*.json")) == []

    # 3. Failed PUT checks remote waiting-file on resume; if server already received it, NO re-PUT
    state_put = tmp_path / "m_put"
    http_put = FakeMinerUHttp()
    good_zip_1p = _make_mineru_zip(
        {
            "pdf_info": [
                {
                    "page_idx": 0,
                    "page_size": [600, 800],
                    "para_blocks": [
                        {
                            "type": "text",
                            "bbox": [10, 10, 500, 100],
                            "lines": [{"spans": [{"content": "Valid text"}]}],
                        }
                    ],
                }
            ]
        }
    )
    http_put.zip_payloads = {f"{sha_a}-0": good_zip_1p}
    signed_url = f"https://upload.mineru.test/batch-1/{sha_a}-0"
    http_put.put_failures[signed_url] = MinerUError(
        "MinerU HTTP request failed (PUT, ConnectionError)."
    )
    client_put = MinerUClient(state_put, token="tok", http=http_put, clock=FakeClock())
    first = client_put.parse_batch([(pdf_a, 1)])
    assert isinstance(first[pdf_a.resolve()], MinerUError)
    assert signed_url not in str(first[pdf_a.resolve()])

    # Simulate server actually received the PUT before disconnect -> transitions to done
    http_put.batches["batch-1"]["uploaded"].add(f"{sha_a}-0")
    http_put.calls.clear()
    resumed = client_put.parse_batch([(pdf_a, 1)])
    assert not isinstance(resumed[pdf_a.resolve()], Exception)
    assert all(m != "PUT" for m, _ in http_put.calls)

    # 4. Malformed layout JSON (missing page_size) isolates bad paper from sibling paper
    state_iso = tmp_path / "m_iso"
    http_iso = FakeMinerUHttp()
    bad_layout_zip = _make_mineru_zip({"pdf_info": [{"page_idx": 0}]})
    http_iso.zip_payloads = {
        f"{sha_a}-0": bad_layout_zip,
        f"{sha_b}-1": _make_mineru_zip(
            _sample_layout(),
            images={"images/fig1.png": PNG_BYTES, "images/tab1.jpg": JPEG_BYTES},
        ),
    }
    client_iso = MinerUClient(state_iso, token="tok", http=http_iso, clock=FakeClock())
    iso_res = client_iso.parse_batch([(pdf_a, 1), (pdf_b, 2)])
    assert isinstance(iso_res[pdf_a.resolve()], MinerUError)
    assert not isinstance(iso_res[pdf_b.resolve()], Exception)


def test_mineru_batches_over_50_two_phase_and_unconfirmed_upload_waiting_file_resume(
    tmp_path: Path,
):
    pdf_bytes = _make_pdf(1)
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    layout = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [100, 100],
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [0, 0, 100, 100],
                        "lines": [{"spans": [{"content": "OK"}]}],
                    }
                ],
            }
        ]
    }
    ok_zip = _make_mineru_zip(layout, markdown="OK\n")

    events: list[str] = []

    class PhaseTrackingHttp:
        def __init__(self) -> None:
            self.seq = 0
            self.batches: dict[str, list[dict]] = {}

        def request(
            self,
            method,
            url,
            *,
            headers=None,
            json_body=None,
            data=None,
            timeout=None,
            max_bytes=0,
        ):
            if method == "POST" and url.endswith("/file-urls/batch"):
                self.seq += 1
                bid = f"b{self.seq}"
                events.append(f"POST:{bid}:{len(json_body['files'])}")
                self.batches[bid] = json_body["files"]
                urls = [f"https://up/{bid}/{f['data_id']}" for f in json_body["files"]]
                return MinerUHttpResponse(
                    200,
                    json.dumps(
                        {"code": 0, "data": {"batch_id": bid, "file_urls": urls}}
                    ).encode(),
                )
            if method == "PUT":
                events.append("PUT")
                return MinerUHttpResponse(200, b"")
            if method == "GET" and "/extract-results/batch/" in url:
                bid = url.rsplit("/", 1)[1]
                events.append(f"POLL:{bid}")
                rows = [
                    {
                        "data_id": f["data_id"],
                        "state": "done",
                        "full_zip_url": "https://dl/ok.zip",
                    }
                    for f in self.batches[bid]
                ]
                return MinerUHttpResponse(
                    200,
                    json.dumps({"code": 0, "data": {"extract_result": rows}}).encode(),
                )
            if method == "GET":
                return MinerUHttpResponse(200, ok_zip)
            raise AssertionError(url)

    files = []
    for i in range(51):
        p = tmp_path / f"p{i}.pdf"
        p.write_bytes(pdf_bytes)
        files.append((p, 1))

    client = MinerUClient(tmp_path / "mstate", token="tok", http=PhaseTrackingHttp())
    res = client.parse_batch(files)
    assert len(res) == 51
    assert all(not isinstance(v, Exception) for v in res.values())
    first_poll = next(i for i, e in enumerate(events) if e.startswith("POLL:"))
    assert events.index("POST:b1:50") < first_poll
    assert events.index("POST:b2:1") < first_poll
    assert events[:first_poll].count("PUT") == 51

    p_single = tmp_path / "single.pdf"
    p_single.write_bytes(pdf_bytes)
    state_dir2 = tmp_path / "mstate2"
    state_dir2.mkdir()
    data_id = f"{digest}-0"
    (state_dir2 / "preexisting.json").write_text(
        json.dumps(
            {
                "parser": MinerUConfig().as_record(),
                "files": [
                    {
                        "data_id": data_id,
                        "pdf_sha256": digest,
                        "pages": 1,
                        "path": str(p_single.resolve()),
                    }
                ],
                "creation_started": True,
                "batch_id": "b-existing",
                "upload_urls": ["https://up/b-existing/0"],
                "uploaded": [0],
                "upload_confirmed": [],
                "outcomes": {},
            }
        ),
        encoding="utf-8",
    )
    put_called = []

    class WaitingFileHttp:
        def __init__(self) -> None:
            self.uploaded_now = False

        def request(
            self,
            method,
            url,
            *,
            headers=None,
            json_body=None,
            data=None,
            timeout=None,
            max_bytes=0,
        ):
            if method == "GET" and "/extract-results/batch/b-existing" in url:
                state = "done" if self.uploaded_now else "waiting-file"
                row = {"data_id": data_id, "state": state}
                if state == "done":
                    row["full_zip_url"] = "https://dl/ok.zip"
                return MinerUHttpResponse(
                    200,
                    json.dumps({"code": 0, "data": {"extract_result": [row]}}).encode(),
                )
            if method == "PUT":
                put_called.append(url)
                self.uploaded_now = True
                return MinerUHttpResponse(200, b"")
            if method == "GET" and url == "https://dl/ok.zip":
                return MinerUHttpResponse(200, ok_zip)
            raise AssertionError(f"Unexpected {method} {url}")

    client2 = MinerUClient(state_dir2, token="tok", http=WaitingFileHttp())
    res2 = client2.parse_batch([(p_single, 1)])
    assert not isinstance(res2[p_single.resolve()], Exception)
    assert put_called == ["https://up/b-existing/0"]
