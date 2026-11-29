"""Black-box end-to-end tests for pure-filesystem PrepareWorkspace."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter

from hvs_catalog.prepare import (
    ArxivApiService,
    ArxivAuthError,
    ArxivHttpClient,
    MinerUClient,
    MinerUError,
    MinerUHttpResponse,
    MinerUUnknownBatchError,
    PrepareConflictError,
    PrepareError,
    PrepareLockError,
    PrepareWorkspace,
    RateLimitGate,
    TransportResponse,
)
from hvs_catalog.storage import read_prepared_paper

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png"


def _make_pdf(pages: int = 1, marker: str = "A") -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": marker})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_mineru_zip(text: str = "HVS1 v_GRF = 720 km/s.") -> bytes:
    layout = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [600, 800],
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [10, 10, 500, 100],
                        "lines": [{"spans": [{"content": text}]}],
                    }
                ],
            }
        ]
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("layout.json", json.dumps(layout))
        zf.writestr("full.md", f"# Paper\n\n{text}\n")
    return buf.getvalue()


def _atom_feed(
    entries: list[dict[str, Any]],
    *,
    total_results: int | None = None,
    start_index: int = 0,
) -> bytes:
    total = len(entries) if total_results is None else total_results
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" '
            'xmlns:arxiv="http://arxiv.org/schemas/atom">'
        ),
        f"<opensearch:totalResults>{total}</opensearch:totalResults>",
        f"<opensearch:startIndex>{start_index}</opensearch:startIndex>",
    ]
    for e in entries:
        authors = "".join(
            f"<author><name>{a}</name></author>"
            for a in e.get("authors", ["A. Author"])
        )
        parts.append(
            f"<entry>"
            f"<id>http://arxiv.org/abs/{e['id']}</id>"
            f"<published>{e['published']}</published>"
            f"<updated>{e.get('updated', e['published'])}</updated>"
            f"<title>{e.get('title', 'Title ' + e['id'])}</title>"
            f"<summary>Abstract</summary>"
            f"{authors}"
            f'<arxiv:primary_category term="astro-ph.GA"/>'
            f'<category term="astro-ph.GA"/>'
            f"</entry>"
        )
    parts.append("</feed>")
    return "\n".join(parts).encode("utf-8")


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.current = float(start)

    def now(self) -> float:
        return self.current

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.current += max(0.0, float(seconds))


class ScriptedArxivTransport:
    """Fake single-hop transport for arXiv search, metadata lookup, and PDF download."""

    def __init__(
        self,
        *,
        search_handler=None,
        id_metas: dict[str, dict[str, Any]] | None = None,
        pdfs: dict[str, bytes | Exception] | None = None,
    ) -> None:
        self.search_handler = search_handler
        self.id_metas = dict(id_metas or {})
        self.pdfs = dict(pdfs or {})
        self.calls: list[str] = []

    def fetch(
        self, url: str, *, headers=None, timeout=None, max_bytes=None
    ) -> TransportResponse:
        self.calls.append(url)
        if "/api/query" in url:
            if "id_list=" in url:
                import urllib.parse

                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                ids = qs["id_list"][0].split(",")
                entries = [self.id_metas[i] for i in ids if i in self.id_metas]
                body = _atom_feed(entries, total_results=len(entries), start_index=0)
                return TransportResponse(
                    200, {"content-type": "application/atom+xml"}, body, url, url
                )
            assert self.search_handler is not None
            body = self.search_handler(url)
            return TransportResponse(
                200, {"content-type": "application/atom+xml"}, body, url, url
            )
        if "/pdf/" in url:
            vid = url.rsplit("/pdf/", 1)[1]
            outcome = self.pdfs[vid]
            if isinstance(outcome, Exception):
                raise outcome
            return TransportResponse(
                200, {"content-type": "application/pdf"}, outcome, url, url
            )
        raise AssertionError(f"Unexpected arXiv URL: {url}")


class ScriptedMinerUHttp:
    def __init__(
        self,
        zip_by_sha: dict[str, bytes],
        *,
        fail_shas: set[str] | None = None,
        create_error: Exception | None = None,
    ) -> None:
        self.zip_by_sha = dict(zip_by_sha)
        self.fail_shas = set(fail_shas or ())
        self.create_error = create_error
        self.batches: dict[str, list[dict[str, Any]]] = {}
        self.seq = 0
        self.create_count = 0

    def request(
        self,
        method: str,
        url: str,
        *,
        headers=None,
        json_body=None,
        data=None,
        timeout=(30, 120),
        max_bytes=256 * 1024 * 1024,
    ) -> MinerUHttpResponse:
        if method == "POST" and url.endswith("/file-urls/batch"):
            self.create_count += 1
            if self.create_error is not None:
                raise self.create_error
            self.seq += 1
            bid = f"b-{self.seq}"
            files = json_body["files"]
            self.batches[bid] = files
            urls = [f"https://up.test/{bid}/{f['data_id']}" for f in files]
            return MinerUHttpResponse(
                200,
                json.dumps(
                    {"code": 0, "data": {"batch_id": bid, "file_urls": urls}}
                ).encode(),
            )
        if method == "PUT" and url.startswith("https://up.test/"):
            return MinerUHttpResponse(200, b"")
        if method == "GET" and "/extract-results/batch/" in url:
            bid = url.rsplit("/extract-results/batch/", 1)[1]
            rows = []
            for f in self.batches[bid]:
                did = f["data_id"]
                sha = did.rsplit("-", 1)[0]
                if sha in self.fail_shas:
                    rows.append({"data_id": did, "state": "failed"})
                else:
                    rows.append(
                        {
                            "data_id": did,
                            "state": "done",
                            "full_zip_url": f"https://dl.test/{sha}.zip",
                        }
                    )
            return MinerUHttpResponse(
                200, json.dumps({"code": 0, "data": {"extract_result": rows}}).encode()
            )
        if method == "GET" and url.startswith("https://dl.test/"):
            sha = url.removeprefix("https://dl.test/").removesuffix(".zip")
            return MinerUHttpResponse(200, self.zip_by_sha[sha])
        raise AssertionError(f"Unexpected MinerU call: {method} {url}")


def _make_workspace(
    tmp_path: Path,
    transport: ScriptedArxivTransport,
    mineru_http: ScriptedMinerUHttp | None = None,
    clock: FakeClock | None = None,
) -> PrepareWorkspace:
    clk = clock or FakeClock()
    gate = RateLimitGate(tmp_path / "rate.json", clock=clk)
    client = ArxivHttpClient(transport=transport, gate=gate, clock=clk)
    api = ArxivApiService(client=client, clock=clk)
    root = tmp_path / "literature"
    mineru = (
        MinerUClient(
            root / "staging" / "mineru",
            token="test-token",
            http=mineru_http,
            clock=clk,
        )
        if mineru_http is not None
        else None
    )
    return PrepareWorkspace(root, arxiv=api, mineru=mineru, clock=clk)


def test_full_batch_lifecycle_discover_download_parse_cleanup_and_reports(
    tmp_path: Path,
):
    pdf1 = _make_pdf(1, "Paper1")
    pdf2 = _make_pdf(1, "Paper2")
    sha1 = hashlib.sha256(pdf1).hexdigest()
    sha2 = hashlib.sha256(pdf2).hexdigest()

    def search_handler(url: str) -> bytes:
        import urllib.parse

        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["search_query"][0]
        if '"hypervelocity star"' in q and "20260101" in q:
            return _atom_feed(
                [
                    {"id": "2601.00001v1", "published": "2026-01-10T00:00:00Z"},
                    # Outside UTC window -> must be excluded
                    {"id": "2512.99999v1", "published": "2025-12-31T23:59:59Z"},
                ]
            )
        if '"unbound star"' in q and "20260101" in q:
            return _atom_feed(
                [
                    # Duplicate paper across terms -> merged with both matched_terms
                    {"id": "2601.00001v2", "published": "2026-01-10T00:00:00Z"},
                    {"id": "astro-ph/0507001v1", "published": "2026-01-20T00:00:00Z"},
                ]
            )
        return _atom_feed([])

    transport = ScriptedArxivTransport(
        search_handler=search_handler,
        id_metas={
            "2601.00001": {
                "id": "2601.00001v2",
                "published": "2026-01-10T00:00:00Z",
                "title": "HVS 1",
            },
            "astro-ph/0507001": {
                "id": "astro-ph/0507001v3",
                "published": "2026-01-20T00:00:00Z",
                "title": "Legacy HVS",
            },
        },
        pdfs={"2601.00001v2": pdf1, "astro-ph/0507001v3": pdf2},
    )
    mineru_http = ScriptedMinerUHttp(
        {sha1: _make_mineru_zip("Paper 1 text"), sha2: _make_mineru_zip("Paper 2 text")}
    )
    ws = _make_workspace(tmp_path, transport, mineru_http)

    # 1. Init batch (idempotent on identical scope, rejects changed scope)
    ws.init_batch(
        "2026-jan",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hypervelocity star", "unbound star"],
    )
    ws.init_batch(
        "2026-jan",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hypervelocity star", "unbound star"],
    )
    with pytest.raises(PrepareConflictError):
        ws.init_batch(
            "2026-jan",
            submitted_from=date(2026, 1, 1),
            submitted_to=date(2026, 2, 1),
            terms=["hypervelocity star"],
        )

    # 2. Discover in two chunks using max_queries=1; download blocked until complete
    ws.discover("2026-jan", max_queries=1)
    assert ws.get_manifest("2026-jan")["discovery_complete"] is False
    with pytest.raises(PrepareError, match="incomplete"):
        ws.download_batch("2026-jan")

    ws.discover("2026-jan")
    manifest = ws.get_manifest("2026-jan")
    assert manifest["discovery_complete"] is True
    assert manifest["summary"]["unique_papers"] == 2
    assert manifest["summary"]["excluded_entries"] == 1
    p1_row = next(p for p in manifest["papers"] if p["arxiv_id"] == "2601.00001")
    assert p1_row["matched_terms"] == ["hypervelocity star", "unbound star"]

    # 3. Download pins latest versions and stages in staging/downloads/<safe-id>/
    ws.download_batch("2026-jan")
    assert (ws.root / "staging" / "downloads" / "2601.00001" / "paper.pdf").is_file()
    assert (
        ws.root / "staging" / "downloads" / "astro-ph_0507001" / "paper.pdf"
    ).is_file()

    # 4. Parse publishes verified PreparedPapers and cleans up staging/downloads/
    ws.parse_batch("2026-jan")
    assert list((ws.root / "staging" / "downloads").iterdir()) == []
    loaded1 = read_prepared_paper(ws.root / "prepared" / "2601.00001")
    loaded2 = read_prepared_paper(ws.root / "prepared" / "astro-ph_0507001")
    assert loaded1.metadata.arxiv_version == "v2"
    assert loaded1.metadata.origin["kind"] == "arxiv"
    assert "parser" not in loaded1.metadata.origin
    assert loaded1.document.parser["model_version"] == "vlm"
    assert loaded2.metadata.arxiv_version == "v3"

    # 5. Verify exported manifest.json & list.csv under staging/batches/2026-jan/
    batch_dir = ws.root / "staging" / "batches" / "2026-jan"
    assert (batch_dir / "manifest.json").is_file()
    csv_rows = list(
        csv.DictReader(
            (batch_dir / "list.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert len(csv_rows) == 2
    assert {r["prepared_dir"] for r in csv_rows} == {
        "prepared/2601.00001",
        "prepared/astro-ph_0507001",
    }
    assert all(r["parse_state"] == "finished" for r in csv_rows)


def test_parse_retry_failed_explicit_and_all_and_blocks_unknown_creation(
    tmp_path: Path,
):
    pdf1 = _make_pdf(1, "Good")
    pdf2 = _make_pdf(1, "InitiallyBad")
    sha1 = hashlib.sha256(pdf1).hexdigest()
    sha2 = hashlib.sha256(pdf2).hexdigest()

    transport = ScriptedArxivTransport(
        search_handler=lambda _u: _atom_feed(
            [
                {"id": "2601.00001v1", "published": "2026-01-10T00:00:00Z"},
                {"id": "2601.00002v1", "published": "2026-01-11T00:00:00Z"},
            ]
        ),
        id_metas={
            "2601.00001": {"id": "2601.00001v1", "published": "2026-01-10T00:00:00Z"},
            "2601.00002": {"id": "2601.00002v1", "published": "2026-01-11T00:00:00Z"},
        },
        pdfs={"2601.00001v1": pdf1, "2601.00002v1": pdf2},
    )
    mineru_http = ScriptedMinerUHttp(
        {sha1: _make_mineru_zip("OK 1"), sha2: _make_mineru_zip("OK 2")},
        fail_shas={sha2},
    )
    ws = _make_workspace(tmp_path, transport, mineru_http)
    ws.init_batch(
        "b1",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hvs"],
    )
    ws.discover("b1")
    ws.download_batch("b1")
    ws.parse_batch("b1")

    # Paper 1 succeeded & cleaned; paper 2 failed & stays in staging/downloads/
    assert (ws.root / "prepared" / "2601.00001").is_dir()
    assert (ws.root / "staging" / "downloads" / "2601.00002" / "paper.pdf").is_file()
    assert mineru_http.create_count == 1

    # Ordinary re-run skips failed paper 2 (no new cloud submission)
    mineru_http.fail_shas.clear()
    ws.parse_batch("b1")
    assert mineru_http.create_count == 1
    assert not (ws.root / "prepared" / "2601.00002").exists()

    # retry_failed=True without IDs retries all explicitly failed papers in the batch
    ws.parse_batch("b1", retry_failed=True)
    assert mineru_http.create_count == 2
    assert (ws.root / "prepared" / "2601.00002").is_dir()
    assert list((ws.root / "staging" / "downloads").iterdir()) == []

    # Unknown creation error is NEVER auto-resubmitted even with retry_failed=True
    pdf3 = _make_pdf(1, "UnknownBatch")
    sha3 = hashlib.sha256(pdf3).hexdigest()
    local_pdf = tmp_path / "p3.pdf"
    local_pdf.write_bytes(pdf3)
    ws.import_local_pdf(
        local_pdf,
        arxiv_id="2601.00003",
        version=1,
        title="Paper 3",
        authors=["C. Author"],
        provenance="Local test PDF",
    )
    mineru_http.zip_by_sha[sha3] = _make_mineru_zip("OK 3")
    mineru_http.create_error = MinerUError("connection reset mid-POST")
    out1 = ws.parse_papers(["2601.00003"])
    assert isinstance(out1["2601.00003"], MinerUError)
    mineru_http.create_error = None
    out2 = ws.parse_papers(["2601.00003"], retry_failed=True)
    assert isinstance(out2["2601.00003"], MinerUUnknownBatchError)


def test_direct_download_offline_import_auth_abort_and_workspace_lock(tmp_path: Path):
    pdf_a = _make_pdf(1, "Direct")
    pdf_b = _make_pdf(1, "DifferentBytes")
    transport = ScriptedArxivTransport(
        id_metas={
            "2401.12345": {
                "id": "2401.12345v2",
                "published": "2024-01-12T00:00:00Z",
                "title": "Direct Paper",
                "authors": ["D. Author"],
            },
            "2401.12345v2": {
                "id": "2401.12345v2",
                "published": "2024-01-12T00:00:00Z",
                "title": "Direct Paper",
                "authors": ["D. Author"],
            },
        },
        pdfs={"2401.12345v2": pdf_a},
    )
    ws = _make_workspace(tmp_path, transport)

    # Direct-by-ID download does NOT create staging/batches/
    meta = ws.download_paper("2401.12345")
    assert meta.arxiv_version == "v2"
    assert not (ws.root / "staging" / "batches").exists()

    # Standalone metadata lookup helper
    looked = ws.lookup_metadata("2401.12345v2")
    assert looked.title == "Direct Paper"

    # Importing different bytes for the same paper/version is rejected
    conflict_file = tmp_path / "conflict.pdf"
    conflict_file.write_bytes(pdf_b)
    with pytest.raises(PrepareConflictError):
        ws.import_local_pdf(
            conflict_file,
            arxiv_id="2401.12345",
            version=2,
            title="Direct Paper",
            authors=["D. Author"],
            provenance="different file",
        )

    # Importing a different version into the same root is rejected
    with pytest.raises(PrepareConflictError):
        ws.import_local_pdf(
            conflict_file,
            arxiv_id="2401.12345",
            version=3,
            title="Direct Paper",
            authors=["D. Author"],
            provenance="newer version",
        )

    # HTTP 403 aborts batch download immediately
    auth_transport = ScriptedArxivTransport(
        search_handler=lambda _u: _atom_feed(
            [
                {"id": "2601.00010v1", "published": "2026-01-10T00:00:00Z"},
                {"id": "2601.00011v1", "published": "2026-01-11T00:00:00Z"},
            ]
        ),
        id_metas={
            "2601.00010": {"id": "2601.00010v1", "published": "2026-01-10T00:00:00Z"},
            "2601.00011": {"id": "2601.00011v1", "published": "2026-01-11T00:00:00Z"},
        },
        pdfs={
            "2601.00010v1": ArxivAuthError(
                "403",
                url="https://arxiv.org/pdf/2601.00010v1",
                status_code=403,
                headers={},
            ),
            "2601.00011v1": pdf_a,
        },
    )
    ws_auth = _make_workspace(tmp_path / "auth", auth_transport)
    ws_auth.init_batch(
        "auth",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hvs"],
    )
    ws_auth.discover("auth")
    with pytest.raises(ArxivAuthError):
        ws_auth.download_batch("auth")
    assert not (ws_auth.root / "staging" / "downloads" / "2601.00011").exists()

    # Non-blocking exclusive workspace lock rejects concurrent writer
    with ws.write_lock(), pytest.raises(PrepareLockError), ws.write_lock():
        pass


def test_multimonth_anomalies_timeout_resume_explicit_retry_and_lock_on_export(
    tmp_path: Path,
):
    from hvs_catalog.prepare import monthly_requests

    # 1. Multi-month window splitting across year boundary
    reqs = list(
        monthly_requests(
            date(2025, 12, 15),
            date(2026, 2, 10),
            ["hypervelocity star", "unbound star"],
        )
    )
    assert [(r.submitted_from, r.submitted_to, r.terms) for r in reqs] == [
        (date(2025, 12, 15), date(2025, 12, 31), "hypervelocity star"),
        (date(2025, 12, 15), date(2025, 12, 31), "unbound star"),
        (date(2026, 1, 1), date(2026, 1, 31), "hypervelocity star"),
        (date(2026, 1, 1), date(2026, 1, 31), "unbound star"),
        (date(2026, 2, 1), date(2026, 2, 10), "hypervelocity star"),
        (date(2026, 2, 1), date(2026, 2, 10), "unbound star"),
    ]

    # 2. Pagination anomaly blocks both download_batch and parse_batch
    anomaly_transport = ScriptedArxivTransport(
        search_handler=lambda _u: _atom_feed([], total_results=5, start_index=0),
    )
    ws_anom = _make_workspace(tmp_path / "anom", anomaly_transport)
    ws_anom.init_batch(
        "anom",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hvs"],
    )
    ws_anom.discover("anom")
    assert ws_anom.get_manifest("anom")["discovery_complete"] is False
    with pytest.raises(PrepareError, match="incomplete"):
        ws_anom.download_batch("anom")
    with pytest.raises(PrepareError, match="incomplete"):
        ws_anom.parse_batch("anom")

    # 3. ADR-0003: batch.json and staging manifest.json must NOT carry format_version
    batch_raw = json.loads(
        (ws_anom.root / "staging" / "batches" / "anom" / "batch.json").read_text(
            encoding="utf-8"
        )
    )
    manifest_raw = json.loads(
        (ws_anom.root / "staging" / "batches" / "anom" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert "format_version" not in batch_raw
    assert "format_version" not in manifest_raw

    # 4. export_reports acquires staging/.lock
    with ws_anom.write_lock(), pytest.raises(PrepareLockError):
        ws_anom.export_reports("anom")

    # 5. import_local_pdf accepts "v2" string and rejects empty authors
    local_pdf = tmp_path / "local.pdf"
    local_pdf.write_bytes(_make_pdf(1, "LocalV2"))
    meta_v2 = ws_anom.import_local_pdf(
        local_pdf,
        arxiv_id="2401.55555",
        version="v2",
        title="Local V2 Paper",
        authors=["L. Author"],
        provenance="Manual download",
    )
    assert meta_v2.arxiv_version == "v2"
    with pytest.raises(PrepareError, match="author"):
        ws_anom.import_local_pdf(
            local_pdf,
            arxiv_id="2401.55556",
            version="v1",
            title="No Authors",
            authors=[],
            provenance="Manual download",
        )

    # 6. Timed-out parse_batch resumes on ordinary parse_batch(retry_failed=False)
    #    AND retry_failed=True with explicit identifiers retries ONLY the named paper
    pdf1 = _make_pdf(1, "TimeoutThenOK")
    pdf2 = _make_pdf(1, "FailA")
    pdf3 = _make_pdf(1, "FailB")
    sha1 = hashlib.sha256(pdf1).hexdigest()
    sha2 = hashlib.sha256(pdf2).hexdigest()
    sha3 = hashlib.sha256(pdf3).hexdigest()

    class TimeoutOnceMinerUHttp(ScriptedMinerUHttp):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.running_polls = 2

        def request(self, method, url, **kwargs):
            if (
                method == "GET"
                and "/extract-results/batch/" in url
                and self.running_polls > 0
            ):
                self.running_polls -= 1
                bid = url.rsplit("/extract-results/batch/", 1)[1]
                rows = [
                    {"data_id": f["data_id"], "state": "running"}
                    for f in self.batches[bid]
                ]
                return MinerUHttpResponse(
                    200,
                    json.dumps({"code": 0, "data": {"extract_result": rows}}).encode(),
                )
            return super().request(method, url, **kwargs)

    transport = ScriptedArxivTransport(
        search_handler=lambda _u: _atom_feed(
            [
                {"id": "2601.10001v1", "published": "2026-01-10T00:00:00Z"},
                {"id": "2601.10002v1", "published": "2026-01-11T00:00:00Z"},
                {"id": "2601.10003v1", "published": "2026-01-12T00:00:00Z"},
            ]
        ),
        id_metas={
            "2601.10001": {"id": "2601.10001v1", "published": "2026-01-10T00:00:00Z"},
            "2601.10002": {"id": "2601.10002v1", "published": "2026-01-11T00:00:00Z"},
            "2601.10003": {"id": "2601.10003v1", "published": "2026-01-12T00:00:00Z"},
        },
        pdfs={"2601.10001v1": pdf1, "2601.10002v1": pdf2, "2601.10003v1": pdf3},
    )
    m_http = TimeoutOnceMinerUHttp(
        {
            sha1: _make_mineru_zip("P1"),
            sha2: _make_mineru_zip("P2"),
            sha3: _make_mineru_zip("P3"),
        },
        fail_shas={sha2, sha3},
    )
    clk = FakeClock()
    root = tmp_path / "timeout_ws"
    ws = PrepareWorkspace(
        root,
        arxiv=ArxivApiService(
            client=ArxivHttpClient(
                transport=transport,
                gate=RateLimitGate(tmp_path / "rate_t.json", clock=clk),
                clock=clk,
            ),
            clock=clk,
        ),
        mineru=MinerUClient(
            root / "staging" / "mineru",
            token="tok",
            http=m_http,
            clock=clk,
            poll_interval=5.0,
            timeout_seconds=6.0,
        ),
        clock=clk,
    )
    ws.init_batch(
        "t1",
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms=["hvs"],
    )
    ws.discover("t1")
    ws.download_batch("t1")

    # First parse_batch times out (creates 1 batch)
    ws.parse_batch("t1")
    assert m_http.create_count == 1
    assert not (root / "prepared" / "2601.10001").exists()

    # Ordinary resume (retry_failed=False) polls SAME batch without creating a new one!
    ws.parse_batch("t1")
    assert m_http.create_count == 1
    assert (root / "prepared" / "2601.10001").is_dir()
    assert not (root / "prepared" / "2601.10002").exists()
    assert not (root / "prepared" / "2601.10003").exists()

    # Explicit retry_failed=True with ONLY 2601.10002 leaves 2601.10003 untouched
    m_http.fail_shas.clear()
    ws.parse_batch("t1", identifiers=["2601.10002"], retry_failed=True)
    assert m_http.create_count == 2
    assert (root / "prepared" / "2601.10002").is_dir()
    assert not (root / "prepared" / "2601.10003").exists()
