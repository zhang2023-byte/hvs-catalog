"""Black-box tests for PDF admission, arXiv rate gate, protocol, and transport."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import pytest
from pypdf import PdfWriter

from hvs_catalog.prepare.arxiv import (
    MAX_ID_LIST_LENGTH,
    MAX_PAGE_SIZE,
    MAX_REDIRECT_HOPS,
    MAX_REQUEST_URL_BYTES,
    RETRIEVAL_CEILING,
    ArxivApiService,
    ArxivAuthError,
    ArxivConnectionError,
    ArxivHttpClient,
    ArxivHttpError,
    ArxivIdentifierError,
    ArxivPdfError,
    ArxivQueryError,
    ArxivRateLimitedError,
    ArxivResponseError,
    ArxivResponseSizeError,
    ArxivSearchRequest,
    ArxivServerError,
    ArxivTimeoutError,
    ArxivTransportError,
    PaginationAnomaly,
    RetryPolicy,
    TransportResponse,
    parse_arxiv_identifier,
    parse_atom_id_list,
    parse_atom_search_page,
    parse_entry_id_url,
    parse_retry_after,
)
from hvs_catalog.prepare.pdf import (
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    PdfValidationError,
    image_media_type,
    read_validated_pdf_file,
    validate_pdf_bytes,
)
from hvs_catalog.prepare.rate_limit import (
    MIN_REQUEST_INTERVAL,
    RateLimitError,
    RateLimitGate,
    RateLimitStateError,
)


def make_pdf_bytes(pages: int = 1, *, encrypt: bool = False) -> bytes:
    """Create a real valid PDF with the requested page count."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if encrypt:
        writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class FakeClock:
    """Deterministic fake clock for throttle and retry tests."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.current = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.current

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        step = max(0.0, float(seconds))
        self.sleeps.append(step)
        self.current += step


class FakeTransport:
    """Scripted single-hop transport for ArxivHttpClient tests."""

    def __init__(self, responses: list[TransportResponse | Exception]) -> None:
        self._queue = list(responses)
        self.calls: list[dict] = []

    def fetch(
        self,
        url: str,
        *,
        headers=None,
        timeout=None,
        max_bytes=None,
    ) -> TransportResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "timeout": timeout,
                "max_bytes": max_bytes,
            }
        )
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _atom_feed(
    entries: list[dict],
    *,
    total_results: int | str | None = None,
    start_index: int | str | None = 0,
) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" '
            'xmlns:arxiv="http://arxiv.org/schemas/atom">'
        ),
    ]
    if total_results is not None:
        parts.append(
            f"<opensearch:totalResults>{total_results}</opensearch:totalResults>"
        )
    if start_index is not None:
        parts.append(f"<opensearch:startIndex>{start_index}</opensearch:startIndex>")
    for e in entries:
        authors = "".join(
            f"<author><name>{a}</name></author>"
            for a in e.get("authors", ["A. Author"])
        )
        cats = "".join(
            f'<category term="{c}"/>' for c in e.get("categories", ["astro-ph.GA"])
        )
        primary = e.get("primary_category", "astro-ph.GA")
        primary_xml = f'<arxiv:primary_category term="{primary}"/>' if primary else ""
        doi_xml = f"<arxiv:doi>{e['doi']}</arxiv:doi>" if e.get("doi") else ""
        jref_xml = (
            f"<arxiv:journal_ref>{e['journal_ref']}</arxiv:journal_ref>"
            if e.get("journal_ref")
            else ""
        )
        parts.append(
            f"<entry>"
            f"<id>{e['id']}</id>"
            f"<published>{e.get('published', '2026-01-15T12:00:00Z')}</published>"
            f"<updated>{e.get('updated', '2026-01-16T12:00:00Z')}</updated>"
            f"<title>{e.get('title', 'Hypervelocity Star Paper')}</title>"
            f"<summary>{e.get('summary', 'Abstract text.')}</summary>"
            f"{authors}{primary_xml}{cats}{doi_xml}{jref_xml}"
            f"</entry>"
        )
    parts.append("</feed>")
    return "\n".join(parts).encode("utf-8")


# --- PDF admission & image signature tests ---


def test_pdf_admission_accepts_valid_and_rejects_bad_encrypted_or_overlimit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert MAX_PDF_BYTES == 200 * 1024 * 1024
    assert MAX_PDF_PAGES == 600

    valid = make_pdf_bytes(pages=3)
    assert validate_pdf_bytes(valid) == 3

    pdf_file = tmp_path / "good.pdf"
    pdf_file.write_bytes(valid)
    raw, pages = read_validated_pdf_file(pdf_file)
    assert raw == valid
    assert pages == 3

    with pytest.raises(PdfValidationError, match="PDF"):
        validate_pdf_bytes(b"not a pdf")

    with pytest.raises(PdfValidationError, match="Encrypted"):
        validate_pdf_bytes(make_pdf_bytes(pages=1, encrypt=True))

    with pytest.raises(PdfValidationError):
        validate_pdf_bytes(b"%PDF-1.4\ncorrupt bytes")

    # Enforce unified 200 MiB / 600-page ceilings
    monkeypatch.setattr("hvs_catalog.prepare.pdf.MAX_PDF_PAGES", 2)
    with pytest.raises(PdfValidationError, match="page count"):
        validate_pdf_bytes(valid)

    monkeypatch.setattr("hvs_catalog.prepare.pdf.MAX_PDF_PAGES", 600)
    monkeypatch.setattr("hvs_catalog.prepare.pdf.MAX_PDF_BYTES", 10)
    with pytest.raises(PdfValidationError, match="size"):
        read_validated_pdf_file(pdf_file)

    with pytest.raises(PdfValidationError, match="regular file"):
        read_validated_pdf_file(tmp_path / "missing.pdf")


def test_image_media_type_signatures():
    assert image_media_type(b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert image_media_type(b"\xff\xd8\xffrest") == "image/jpeg"
    assert image_media_type(b"GIF89arest") == "image/gif"
    assert image_media_type(b"RIFF\x00\x00\x00\x00WEBPdata") == "image/webp"
    with pytest.raises(ValueError, match="Unsupported image"):
        image_media_type(b"BM123456")


# --- RateLimitGate tests ---


def test_rate_gate_enforces_spacing_and_persists_cooldown_without_in_flight_deadlock(
    tmp_path: Path,
):
    state_path = tmp_path / "arxiv-rate-gate.json"
    clock = FakeClock(1000.0)
    gate = RateLimitGate(state_path, clock=clock)

    with gate.transfer() as lease:
        assert lease.granted_at == 1000.0
        # Simulate crash-like exit with exception inside lease
        clock.current = 1001.0

    # Next request must wait 3.0s after completion (1001.0 + 3.0 = 1004.0)
    with gate.transfer() as lease2:
        assert lease2.granted_at == pytest.approx(1004.0)
        lease2.record_cooldown(1020.0)

    # New gate instance (simulating another process / restart) respects persisted cooldown
    gate_other = RateLimitGate(state_path, clock=clock)
    with pytest.raises(RateLimitError) as exc_info, gate_other.transfer(max_wait=5.0):
        pass
    assert exc_info.value.wait_seconds == pytest.approx(16.0)

    # Waiting with sufficient budget succeeds at cooldown expiry
    with gate_other.transfer(max_wait=30.0) as lease3:
        assert lease3.granted_at == pytest.approx(1020.0)

    # Confirm no permanent in_flight_since deadlock key is stored
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert "in_flight_since" not in persisted


def test_rate_gate_fails_closed_on_corrupt_state_and_rejects_short_interval(
    tmp_path: Path,
):
    state_path = tmp_path / "rate.json"
    with pytest.raises(ValueError):
        RateLimitGate(state_path, min_interval=MIN_REQUEST_INTERVAL - 0.1)

    state_path.write_text("{corrupt json", encoding="utf-8")
    gate = RateLimitGate(state_path, clock=FakeClock(1000.0))
    snap = gate.snapshot()
    assert snap.state_error is not None
    with pytest.raises(RateLimitStateError), gate.transfer():
        pass
    # Corrupt bytes must be preserved untouched
    assert state_path.read_text(encoding="utf-8") == "{corrupt json"


# --- arXiv identifier & Atom protocol tests ---


def test_parse_arxiv_identifier_and_entry_id_url():
    modern = parse_arxiv_identifier("2401.12345v2")
    assert modern.canonical_id == "2401.12345"
    assert modern.version == 2
    assert modern.versioned_id == "2401.12345v2"

    legacy = parse_arxiv_identifier("astro-ph/0507001v3")
    assert legacy.canonical_id == "astro-ph/0507001"
    assert legacy.version == 3
    assert legacy.is_legacy is True

    parsed_url = parse_entry_id_url("http://arxiv.org/abs/2401.12345v1")
    assert parsed_url.versioned_id == "2401.12345v1"

    for bad in ("", " 2401.12345", "2413.12345", "2401.12345v0", "not-an-id"):
        with pytest.raises(ArxivIdentifierError):
            parse_arxiv_identifier(bad)

    for bad_url in (
        "ftp://arxiv.org/abs/2401.12345v1",
        "https://evil.example/abs/2401.12345v1",
        "https://arxiv.org:8443/abs/2401.12345v1",
        "https://arxiv.org/abs/2401.12345v1?x=1",
    ):
        with pytest.raises(ArxivResponseError):
            parse_entry_id_url(bad_url)


def test_search_request_and_atom_pagination_anomalies():
    req = ArxivSearchRequest(
        submitted_from=date(2026, 1, 1),
        submitted_to=date(2026, 1, 31),
        terms='  "hypervelocity   star" ',
    )
    assert req.terms == "hypervelocity star"
    assert req.search_query() == (
        'all:"hypervelocity star" AND submittedDate:[202601010000 TO 202601312359]'
    )

    with pytest.raises(ArxivQueryError):
        ArxivSearchRequest(date(2026, 2, 1), date(2026, 1, 1), "hypervelocity star")
    with pytest.raises(ArxivQueryError):
        ArxivSearchRequest(date(2026, 1, 1), date(2026, 1, 31), "")
    with pytest.raises(ArxivQueryError):
        ArxivSearchRequest(
            date(2026, 1, 1),
            date(2026, 1, 31),
            "hvs",
            start=RETRIEVAL_CEILING,
            page_size=1,
        )

    good_xml = _atom_feed(
        [{"id": "http://arxiv.org/abs/2601.00001v1", "title": "  HVS  1 "}],
        total_results=1,
        start_index=0,
    )
    page = parse_atom_search_page(
        good_xml,
        req,
        response_url="https://export.arxiv.org/api/query",
        fetched_at=10.0,
    )
    assert page.has_more is False
    assert page.anomalies == ()
    assert page.entries[0].title == "HVS 1"

    bad_xml = _atom_feed([], total_results=5, start_index=10)
    bad_page = parse_atom_search_page(
        bad_xml, req, response_url="https://export.arxiv.org/api/query", fetched_at=10.0
    )
    assert bad_page.has_more is None
    assert PaginationAnomaly.START_INDEX_MISMATCH in bad_page.anomalies
    assert PaginationAnomaly.EMPTY_PAGE_WITH_RESULTS in bad_page.anomalies

    dup_xml = _atom_feed(
        [
            {"id": "http://arxiv.org/abs/2601.00001v1"},
            {"id": "http://arxiv.org/abs/2601.00001v1"},
        ],
        total_results=RETRIEVAL_CEILING + 1,
        start_index=0,
    )
    dup_page = parse_atom_search_page(
        dup_xml, req, response_url="https://export.arxiv.org/api/query", fetched_at=10.0
    )
    assert dup_page.ceiling_exceeded is True
    assert PaginationAnomaly.DUPLICATE_ENTRY in dup_page.anomalies
    assert dup_page.has_more is None


def test_parse_atom_id_list_handles_found_not_found_and_version_mismatch():
    xml = _atom_feed(
        [
            {"id": "http://arxiv.org/abs/2401.00001v2"},
            {"id": "http://arxiv.org/abs/2401.00002v1"},
            {"id": "http://arxiv.org/abs/2401.99999v1"},
        ],
        total_results=3,
        start_index=0,
    )
    res = parse_atom_id_list(
        xml,
        [
            parse_arxiv_identifier("2401.00001"),
            parse_arxiv_identifier("2401.00002v2"),
            parse_arxiv_identifier("2401.00003"),
        ],
        response_url="https://export.arxiv.org/api/query",
        fetched_at=10.0,
    )
    assert [lk.status for lk in res.lookups] == [
        "found",
        "version_mismatch",
        "not_found",
    ]
    assert PaginationAnomaly.UNREQUESTED_ENTRY in res.anomalies


# --- ArxivHttpClient & ArxivApiService tests ---


def test_arxiv_client_retries_transient_respects_retry_after_and_blocks_auth_or_bad_redirect(
    tmp_path: Path,
):
    clock = FakeClock(5000.0)
    gate = RateLimitGate(tmp_path / "rate.json", clock=clock)
    transport = FakeTransport(
        [
            ArxivRateLimitedError(
                "429",
                url="https://export.arxiv.org/api/query",
                status_code=429,
                headers={"retry-after": "10"},
            ),
            TransportResponse(
                status_code=302,
                headers={"location": "https://arxiv.org/pdf/2401.00001v1.pdf"},
                body=b"",
                request_url="https://arxiv.org/pdf/2401.00001v1",
                final_url="https://arxiv.org/pdf/2401.00001v1",
            ),
            TransportResponse(
                status_code=200,
                headers={"content-type": "application/pdf"},
                body=make_pdf_bytes(1),
                request_url="https://arxiv.org/pdf/2401.00001v1.pdf",
                final_url="https://arxiv.org/pdf/2401.00001v1.pdf",
            ),
        ]
    )
    client = ArxivHttpClient(
        transport=transport, gate=gate, retry_policy=RetryPolicy(), clock=clock
    )
    api = ArxivApiService(client=client, clock=clock)
    dl = api.download_pdf("2401.00001v1")
    assert dl.identifier.versioned_id == "2401.00001v1"
    assert dl.page_count == 1
    assert len(transport.calls) == 3
    assert transport.calls[0]["max_bytes"] == MAX_PDF_BYTES

    # 403 must stop immediately without retry
    auth_transport = FakeTransport(
        [
            ArxivAuthError(
                "403",
                url="https://export.arxiv.org/api/query",
                status_code=403,
                headers={},
            )
        ]
    )
    auth_client = ArxivHttpClient(transport=auth_transport, gate=gate, clock=clock)
    with pytest.raises(ArxivAuthError):
        auth_client.get("https://export.arxiv.org/api/query?search_query=all:hvs")
    assert len(auth_transport.calls) == 1

    # Redirect to third-party host must be rejected before connecting
    evil_transport = FakeTransport(
        [
            TransportResponse(
                status_code=302,
                headers={"location": "https://evil.example/paper.pdf"},
                body=b"",
                request_url="https://arxiv.org/pdf/2401.00001v1",
                final_url="https://arxiv.org/pdf/2401.00001v1",
            )
        ]
    )
    evil_client = ArxivHttpClient(transport=evil_transport, gate=gate, clock=clock)
    with pytest.raises(ArxivTransportError, match="not in allowed"):
        evil_client.get("https://arxiv.org/pdf/2401.00001v1")

    # Version drift on final PDF URL must be rejected
    drift_transport = FakeTransport(
        [
            TransportResponse(
                status_code=200,
                headers={"content-type": "application/pdf"},
                body=make_pdf_bytes(1),
                request_url="https://arxiv.org/pdf/2401.00001v1",
                final_url="https://arxiv.org/pdf/2401.00001v2.pdf",
            )
        ]
    )
    drift_api = ArxivApiService(
        client=ArxivHttpClient(transport=drift_transport, gate=gate, clock=clock),
        clock=clock,
    )
    with pytest.raises(ArxivPdfError, match="does not match"):
        drift_api.download_pdf("2401.00001v1")

    assert parse_retry_after("12", now=100.0) == 12.0
    assert parse_retry_after("Thu, 01 Jan 1970 00:02:00 GMT", now=100.0) == 20.0
    assert parse_retry_after("bad", now=100.0) is None
    assert MAX_PAGE_SIZE == 2000
    assert MAX_ID_LIST_LENGTH == 200
    assert MAX_REQUEST_URL_BYTES == 8192
    assert MAX_REDIRECT_HOPS == 5
    for cls in (
        ArxivConnectionError,
        ArxivTimeoutError,
        ArxivResponseSizeError,
        ArxivHttpError,
        ArxivServerError,
    ):
        assert issubclass(cls, ArxivTransportError)


@pytest.mark.integration
def test_loopback_http_requests_transport_and_mineru_http():
    """Verify real requests adapters against a local loopback HTTP server."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from hvs_catalog.prepare import (
        MinerUError,
        RequestsMinerUHttp,
        RequestsTransport,
    )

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

        redir = transport.fetch(f"{base}/redirect")
        assert redir.status_code == 302 and redir.headers["location"] == "/ok"

        with pytest.raises(ArxivAuthError):
            transport.fetch(f"{base}/forbidden")

        with pytest.raises(ArxivRateLimitedError) as exc_info:
            transport.fetch(f"{base}/rate")
        assert exc_info.value.headers["retry-after"] == "15"

        with pytest.raises(ArxivResponseSizeError):
            transport.fetch(f"{base}/large", max_bytes=100)

        m_http = RequestsMinerUHttp()
        put_resp = m_http.request("PUT", f"{base}/upload", data=b"pdf-bytes")
        assert put_resp.status_code == 200
        with pytest.raises(MinerUError, match="size limit"):
            m_http.request("GET", f"{base}/large", max_bytes=100)
    finally:
        server.shutdown()
        server.server_close()
