"""arXiv Atom protocol, single-hop requests transport, retry client, and PDF download."""

from __future__ import annotations

import email.utils
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from typing import Protocol

import requests
from urllib3.exceptions import HTTPError as RawHTTPError
from urllib3.exceptions import ReadTimeoutError as RawReadTimeoutError

from .pdf import MAX_PDF_BYTES, PdfValidationError, validate_pdf_bytes
from .rate_limit import Clock, RateLimitGate, SystemClock, default_rate_gate_state_path

ARXIV_API_BASE_URL = "https://export.arxiv.org/api/query"
ARXIV_PDF_BASE_URL = "https://arxiv.org/pdf/"
ARXIV_ALLOWED_HOSTS = ("arxiv.org", "export.arxiv.org")

USER_AGENT = "hvs-catalog/1.0"
DEFAULT_TIMEOUT = 60.0
API_TIMEOUT = 60.0
PDF_TIMEOUT = 180.0
API_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
PDF_MAX_RESPONSE_BYTES = MAX_PDF_BYTES

MAX_PAGE_SIZE = 2000
RETRIEVAL_CEILING = 30000
MAX_ID_LIST_LENGTH = 200
MAX_REQUEST_URL_BYTES = 8192

REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECT_HOPS = 5

_READ_CHUNK = 64 * 1024
_PREVIEW_LIMIT = 4096

ATOM_NS = "http://www.w3.org/2005/Atom"
ARXIV_SCHEMA_NS = "http://arxiv.org/schemas/atom"
OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"

_MODERN_ID_PATTERN = re.compile(r"^(\d{4})\.(\d{4,5})(?:v(\d{1,5}))?$")
_LEGACY_ID_PATTERN = re.compile(r"^([a-z-]+(?:\.[A-Za-z-]+)?)/(\d{7})(?:v(\d{1,5}))?$")
_CATEGORY_PATTERN = re.compile(r"^[a-z]+(?:-[a-z]+)*(?:\.[A-Za-z-]+)?$")

_SORT_BY_VALUES = ("submittedDate", "lastUpdatedDate")
_SORT_ORDER_VALUES = ("ascending", "descending")


class ArxivError(Exception):
    """Base error for arXiv protocol and transport operations."""


class ArxivIdentifierError(ArxivError, ValueError):
    """Malformed, missing-version, or mismatched arXiv identifier."""


class ArxivQueryError(ArxivError, ValueError):
    """Search or batch request violates explicit bounds or syntax rules."""


class ArxivResponseError(ArxivError):
    """Server returned non-Atom, empty, or malformed metadata content."""


class ArxivPdfError(ArxivError):
    """Downloaded PDF failed URL verification or admission validation."""


class ArxivTransportError(ArxivError):
    """Base HTTP transport error carrying the failing URL."""

    def __init__(self, message: str, *, url: str) -> None:
        super().__init__(message)
        self.url = url


class ArxivConnectionError(ArxivTransportError):
    """Retryable connection error, broken transfer, or length mismatch."""


class ArxivTimeoutError(ArxivTransportError):
    """Retryable request or read timeout."""


class ArxivResponseSizeError(ArxivTransportError):
    """Response exceeded byte limit; never retried."""


class ArxivHttpError(ArxivTransportError):
    """Base HTTP status error."""

    def __init__(
        self,
        message: str,
        *,
        url: str,
        status_code: int,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> None:
        super().__init__(message, url=url)
        self.status_code = status_code
        self.headers = {str(k).lower(): str(v) for k, v in headers.items()}
        self.body = bytes(body)


class ArxivAuthError(ArxivHttpError):
    """HTTP 401/403 refusal; stops immediately without retry."""


class ArxivRateLimitedError(ArxivHttpError):
    """HTTP 429 rate-limit response."""


class ArxivServerError(ArxivHttpError):
    """Retryable HTTP 5xx server failure."""


def _normalize_space(text: str | None) -> str:
    return " ".join((text or "").split())


def _atom(name: str) -> str:
    return f"{{{ATOM_NS}}}{name}"


def _arxiv(name: str) -> str:
    return f"{{{ARXIV_SCHEMA_NS}}}{name}"


def _opensearch(name: str) -> str:
    return f"{{{OPENSEARCH_NS}}}{name}"


def _valid_month(yymm: str) -> bool:
    return 1 <= int(yymm[2:4]) <= 12


@dataclass(frozen=True)
class ArxivIdentifier:
    """Parsed arXiv identifier with optional explicit version number."""

    canonical_id: str
    version: int | None
    is_legacy: bool

    @property
    def versioned_id(self) -> str:
        if self.version is None:
            return self.canonical_id
        return f"{self.canonical_id}v{self.version}"

    @property
    def version_label(self) -> str | None:
        return None if self.version is None else f"v{self.version}"


def parse_arxiv_identifier(text: str) -> ArxivIdentifier:
    """Strictly parse a modern or legacy arXiv identifier (with or without vN)."""
    if not isinstance(text, str):
        raise ArxivIdentifierError(f"arXiv identifier must be a string: {text!r}")
    value = text.strip()
    if not value or value != text or any(ch.isspace() for ch in value):
        raise ArxivIdentifierError(
            f"arXiv identifier is empty or contains whitespace: {text!r}"
        )
    modern = _MODERN_ID_PATTERN.match(value)
    if modern is not None:
        yymm, serial, version_text = modern.group(1), modern.group(2), modern.group(3)
        if not _valid_month(yymm):
            raise ArxivIdentifierError(f"Invalid arXiv identifier month: {text!r}")
        version = int(version_text) if version_text else None
        if version is not None and version < 1:
            raise ArxivIdentifierError(f"arXiv version must be >= 1: {text!r}")
        return ArxivIdentifier(f"{yymm}.{serial}", version, is_legacy=False)
    legacy = _LEGACY_ID_PATTERN.match(value)
    if legacy is not None:
        subject, digits, version_text = (
            legacy.group(1),
            legacy.group(2),
            legacy.group(3),
        )
        if not _valid_month(digits):
            raise ArxivIdentifierError(f"Invalid arXiv identifier month: {text!r}")
        version = int(version_text) if version_text else None
        if version is not None and version < 1:
            raise ArxivIdentifierError(f"arXiv version must be >= 1: {text!r}")
        return ArxivIdentifier(f"{subject}/{digits}", version, is_legacy=True)
    raise ArxivIdentifierError(f"Unrecognized arXiv identifier: {text!r}")


def parse_entry_id_url(url: str) -> ArxivIdentifier:
    """Validate an Atom entry `<id>` URL and parse its embedded arXiv identifier."""
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ArxivResponseError(f"Entry id URL is invalid: {url!r}")
    try:
        split = urllib.parse.urlsplit(url)
        port = split.port
    except ValueError as exc:
        raise ArxivResponseError(f"Cannot parse entry id URL: {url!r}") from exc
    scheme = split.scheme.lower()
    if scheme not in ("http", "https"):
        raise ArxivResponseError(f"Invalid entry id scheme {scheme!r}: {url!r}")
    host = (split.hostname or "").lower()
    if host not in ARXIV_ALLOWED_HOSTS:
        raise ArxivResponseError(f"Entry id is not an official arXiv abs URL: {url!r}")
    if split.username or split.password:
        raise ArxivResponseError(f"Entry id URL must not contain credentials: {url!r}")
    standard_port = 80 if scheme == "http" else 443
    if port is not None and port != standard_port:
        raise ArxivResponseError(f"Entry id URL has non-standard port {port}: {url!r}")
    if split.query or split.fragment:
        raise ArxivResponseError(
            f"Entry id URL must not have query or fragment: {url!r}"
        )
    if not split.path.startswith("/abs/"):
        raise ArxivResponseError(f"Entry id path must start with /abs/: {url!r}")
    try:
        return parse_arxiv_identifier(split.path[len("/abs/") :])
    except ArxivIdentifierError as exc:
        raise ArxivResponseError(
            f"Malformed arXiv identifier in entry id: {url!r}"
        ) from exc


@dataclass(frozen=True)
class ArxivSearchRequest:
    """Explicitly bounded arXiv search query for one UTC date window and phrase/categories."""

    submitted_from: date
    submitted_to: date
    terms: str = ""
    categories: tuple[str, ...] = ()
    sort_by: str = "submittedDate"
    sort_order: str = "ascending"
    start: int = 0
    page_size: int = 100

    def __post_init__(self) -> None:
        if not isinstance(self.submitted_from, date) or not isinstance(
            self.submitted_to, date
        ):
            raise ArxivQueryError(
                "submitted_from and submitted_to must be date instances."
            )
        if self.submitted_from > self.submitted_to:
            raise ArxivQueryError(
                f"Reversed submission date window: {self.submitted_from} > {self.submitted_to}"
            )
        object.__setattr__(
            self, "terms", " ".join(self.terms.replace('"', " ").split())
        )
        normalized_categories: list[str] = []
        for category in self.categories:
            item = category.strip() if isinstance(category, str) else ""
            if not item or not _CATEGORY_PATTERN.match(item):
                raise ArxivQueryError(f"Malformed arXiv category: {category!r}")
            if item not in normalized_categories:
                normalized_categories.append(item)
        object.__setattr__(self, "categories", tuple(normalized_categories))
        if not self.terms and not self.categories:
            raise ArxivQueryError(
                "At least one search term or category must be provided."
            )
        if self.sort_by not in _SORT_BY_VALUES:
            raise ArxivQueryError(
                f"sort_by must be one of {_SORT_BY_VALUES}: {self.sort_by!r}"
            )
        if self.sort_order not in _SORT_ORDER_VALUES:
            raise ArxivQueryError(
                f"sort_order must be one of {_SORT_ORDER_VALUES}: {self.sort_order!r}"
            )
        if (
            isinstance(self.start, bool)
            or not isinstance(self.start, int)
            or self.start < 0
        ):
            raise ArxivQueryError(
                f"start must be a non-negative integer: {self.start!r}"
            )
        if (
            isinstance(self.page_size, bool)
            or not isinstance(self.page_size, int)
            or not 1 <= self.page_size <= MAX_PAGE_SIZE
        ):
            raise ArxivQueryError(
                f"page_size must be in 1..{MAX_PAGE_SIZE}: {self.page_size!r}"
            )
        if self.start + self.page_size > RETRIEVAL_CEILING:
            raise ArxivQueryError(
                f"Pagination window exceeds arXiv retrieval ceiling {RETRIEVAL_CEILING}: "
                f"start={self.start}, page_size={self.page_size}"
            )

    def search_query(self) -> str:
        parts: list[str] = []
        if self.terms:
            parts.append(f'all:"{self.terms}"')
        parts.append(
            f"submittedDate:[{self.submitted_from:%Y%m%d}0000 TO {self.submitted_to:%Y%m%d}2359]"
        )
        if self.categories:
            cats = " OR ".join(f"cat:{item}" for item in self.categories)
            parts.append(f"({cats})")
        return " AND ".join(parts)

    def to_query_params(self) -> dict[str, str]:
        return {
            "search_query": self.search_query(),
            "start": str(self.start),
            "max_results": str(self.page_size),
            "sortBy": self.sort_by,
            "sortOrder": self.sort_order,
        }

    def to_request_url(self, base_url: str = ARXIV_API_BASE_URL) -> str:
        return f"{base_url}?{urllib.parse.urlencode(self.to_query_params())}"


class PaginationAnomaly(Enum):
    """Pagination or batch consistency anomalies exposed explicitly to callers."""

    TOTAL_MISSING = "total_missing"
    TOTAL_INVALID = "total_invalid"
    START_INDEX_MISMATCH = "start_index_mismatch"
    EMPTY_PAGE_WITH_RESULTS = "empty_page_with_results"
    TRUNCATED_PAGE = "truncated_page"
    DUPLICATE_ENTRY = "duplicate_entry"
    CEILING_EXCEEDED = "ceiling_exceeded"
    RESULTS_EXCEED_TOTAL = "results_exceed_total"
    RESULTS_EXCEED_PAGE = "results_exceed_page"
    MALFORMED_ENTRY_ID = "malformed_entry_id"
    UNREQUESTED_ENTRY = "unrequested_entry"


@dataclass(frozen=True)
class ArxivPaperMeta:
    """Bibliographic metadata extracted from one arXiv Atom entry."""

    canonical_id: str
    version: int
    api_id_url: str
    title: str
    authors: tuple[str, ...]
    categories: tuple[str, ...]
    primary_category: str | None
    published: str
    updated: str
    abstract: str
    doi: str | None
    journal_ref: str | None


@dataclass(frozen=True)
class ArxivSearchPage:
    """Parsed Atom search page together with pagination anomalies."""

    request: ArxivSearchRequest
    response_url: str
    fetched_at: float
    total_results: int | None
    returned_start_index: int | None
    entries: tuple[ArxivPaperMeta, ...]
    anomalies: tuple[PaginationAnomaly, ...]

    @property
    def ceiling_exceeded(self) -> bool:
        return PaginationAnomaly.CEILING_EXCEEDED in self.anomalies

    @property
    def has_more(self) -> bool | None:
        """Return whether more pages exist, or None when coverage cannot be proven."""
        if self.total_results is None or self.anomalies:
            return None
        return self.request.start + len(self.entries) < self.total_results


@dataclass(frozen=True)
class ArxivIdLookup:
    """Per-identifier lookup status (`found`, `not_found`, or `version_mismatch`)."""

    requested: ArxivIdentifier
    status: str
    meta: ArxivPaperMeta | None = None


@dataclass(frozen=True)
class ArxivIdBatchResult:
    """Parsed identifier-batch lookup result and anomalies."""

    response_url: str
    fetched_at: float
    lookups: tuple[ArxivIdLookup, ...]
    anomalies: tuple[PaginationAnomaly, ...]


@dataclass(frozen=True)
class ArxivPdfDownload:
    """Verified fixed-version PDF downloaded from arXiv."""

    identifier: ArxivIdentifier
    final_url: str
    payload: bytes
    page_count: int
    fetched_at: float


def _parse_atom_root(payload: bytes) -> ET.Element:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ArxivResponseError(f"Response is not valid XML: {exc}") from exc
    if root.tag != _atom("feed"):
        raise ArxivResponseError(
            f"Response root element is not an Atom feed: {root.tag!r}"
        )
    return root


def _required_iso(entry: ET.Element, name: str, entry_id: str) -> str:
    raw = _normalize_space(entry.findtext(_atom(name)))
    if not raw:
        raise ArxivResponseError(f"Entry is missing {name}: {entry_id!r}")
    try:
        datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ArxivResponseError(
            f"Entry {name} is not valid ISO-8601 ({raw!r}) for {entry_id!r}"
        ) from exc
    return raw


def _parse_entry(entry: ET.Element) -> ArxivPaperMeta:
    raw_id = (entry.findtext(_atom("id")) or "").strip()
    identifier = parse_entry_id_url(raw_id)
    if identifier.version is None:
        raise ArxivResponseError(f"Entry id is missing a concrete version: {raw_id!r}")
    authors = tuple(
        name
        for name in (
            _normalize_space(author.findtext(_atom("name")))
            for author in entry.findall(_atom("author"))
        )
        if name
    )
    primary_el = entry.find(_arxiv("primary_category"))
    primary = (
        (primary_el.get("term") or "").strip() if primary_el is not None else ""
    ) or None
    categories: list[str] = [primary] if primary else []
    for cat_el in entry.findall(_atom("category")):
        term = (cat_el.get("term") or "").strip()
        if term and term not in categories:
            categories.append(term)
    return ArxivPaperMeta(
        canonical_id=identifier.canonical_id,
        version=identifier.version,
        api_id_url=raw_id,
        title=_normalize_space(entry.findtext(_atom("title"))),
        authors=authors,
        categories=tuple(categories),
        primary_category=primary,
        published=_required_iso(entry, "published", raw_id),
        updated=_required_iso(entry, "updated", raw_id),
        abstract=_normalize_space(entry.findtext(_atom("summary"))),
        doi=_normalize_space(entry.findtext(_arxiv("doi"))) or None,
        journal_ref=_normalize_space(entry.findtext(_arxiv("journal_ref"))) or None,
    )


def _parse_int_text(text: str | None) -> int | None:
    if text is None or not text.strip():
        return None
    try:
        return int(text.strip())
    except ValueError:
        return None


def _duplicate_anomalies(metas: Sequence[ArxivPaperMeta]) -> list[PaginationAnomaly]:
    seen: set[tuple[str, int]] = set()
    anomalies: list[PaginationAnomaly] = []
    for meta in metas:
        key = (meta.canonical_id, meta.version)
        if key in seen:
            if PaginationAnomaly.DUPLICATE_ENTRY not in anomalies:
                anomalies.append(PaginationAnomaly.DUPLICATE_ENTRY)
        else:
            seen.add(key)
    return anomalies


def parse_atom_search_page(
    payload: bytes,
    request: ArxivSearchRequest,
    *,
    response_url: str,
    fetched_at: float,
) -> ArxivSearchPage:
    """Parse an arXiv Atom search page and surface all pagination anomalies."""
    root = _parse_atom_root(payload)
    anomalies: list[PaginationAnomaly] = []

    total_raw = root.findtext(_opensearch("totalResults"))
    total: int | None = None
    if total_raw is None or not total_raw.strip():
        anomalies.append(PaginationAnomaly.TOTAL_MISSING)
    else:
        parsed_total = _parse_int_text(total_raw)
        if parsed_total is None or parsed_total < 0:
            anomalies.append(PaginationAnomaly.TOTAL_INVALID)
        else:
            total = parsed_total

    returned_start = _parse_int_text(root.findtext(_opensearch("startIndex")))
    if returned_start != request.start:
        anomalies.append(PaginationAnomaly.START_INDEX_MISMATCH)

    entries = tuple(_parse_entry(el) for el in root.findall(_atom("entry")))
    anomalies.extend(_duplicate_anomalies(entries))

    if total is not None and total > RETRIEVAL_CEILING:
        anomalies.append(PaginationAnomaly.CEILING_EXCEEDED)

    count = len(entries)
    if total is not None:
        if request.start + count > total:
            anomalies.append(PaginationAnomaly.RESULTS_EXCEED_TOTAL)
        expected = total - request.start
        if expected > 0 and count == 0:
            anomalies.append(PaginationAnomaly.EMPTY_PAGE_WITH_RESULTS)
        if 0 < count < request.page_size and request.start + count < total:
            anomalies.append(PaginationAnomaly.TRUNCATED_PAGE)
    if count > request.page_size:
        anomalies.append(PaginationAnomaly.RESULTS_EXCEED_PAGE)

    return ArxivSearchPage(
        request=request,
        response_url=response_url,
        fetched_at=fetched_at,
        total_results=total,
        returned_start_index=returned_start,
        entries=entries,
        anomalies=tuple(anomalies),
    )


def parse_atom_id_list(
    payload: bytes,
    requested: Sequence[ArxivIdentifier],
    *,
    response_url: str,
    fetched_at: float,
) -> ArxivIdBatchResult:
    """Parse an arXiv `id_list` Atom response preserving request order and anomalies."""
    root = _parse_atom_root(payload)
    anomalies: list[PaginationAnomaly] = []
    parsed: list[ArxivPaperMeta] = []
    for el in root.findall(_atom("entry")):
        try:
            parsed.append(_parse_entry(el))
        except ArxivResponseError:
            if PaginationAnomaly.MALFORMED_ENTRY_ID not in anomalies:
                anomalies.append(PaginationAnomaly.MALFORMED_ENTRY_ID)
    anomalies.extend(_duplicate_anomalies(parsed))

    requested_canonicals = {ident.canonical_id for ident in requested}
    if any(meta.canonical_id not in requested_canonicals for meta in parsed):
        anomalies.append(PaginationAnomaly.UNREQUESTED_ENTRY)

    lookups: list[ArxivIdLookup] = []
    for ident in requested:
        candidates = [
            meta for meta in parsed if meta.canonical_id == ident.canonical_id
        ]
        if not candidates:
            lookups.append(
                ArxivIdLookup(requested=ident, status="not_found", meta=None)
            )
            continue
        if ident.version is None:
            exact = max(candidates, key=lambda meta: meta.version)
        else:
            exact = next((m for m in candidates if m.version == ident.version), None)
        if exact is None:
            lookups.append(
                ArxivIdLookup(requested=ident, status="version_mismatch", meta=None)
            )
        else:
            lookups.append(ArxivIdLookup(requested=ident, status="found", meta=exact))

    return ArxivIdBatchResult(
        response_url=response_url,
        fetched_at=fetched_at,
        lookups=tuple(lookups),
        anomalies=tuple(anomalies),
    )


@dataclass(frozen=True)
class TransportResponse:
    """Single-hop HTTP response returned without automatic redirect following."""

    status_code: int
    headers: dict[str, str]
    body: bytes
    request_url: str
    final_url: str


class Transport(Protocol):
    """Injectable single-hop HTTP transport interface."""

    def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> TransportResponse: ...


def parse_retry_after(value: str | None, *, now: float) -> float | None:
    """Parse Retry-After delay seconds or HTTP-date into non-negative seconds from now."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    seconds = parsed.timestamp() - now
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def read_bounded(
    stream,
    *,
    url: str,
    max_bytes: int,
    content_length: int | None = None,
) -> bytes:
    """Read a response stream with byte ceiling and Content-Length verification."""
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive integer: {max_bytes!r}")
    if content_length is not None and content_length > max_bytes:
        raise ArxivResponseSizeError(
            f"Declared Content-Length {content_length} exceeds limit {max_bytes}: {url}",
            url=url,
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ArxivResponseSizeError(
                f"Response body exceeded byte limit {max_bytes}: {url}", url=url
            )
        chunks.append(chunk)
    if content_length is not None and total != content_length:
        raise ArxivConnectionError(
            f"Transfer truncated: declared {content_length} bytes, received {total}: {url}",
            url=url,
        )
    return b"".join(chunks)


def _host_matches(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    return any(
        host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts
    )


def _require_safe_outgoing_url(url: str, allowed_hosts: tuple[str, ...]) -> str:
    if not url or any(ch.isspace() for ch in url):
        raise ArxivTransportError(f"Rejected empty or whitespace URL: {url!r}", url=url)
    try:
        split = urllib.parse.urlsplit(url)
        port = split.port
    except ValueError as exc:
        raise ArxivTransportError(f"Malformed outgoing URL: {url!r}", url=url) from exc
    problems: list[str] = []
    if split.scheme != "https":
        problems.append(f"scheme {split.scheme!r} is not https")
    if split.username or split.password:
        problems.append("URL contains credentials")
    host = (split.hostname or "").lower()
    if not host or not _host_matches(host, allowed_hosts):
        problems.append(f"host {host!r} is not in allowed hosts {allowed_hosts}")
    if port is not None and port != 443:
        problems.append(f"port {port} is non-standard (only default or 443 allowed)")
    if split.fragment:
        problems.append("URL contains a fragment")
    if problems:
        raise ArxivTransportError(
            f"Rejected outgoing URL ({'; '.join(problems)}): {url}", url=url
        )
    return url


def _error_class_for_status(status: int) -> type[ArxivHttpError]:
    if status in (401, 403):
        return ArxivAuthError
    if status == 429:
        return ArxivRateLimitedError
    if 500 <= status <= 599:
        return ArxivServerError
    return ArxivHttpError


class RequestsTransport:
    """Single-hop requests transport with disabled redirects and bounded raw reads."""

    def __init__(
        self,
        *,
        default_timeout: float = DEFAULT_TIMEOUT,
        default_max_bytes: int = API_MAX_RESPONSE_BYTES,
    ) -> None:
        self.default_timeout = float(default_timeout)
        self.default_max_bytes = int(default_max_bytes)

    def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> TransportResponse:
        effective_timeout = self.default_timeout if timeout is None else float(timeout)
        effective_max = self.default_max_bytes if max_bytes is None else int(max_bytes)
        request_headers = {
            **requests.utils.default_headers(),
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            **dict(headers or {}),
        }
        prepared = requests.Request("GET", url, headers=request_headers).prepare()
        try:
            with requests.Session() as session:
                settings = session.merge_environment_settings(
                    prepared.url, {}, True, None, None
                )
                with session.get_adapter(prepared.url).send(
                    prepared, timeout=effective_timeout, **settings
                ) as response:
                    status = response.status_code
                    hs = {k.lower(): v for k, v in response.headers.items()}
                    if status in REDIRECT_STATUSES:
                        body = b""
                    elif status >= 400:
                        try:
                            preview = response.raw.read(
                                _PREVIEW_LIMIT, decode_content=False
                            )
                        except Exception:  # noqa: BLE001 - preserve HTTP status and headers
                            preview = b""
                        snippet = preview.decode("utf-8", errors="replace").strip()
                        message = f"HTTP {status}: {url}"
                        if snippet:
                            message += f" ({snippet[:200]})"
                        raise _error_class_for_status(status)(
                            message,
                            url=url,
                            status_code=status,
                            headers=hs,
                            body=preview,
                        )
                    else:
                        response.raw.decode_content = False
                        length = hs.get("content-length", "").strip()
                        body = read_bounded(
                            response.raw,
                            url=url,
                            max_bytes=effective_max,
                            content_length=int(length) if length.isdigit() else None,
                        )
                    return TransportResponse(
                        status_code=status,
                        headers=hs,
                        body=body,
                        request_url=url,
                        final_url=str(response.url),
                    )
        except ArxivTransportError:
            raise
        except (requests.exceptions.Timeout, RawReadTimeoutError, TimeoutError) as exc:
            raise ArxivTimeoutError(f"Request timed out: {url}", url=url) from exc
        except (requests.exceptions.RequestException, RawHTTPError, OSError) as exc:
            raise ArxivConnectionError(
                f"Connection or read failed ({exc}): {url}", url=url
            ) from exc


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff and wait ceiling for transient arXiv failures."""

    max_attempts: int = 3
    backoff_base: float = 3.0
    backoff_cap: float = 60.0
    max_retry_wait: float = 300.0

    def __post_init__(self) -> None:
        if not 1 <= int(self.max_attempts) <= 10:
            raise ValueError(f"max_attempts must be in 1..10: {self.max_attempts!r}")
        if not 0.0 <= float(self.backoff_base) <= float(self.backoff_cap):
            raise ValueError(f"Invalid backoff_base {self.backoff_base!r}")
        if float(self.backoff_cap) <= 0:
            raise ValueError(f"backoff_cap must be positive: {self.backoff_cap!r}")
        if float(self.max_retry_wait) <= 0:
            raise ValueError(
                f"max_retry_wait must be positive: {self.max_retry_wait!r}"
            )

    def backoff_seconds(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1: {attempt!r}")
        return min(self.backoff_base * (2 ** (attempt - 1)), self.backoff_cap)


def _is_retryable(exc: ArxivTransportError) -> bool:
    return isinstance(
        exc,
        (
            ArxivTimeoutError,
            ArxivConnectionError,
            ArxivRateLimitedError,
            ArxivServerError,
        ),
    )


class ArxivHttpClient:
    """Throttled arXiv HTTP client with per-hop allowlisting and bounded retries."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        gate: RateLimitGate | None = None,
        retry_policy: RetryPolicy | None = None,
        clock: Clock | None = None,
        allowed_hosts: tuple[str, ...] = ARXIV_ALLOWED_HOSTS,
        max_redirect_hops: int = MAX_REDIRECT_HOPS,
    ) -> None:
        self._transport: Transport = (
            transport if transport is not None else RequestsTransport()
        )
        self._gate = (
            gate if gate is not None else RateLimitGate(default_rate_gate_state_path())
        )
        self.retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self.allowed_hosts = tuple(allowed_hosts)
        if not self.allowed_hosts:
            raise ValueError("allowed_hosts cannot be empty.")
        if not 0 <= int(max_redirect_hops) <= 20:
            raise ValueError(
                f"max_redirect_hops must be in 0..20: {max_redirect_hops!r}"
            )
        self.max_redirect_hops = int(max_redirect_hops)

    @property
    def gate(self) -> RateLimitGate:
        return self._gate

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> TransportResponse:
        """GET a URL with per-hop HTTPS/host validation, shared throttling, and retries."""
        current = _require_safe_outgoing_url(url, self.allowed_hosts)
        hops = 0
        while True:
            response = self._fetch_hop(
                current, headers=headers, timeout=timeout, max_bytes=max_bytes
            )
            if response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    raise ArxivTransportError(
                        f"Redirect response is missing Location header: {current}",
                        url=current,
                    )
                hops += 1
                if hops > self.max_redirect_hops:
                    raise ArxivTransportError(
                        f"Redirect hops exceeded limit {self.max_redirect_hops}: {location}",
                        url=current,
                    )
                target = urllib.parse.urljoin(current, location)
                current = _require_safe_outgoing_url(target, self.allowed_hosts)
                continue
            return response

    def _fetch_hop(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None,
        timeout: float | None,
        max_bytes: int | None,
    ) -> TransportResponse:
        policy = self.retry_policy
        for attempt in range(1, policy.max_attempts + 1):
            wait: float | None = None
            with self._gate.transfer(max_wait=policy.max_retry_wait) as lease:
                try:
                    response = self._transport.fetch(
                        url, headers=headers, timeout=timeout, max_bytes=max_bytes
                    )
                except ArxivTransportError as exc:
                    retry_after: float | None = None
                    if isinstance(exc, ArxivHttpError):
                        retry_after = parse_retry_after(
                            exc.headers.get("retry-after"), now=self._clock.now()
                        )
                    if retry_after is not None and retry_after > 0:
                        lease.record_cooldown(self._clock.now() + retry_after)
                    if not _is_retryable(exc) or attempt >= policy.max_attempts:
                        raise
                    wait = max(retry_after or 0.0, policy.backoff_seconds(attempt))
                    if wait > policy.max_retry_wait:
                        raise
                else:
                    retry_after = parse_retry_after(
                        response.headers.get("retry-after"), now=self._clock.now()
                    )
                    if retry_after is not None and retry_after > 0:
                        lease.record_cooldown(self._clock.now() + retry_after)
                    return response
            if wait is not None:
                self._clock.sleep(wait)
        raise AssertionError("Unreachable retry loop exit.")


def _require_atom_response(response: TransportResponse) -> None:
    content_type = response.headers.get("content-type", "")
    media = content_type.split(";", 1)[0].strip().lower() if content_type else ""
    if media in ("text/html", "application/xhtml+xml"):
        raise ArxivResponseError(
            f"arXiv API returned HTML instead of Atom ({media}): {response.final_url}"
        )
    if not response.body:
        raise ArxivResponseError(
            f"arXiv API returned an empty body: {response.final_url}"
        )


def _require_request_url_bound(url: str) -> None:
    size = len(url.encode("utf-8"))
    if size > MAX_REQUEST_URL_BYTES:
        raise ArxivQueryError(
            f"Request URL length {size} exceeds {MAX_REQUEST_URL_BYTES}-byte limit."
        )


class ArxivApiService:
    """High-level arXiv search, metadata lookup, and fixed-version PDF download service."""

    def __init__(
        self,
        client: ArxivHttpClient | None = None,
        *,
        api_base_url: str = ARXIV_API_BASE_URL,
        pdf_base_url: str = ARXIV_PDF_BASE_URL,
        clock: Clock | None = None,
    ) -> None:
        self._client = client if client is not None else ArxivHttpClient()
        self._api_base_url = api_base_url
        self._pdf_base_url = pdf_base_url.rstrip("/") + "/"
        self._clock: Clock = clock if clock is not None else SystemClock()

    @property
    def client(self) -> ArxivHttpClient:
        return self._client

    def search(self, request: ArxivSearchRequest) -> ArxivSearchPage:
        """Execute one explicitly bounded arXiv search page query."""
        url = request.to_request_url(self._api_base_url)
        _require_request_url_bound(url)
        response = self._client.get(
            url, timeout=API_TIMEOUT, max_bytes=API_MAX_RESPONSE_BYTES
        )
        _require_atom_response(response)
        return parse_atom_search_page(
            response.body,
            request,
            response_url=response.final_url,
            fetched_at=self._clock.now(),
        )

    def metadata_by_ids(
        self, identifiers: Sequence[ArxivIdentifier | str]
    ) -> ArxivIdBatchResult:
        """Query metadata for explicit arXiv identifiers (up to MAX_ID_LIST_LENGTH)."""
        parsed = tuple(
            parse_arxiv_identifier(item) if isinstance(item, str) else item
            for item in identifiers
        )
        if not parsed:
            raise ArxivQueryError("At least one arXiv identifier is required.")
        if len(parsed) > MAX_ID_LIST_LENGTH:
            raise ArxivQueryError(
                f"Identifier batch size {len(parsed)} exceeds limit {MAX_ID_LIST_LENGTH}."
            )
        params = {
            "id_list": ",".join(item.versioned_id for item in parsed),
            "max_results": str(len(parsed)),
        }
        url = f"{self._api_base_url}?{urllib.parse.urlencode(params)}"
        _require_request_url_bound(url)
        response = self._client.get(
            url, timeout=API_TIMEOUT, max_bytes=API_MAX_RESPONSE_BYTES
        )
        _require_atom_response(response)
        return parse_atom_id_list(
            response.body,
            parsed,
            response_url=response.final_url,
            fetched_at=self._clock.now(),
        )

    def download_pdf(self, identifier: ArxivIdentifier | str) -> ArxivPdfDownload:
        """Download and validate an explicitly pinned arXiv PDF version."""
        ident = (
            parse_arxiv_identifier(identifier)
            if isinstance(identifier, str)
            else identifier
        )
        if ident.version is None:
            raise ArxivIdentifierError(
                f"PDF download requires a pinned arXiv version: {ident.canonical_id!r}"
            )
        url = self._pdf_base_url + ident.versioned_id
        _require_request_url_bound(url)
        response = self._client.get(
            url,
            headers={"Accept": "application/pdf"},
            timeout=PDF_TIMEOUT,
            max_bytes=PDF_MAX_RESPONSE_BYTES,
        )
        final = urllib.parse.urlsplit(response.final_url)
        path = urllib.parse.unquote(final.path).removesuffix(".pdf")
        if (
            final.scheme != "https"
            or (final.hostname or "").lower() not in self._client.allowed_hosts
            or final.port not in (None, 443)
            or final.username
            or final.password
            or final.query
            or final.fragment
            or path != "/pdf/" + ident.versioned_id
        ):
            raise ArxivPdfError(
                f"Final PDF URL {response.final_url!r} does not match pinned version "
                f"{ident.versioned_id!r}."
            )
        try:
            page_count = validate_pdf_bytes(response.body)
        except PdfValidationError as exc:
            raise ArxivPdfError(str(exc)) from exc
        return ArxivPdfDownload(
            identifier=ident,
            final_url=response.final_url,
            payload=response.body,
            page_count=page_count,
            fetched_at=self._clock.now(),
        )
