"""Differential tests (hvs_v2.prepare vs legacy hvs_catalog), AST checks, and loopback HTTP."""

from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from _arch import assert_allowed_imports
from pypdf import PdfWriter

from hvs_catalog.materials.mineru import read_result as legacy_read_result
from hvs_catalog.pipeline.acquisition.protocol import (
    ArxivSearchRequest as LegacySearchRequest,
)
from hvs_catalog.pipeline.acquisition.protocol import (
    parse_arxiv_identifier as legacy_parse_id,
)
from hvs_catalog.pipeline.acquisition.protocol import (
    parse_atom_id_list as legacy_parse_id_list,
)
from hvs_catalog.pipeline.acquisition.protocol import (
    parse_atom_search_page as legacy_parse_search_page,
)
from hvs_catalog.records.pdf import MAX_PDF_BYTES as LEGACY_MAX_PDF_BYTES
from hvs_catalog.records.pdf import MAX_PDF_PAGES as LEGACY_MAX_PDF_PAGES
from hvs_v2.prepare import (
    ArxivAuthError,
    ArxivRateLimitedError,
    ArxivResponseSizeError,
    ArxivSearchRequest,
    MinerUClient,
    MinerUConfig,
    MinerUError,
    MinerUHttpResponse,
    RequestsMinerUHttp,
    RequestsTransport,
    parse_arxiv_identifier,
    parse_atom_id_list,
    parse_atom_search_page,
    parse_mineru_zip,
)
from hvs_v2.prepare.pdf import MAX_PDF_BYTES, MAX_PDF_PAGES

REPO_ROOT = Path(__file__).resolve().parents[1]
PNG_BYTES = b"\x89PNG\r\n\x1a\npng-payload"
JPEG_BYTES = b"\xff\xd8\xff\xe0jpeg-payload"


def _make_pdf(pages: int = 1, marker: str = "x") -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": marker})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_prepare_module_obeys_acyclic_architecture_redline():
    assert_allowed_imports(
        REPO_ROOT / "src" / "hvs_v2" / "prepare",
        allowed_hvs_v2_modules=frozenset({"science", "storage"}),
    )


def test_differential_arxiv_protocol_matches_legacy_verbatim():
    # 1. Identifiers & search query construction
    for raw in ("2401.12345", "2401.12345v2", "astro-ph/0507001v3", "math.AG/0309136"):
        old = legacy_parse_id(raw)
        new = parse_arxiv_identifier(raw)
        assert (new.canonical_id, new.version, new.versioned_id, new.is_legacy) == (
            old.canonical_id,
            old.version,
            old.versioned_id,
            old.is_legacy,
        )

    old_req = LegacySearchRequest(
        date(2026, 1, 1), date(2026, 1, 31), ' "hypervelocity star" '
    )
    new_req = ArxivSearchRequest(
        date(2026, 1, 1), date(2026, 1, 31), ' "hypervelocity star" '
    )
    assert new_req.search_query() == old_req.search_query()
    assert new_req.to_query_params() == old_req.to_query_params()

    # 2. Search page parsing & pagination anomalies
    xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<feed xmlns="http://www.w3.org/2005/Atom" '
        b'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" '
        b'xmlns:arxiv="http://arxiv.org/schemas/atom">'
        b"<opensearch:totalResults>2</opensearch:totalResults>"
        b"<opensearch:startIndex>0</opensearch:startIndex>"
        b"<entry>"
        b"<id>http://arxiv.org/abs/2601.00001v2</id>"
        b"<published>2026-01-10T10:00:00Z</published>"
        b"<updated>2026-01-12T10:00:00Z</updated>"
        b"<title>  Hypervelocity\n  Star  </title>"
        b"<summary>  Fast star  </summary>"
        b"<author><name>A. One</name></author>"
        b"<author><name>B. Two</name></author>"
        b'<arxiv:primary_category term="astro-ph.GA"/>'
        b'<category term="astro-ph.SR"/>'
        b"<arxiv:doi>10.1000/hvs</arxiv:doi>"
        b"<arxiv:journal_ref>ApJ 2026</arxiv:journal_ref>"
        b"</entry>"
        b"<entry>"
        b"<id>http://arxiv.org/abs/2601.00001v2</id>"
        b"<published>2026-01-10T10:00:00Z</published>"
        b"<updated>2026-01-12T10:00:00Z</updated>"
        b"<title>  Hypervelocity\n  Star  </title>"
        b"<summary>  Fast star  </summary>"
        b"<author><name>A. One</name></author>"
        b"</entry>"
        b"</feed>"
    )

    old_page = legacy_parse_search_page(
        xml,
        old_req,
        response_url="https://export.arxiv.org/api/query",
        fetched_at=100.0,
    )
    new_page = parse_atom_search_page(
        xml,
        new_req,
        response_url="https://export.arxiv.org/api/query",
        fetched_at=100.0,
    )
    assert [a.value for a in new_page.anomalies] == [
        a.value for a in old_page.anomalies
    ]
    assert new_page.has_more == old_page.has_more
    assert new_page.entries[0].__dict__ == old_page.entries[0].__dict__

    # 3. id_list parsing
    old_ids = legacy_parse_id_list(
        xml,
        [legacy_parse_id("2601.00001v2"), legacy_parse_id("2601.99999")],
        response_url="https://export.arxiv.org/api/query",
        fetched_at=100.0,
    )
    new_ids = parse_atom_id_list(
        xml,
        [parse_arxiv_identifier("2601.00001v2"), parse_arxiv_identifier("2601.99999")],
        response_url="https://export.arxiv.org/api/query",
        fetched_at=100.0,
    )
    assert [lk.status for lk in new_ids.lookups] == [
        lk.status for lk in old_ids.lookups
    ]
    assert [a.value for a in new_ids.anomalies] == [a.value for a in old_ids.anomalies]


def test_differential_mineru_zip_mapping_matches_legacy_and_documents_deltas():
    layout = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [500, 700],
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [10, 10, 490, 90],
                        "lines": [
                            {"spans": [{"content": "Intro text $v > 500$ km/s."}]}
                        ],
                    },
                    {
                        "type": "chart",
                        "bbox": [10, 100, 490, 300],
                        "blocks": [
                            {
                                "type": "chart_body",
                                "bbox": [10, 100, 490, 260],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "content": "GENERATED CHART SUMMARY",
                                                "image_path": "images/c1.png",
                                            }
                                        ]
                                    }
                                ],
                            },
                            {
                                "type": "chart_caption",
                                "bbox": [10, 270, 490, 295],
                                "lines": [
                                    {"spans": [{"content": "Fig 1: Galactic orbit."}]}
                                ],
                            },
                        ],
                    },
                    {
                        "type": "table",
                        "bbox": [10, 320, 490, 650],
                        "blocks": [
                            {
                                "type": "table_caption",
                                "bbox": [10, 320, 490, 350],
                                "lines": [
                                    {"spans": [{"content": "Table 1: Velocities."}]}
                                ],
                            },
                            {
                                "type": "table_body",
                                "bbox": [10, 360, 490, 650],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "html": "<table><tr><td>US 708</td><td>1200</td></tr></table>",
                                                "image_path": "images/t1.jpg",
                                            }
                                        ]
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ]
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("layout.json", json.dumps(layout))
        zf.writestr("full.md", "# Title\n\n![missing](images/absent.png)\n")
        zf.writestr("images/c1.png", PNG_BYTES)
        zf.writestr("images/t1.jpg", JPEG_BYTES)
    raw_zip = buf.getvalue()

    old = legacy_read_result(raw_zip, page_count=2)
    new = parse_mineru_zip(raw_zip, page_count=2)

    assert len(new.blocks) == len(old["blocks"])
    for new_b, old_b in zip(new.blocks, old["blocks"], strict=True):
        assert new_b.block_id == old_b["block_id"]
        assert new_b.page == old_b["page"]
        assert new_b.block_type == old_b["type"]
        assert new_b.text == old_b["text"]
        assert [img.path for img in new_b.images] == old_b["image_files"]
    assert new.preparation_issues == old["preparation_issues"]

    # Explicit delta assertions for agreed simplifications in spec.md:
    assert (MAX_PDF_BYTES, MAX_PDF_PAGES) == (200 * 1024 * 1024, 600)
    assert (LEGACY_MAX_PDF_BYTES, LEGACY_MAX_PDF_PAGES) == (256 * 1024 * 1024, 2000)


def test_mineru_batches_over_50_two_phase_and_unconfirmed_upload_waiting_file_resume(
    tmp_path: Path,
):
    # 1. Verify >50 files split into two batches AND all POST+PUT happen before any GET poll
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
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("layout.json", json.dumps(layout))
        zf.writestr("full.md", "OK\n")
    ok_zip = buf.getvalue()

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
    # Both POSTs (50 + 1) and all 51 PUTs MUST precede the first POLL
    first_poll = next(i for i, e in enumerate(events) if e.startswith("POLL:"))
    assert events.index("POST:b1:50") < first_poll
    assert events.index("POST:b2:1") < first_poll
    assert events[:first_poll].count("PUT") == 51

    # 2. Unconfirmed upload checks remote waiting-file before re-uploading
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


@pytest.mark.integration
def test_loopback_http_requests_transport_and_mineru_http():
    """Verify real requests adapters against a local loopback HTTP server."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/ok":
                body = b"hello-arxiv"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/ok")
                self.end_headers()
            elif self.path == "/forbidden":
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"denied")
            elif self.path == "/rate":
                self.send_response(429)
                self.send_header("Retry-After", "15")
                self.end_headers()
            elif self.path == "/large":
                body = b"x" * 1024
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        transport = RequestsTransport()
        resp = transport.fetch(f"{base}/ok")
        assert resp.status_code == 200 and resp.body == b"hello-arxiv"

        # Redirects must NOT be followed automatically
        redir = transport.fetch(f"{base}/redirect")
        assert redir.status_code == 302 and redir.headers["location"] == "/ok"

        with pytest.raises(ArxivAuthError):
            transport.fetch(f"{base}/forbidden")

        with pytest.raises(ArxivRateLimitedError) as exc_info:
            transport.fetch(f"{base}/rate")
        assert exc_info.value.headers["retry-after"] == "15"

        with pytest.raises(ArxivResponseSizeError):
            transport.fetch(f"{base}/large", max_bytes=100)

        # RequestsMinerUHttp real PUT and bounded GET
        m_http = RequestsMinerUHttp()
        put_resp = m_http.request("PUT", f"{base}/upload", data=b"pdf-bytes")
        assert put_resp.status_code == 200
        with pytest.raises(MinerUError, match="size limit"):
            m_http.request("GET", f"{base}/large", max_bytes=100)
    finally:
        server.shutdown()
        server.server_close()
