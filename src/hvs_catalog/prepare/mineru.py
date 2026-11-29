"""MinerU v4 cloud batch client, ZIP mapper, and offline PreparedPaper packager."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import urllib.parse
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import requests

from ..storage import (
    LoadedPreparedPaper,
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    write_prepared_paper,
)
from ._io import atomic_write_json, monotonic_now
from .pdf import MAX_PDF_BYTES, MAX_PDF_PAGES, image_media_type, validate_pdf_bytes
from .rate_limit import Clock, SystemClock

MINERU_API_URL = "https://mineru.net/api/v4"
MAX_MINERU_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_MINERU_BATCH_SIZE = 50
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_POLL_TIMEOUT = 3600.0
_RATE_LIMIT_RETRY_SLEEP = 60.0
_MAX_ZIP_MEMBERS = 10_000
_KNOWN_REMOTE_STATES = frozenset(
    {"done", "failed", "waiting-file", "pending", "running", "converting"}
)
_INLINE_CONTENT_TYPES = frozenset(
    {"text", "inline_equation", "link", "citation", "inline_code"}
)
_DROPPED_CONTENT_TYPES = frozenset({"chart_body", "image_body"})


class MinerUError(ValueError):
    """Raised on MinerU credential, network, batch, or archive errors."""


class MinerUUnknownBatchError(MinerUError):
    """Raised when a prior batch creation outcome is unknown and must not be resubmitted."""

    def __init__(self, message: str, *, state_file: Path) -> None:
        super().__init__(message)
        self.state_file = state_file


class MinerUPreviousFailureError(MinerUError):
    """Raised when an earlier MinerU attempt failed and retry_failed was not requested."""


class _RateLimitRejection(MinerUError):
    """Internal signal that HTTP 429 confirmed no remote batch was created."""


def _require_https_url(url: str, *, label: str) -> str:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise MinerUError(f"MinerU {label} URL is empty or invalid.")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise MinerUError(f"MinerU {label} URL cannot be parsed.") from None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise MinerUError(f"MinerU {label} URL must use HTTPS.")
    if parsed.username or parsed.password:
        raise MinerUError(f"MinerU {label} URL must not contain credentials.")
    return url


@dataclass(frozen=True)
class MinerUConfig:
    """Explicit MinerU v4 cloud parsing configuration (defaults to highest-accuracy vlm)."""

    api_url: str = MINERU_API_URL
    model_version: str = "vlm"
    language: str = "en"
    enable_formula: bool = True
    enable_table: bool = True
    is_ocr: bool = False

    def __post_init__(self) -> None:
        _require_https_url(self.api_url, label="API")

    def as_record(self) -> dict[str, Any]:
        """Return a JSON-serializable parser fingerprint stored in prepared.json."""
        return {
            "name": "mineru-v4",
            "api_url": self.api_url.rstrip("/"),
            "model_version": self.model_version,
            "is_ocr": self.is_ocr,
            "enable_formula": self.enable_formula,
            "enable_table": self.enable_table,
            "language": self.language,
        }


@dataclass(frozen=True)
class MappedMinerUResult:
    """Verified blocks, image payloads, and non-blocking issues mapped from a MinerU ZIP."""

    blocks: list[PreparedBlock]
    images: dict[str, bytes]
    preparation_issues: list[str]
    markdown: str
    page_count: int


@dataclass(frozen=True)
class MinerUHttpResponse:
    """Bounded single-hop HTTP response for MinerU API and file transfers."""

    status_code: int
    body: bytes


class MinerUHttp(Protocol):
    """Injectable HTTP adapter for offline testing of MinerU v4 batch workflows."""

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
    ) -> MinerUHttpResponse: ...


class RequestsMinerUHttp:
    """Production requests adapter for MinerU v4 API and object-storage transfers."""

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
        try:
            with requests.request(
                method,
                url,
                headers=headers,
                json=json_body,
                data=io.BytesIO(data) if data is not None else None,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            ) as response:
                parts: list[bytes] = []
                size = 0
                if method != "PUT" or response.status_code >= 400:
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > max_bytes:
                            raise MinerUError("MinerU response exceeds size limit.")
                        parts.append(chunk)
                return MinerUHttpResponse(
                    status_code=response.status_code,
                    body=b"".join(parts),
                )
        except MinerUError:
            raise
        except requests.RequestException as exc:
            # Never include exception details that might contain tokens or signed URLs.
            raise MinerUError(
                f"MinerU HTTP request failed ({method}, {type(exc).__name__})."
            ) from None


def resolve_mineru_token(
    *,
    token: str | None = None,
    env_file: Path | None = None,
    api_key_file: Path | None = None,
) -> str:
    """Resolve MinerU bearer token: explicit > process env > key file > env file."""
    env_values: dict[str, str] = {}
    if env_file is not None:
        path = Path(env_file)
        if not path.is_file():
            raise MinerUError(f"MinerU env file does not exist: {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(
                r"^\s*(?:export\s+)?(MINERU_TOKEN|MINERU_API_KEY)\s*=\s*(.*)$", line
            )
            if match:
                parts = shlex.split(match.group(2), comments=True)
                if len(parts) != 1:
                    raise MinerUError("Invalid MinerU credential file syntax.")
                env_values[match.group(1)] = parts[0]

    file_token = ""
    if api_key_file is not None:
        path = Path(api_key_file)
        if not path.is_file():
            raise MinerUError(f"MinerU API key file does not exist: {path}")
        file_token = path.read_text(encoding="utf-8").strip()

    resolved = (
        token
        or os.environ.get("MINERU_TOKEN")
        or os.environ.get("MINERU_API_KEY")
        or file_token
        or env_values.get("MINERU_TOKEN")
        or env_values.get("MINERU_API_KEY")
        or ""
    )
    if not resolved or any(ch.isspace() for ch in resolved):
        raise MinerUError(
            "Configure MINERU_TOKEN or pass an explicit MinerU credential file."
        )
    return resolved


def _block_text(value: Any) -> str:
    """Extract author text, math, and table HTML while dropping AI image descriptions."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_block_text(item) for item in value]
        inline = all(
            isinstance(item, dict) and item.get("type") in _INLINE_CONTENT_TYPES
            for item in value
        )
        return ("" if inline else "\n").join(parts)
    if isinstance(value, dict):
        if value.get("type") in _DROPPED_CONTENT_TYPES:
            return ""
        return _block_text(value.get("content", ""))
    raise MinerUError("Unsupported MinerU content value.")


def _checked_bbox(bbox: Any) -> list[float]:
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1
            for v in bbox
        )
        or not (bbox[0] < bbox[2] and bbox[1] < bbox[3])
    ):
        raise MinerUError("PDF block lacks a valid normalized bounding box.")
    return bbox


def _layout_document(layout: dict[str, Any]) -> dict[str, Any]:
    """Convert official MinerU `pdf_info` layout JSON to normalized page blocks."""
    try:
        pages: list[dict[str, Any]] = []
        for page in layout["pdf_info"]:
            width, height = page["page_size"]
            if width <= 0 or height <= 0:
                raise MinerUError("Invalid MinerU page size.")

            def _convert(
                block: dict[str, Any], w: float = width, h: float = height
            ) -> dict[str, Any]:
                bbox = block["bbox"]
                node: dict[str, Any] = {
                    "type": block["type"],
                    "bbox": [bbox[0] / w, bbox[1] / h, bbox[2] / w, bbox[3] / h],
                }
                if "blocks" in block:
                    node["content"] = [_convert(child) for child in block["blocks"]]
                else:
                    lines: list[str] = []
                    for line in block.get("lines", []):
                        spans = line.get("spans", [])
                        lines.append(
                            "".join(
                                span.get("html", span.get("content", ""))
                                for span in spans
                            )
                        )
                        for span in spans:
                            if span.get("image_path"):
                                node.setdefault("image_paths", []).append(
                                    span["image_path"]
                                )
                    node["content"] = "\n".join(lines)
                return node

            blocks: list[dict[str, Any]] = []
            for index, block in enumerate(page.get("para_blocks", [])):
                node = _convert(block)
                node["index"] = index
                blocks.append(node)
            pages.append({"page_idx": page["page_idx"], "blocks": blocks})
        return {"pages": pages, "is_full_document": True}
    except MinerUError:
        raise
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise MinerUError(f"Malformed MinerU layout structure: {exc}") from exc


def _normalize_image_dest(
    zip_path: str, block_id: str, idx: int, used: set[str]
) -> str:
    pure = PurePosixPath(zip_path)
    candidate = (
        zip_path
        if pure.parts[0] == "images" and len(pure.parts) >= 2
        else f"images/{zip_path}"
    )
    if candidate not in used:
        return candidate
    base = pure.name
    disambiguated = f"images/{block_id}-{idx}-{base}"
    suffix = 1
    while disambiguated in used:
        disambiguated = f"images/{block_id}-{idx}-{suffix}-{base}"
        suffix += 1
    return disambiguated


def parse_mineru_zip(payload: bytes, page_count: int) -> MappedMinerUResult:
    """Safely inspect an official MinerU ZIP and map blocks, images, and warnings."""
    if len(payload) > MAX_MINERU_OUTPUT_BYTES:
        raise MinerUError("MinerU output exceeds the size limit.")
    try:
        archive_ctx = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise MinerUError(f"Invalid MinerU ZIP archive: {exc}") from exc

    with archive_ctx as archive:
        members = archive.infolist()
        if (
            len(members) > _MAX_ZIP_MEMBERS
            or sum(m.file_size for m in members) > MAX_MINERU_OUTPUT_BYTES
        ):
            raise MinerUError("MinerU archive exceeds extraction limits.")
        names = [m.filename for m in members]
        if len(set(names)) != len(names) or any(
            PurePosixPath(n).is_absolute()
            or ".." in PurePosixPath(n).parts
            or "\\" in n
            for n in names
        ):
            raise MinerUError("Invalid MinerU archive member names.")
        name_set = set(names)
        json_names = [
            n
            for n in names
            if n.endswith(("layout.json", "middle.json", "middle_json.json"))
        ]
        md_names = [n for n in names if n.endswith(".md")]
        if len(json_names) != 1 or len(md_names) != 1:
            raise MinerUError(
                "MinerU export must contain exactly one layout JSON and one Markdown file."
            )
        try:
            document = json.loads(archive.read(json_names[0]))
            markdown = archive.read(md_names[0]).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise MinerUError(
                f"Unreadable MinerU layout JSON or Markdown: {exc}"
            ) from exc

        if not isinstance(document, dict):
            raise MinerUError("MinerU layout JSON must be an object.")
        if "pdf_info" in document:
            document = _layout_document(document)
        elif document.get("schema") != "docvortex.middle":
            raise MinerUError("Unsupported MinerU document schema.")

        preparation_issues: list[str] = []
        if not markdown.strip():
            preparation_issues.append("Official Markdown is empty.")
        for md_img in re.findall(r"!\[[^\]]*\]\(([^\s)]+)", markdown):
            if (
                not md_img.startswith(("https://", "http://", "data:"))
                and md_img not in name_set
            ):
                preparation_issues.append(
                    f"Markdown image is absent from its archive: {md_img}."
                )

        zip_image_cache: dict[str, tuple[bytes, str, str]] = {}

        def _collect_image_paths(node: Any) -> list[str]:
            if isinstance(node, list):
                return [p for child in node for p in _collect_image_paths(child)]
            if not isinstance(node, dict):
                return []
            raw_paths = list(node.get("image_paths", []))
            if node.get("image_path"):
                raw_paths.append(node["image_path"])
            found: list[str] = []
            for img_path in raw_paths:
                resolved = img_path
                if resolved not in name_set and f"images/{resolved}" in name_set:
                    resolved = f"images/{resolved}"
                if resolved not in name_set:
                    msg = f"Parser image is absent from its archive: {img_path}."
                    if msg not in preparation_issues:
                        preparation_issues.append(msg)
                    continue
                if resolved not in zip_image_cache:
                    raw_img = archive.read(resolved)
                    try:
                        media_type = image_media_type(raw_img)
                    except ValueError as exc:
                        raise MinerUError(str(exc)) from exc
                    zip_image_cache[resolved] = (
                        raw_img,
                        media_type,
                        hashlib.sha256(raw_img).hexdigest(),
                    )
                found.append(resolved)
            return [*found, *_collect_image_paths(node.get("content", []))]

        blocks: list[PreparedBlock] = []
        image_payloads: dict[str, bytes] = {}
        used_image_paths: set[str] = set()
        seen_pages: set[int] = set()

        pages_list = document.get("pages")
        if not isinstance(pages_list, list):
            raise MinerUError("MinerU document is missing a valid pages list.")

        for page in pages_list:
            if not isinstance(page, dict):
                raise MinerUError("Invalid page entry in MinerU layout.")
            page_idx = page.get("page_idx")
            if isinstance(page_idx, bool) or not isinstance(page_idx, int):
                raise MinerUError("Invalid PDF page index in parser output.")
            number = page_idx + 1
            if number in seen_pages or not 1 <= number <= page_count:
                raise MinerUError("Invalid or duplicate PDF page in parser output.")
            seen_pages.add(number)

            seen_indices: set[int] = set()
            page_has_block = False
            for block in page.get("blocks", []):
                if not isinstance(block, dict):
                    raise MinerUError("Invalid block entry in MinerU layout.")
                index = block.get("index")
                _checked_bbox(block.get("bbox"))
                if (
                    isinstance(index, bool)
                    or not isinstance(index, int)
                    or index < 0
                    or index in seen_indices
                ):
                    raise MinerUError("Invalid or duplicate PDF block index.")
                seen_indices.add(index)

                text = _block_text(block).strip()
                zip_paths = list(dict.fromkeys(_collect_image_paths(block)))
                if not text and not zip_paths:
                    continue

                block_id = f"p{number}-b{index}"
                block_images: list[PreparedImage] = []
                for img_i, zp in enumerate(zip_paths):
                    raw_img, media_type, digest = zip_image_cache[zp]
                    dest = _normalize_image_dest(zp, block_id, img_i, used_image_paths)
                    used_image_paths.add(dest)
                    image_payloads[dest] = raw_img
                    block_images.append(
                        PreparedImage(path=dest, sha256=digest, media_type=media_type)
                    )

                block_type = str(block.get("type") or "").strip()
                if not block_type:
                    raise MinerUError(f"Missing block type on {block_id}.")
                blocks.append(
                    PreparedBlock(
                        page=number,
                        block_id=block_id,
                        block_type=block_type,
                        text=text,
                        images=block_images,
                    )
                )
                page_has_block = True

            if not page_has_block:
                preparation_issues.append(
                    f"No readable content was returned for PDF page {number}."
                )

    missing = sorted(set(range(1, page_count + 1)) - seen_pages)
    if missing:
        preparation_issues.append(f"Parser omitted PDF pages: {missing}.")
    if document.get("is_full_document") is not True:
        preparation_issues.append("Parser did not declare a full-document result.")
    if not blocks:
        raise MinerUError("PDF parser returned no readable content.")

    return MappedMinerUResult(
        blocks=blocks,
        images=image_payloads,
        preparation_issues=preparation_issues,
        markdown=markdown,
        page_count=page_count,
    )


def prepare_from_mineru_zip(
    target_dir: Path,
    *,
    pdf_bytes: bytes,
    mineru_zip: bytes,
    metadata: PreparedMetadata,
    parser_info: dict[str, Any] | None = None,
) -> LoadedPreparedPaper:
    """Offline-validate a fixed PDF and MinerU ZIP and atomically publish PreparedPaper."""
    page_count = validate_pdf_bytes(pdf_bytes)
    mapped = parse_mineru_zip(mineru_zip, page_count)
    document = PreparedDocument(
        arxiv_id=metadata.arxiv_id,
        arxiv_version=metadata.arxiv_version,
        pdf_sha256=metadata.pdf_sha256,
        parser=dict(parser_info or {}),
        preparation_issues=list(mapped.preparation_issues),
        blocks=mapped.blocks,
    )
    return write_prepared_paper(
        target_dir,
        pdf_bytes=pdf_bytes,
        metadata=metadata,
        document=document,
        images=mapped.images,
        mineru_zip=mineru_zip,
    )


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class MinerUClient:
    """Resumable MinerU v4 cloud batch client persisting state as flat atomic JSON files."""

    def __init__(
        self,
        state_dir: Path,
        *,
        config: MinerUConfig | None = None,
        token: str | None = None,
        env_file: Path | None = None,
        api_key_file: Path | None = None,
        http: MinerUHttp | None = None,
        clock: Clock | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout_seconds: float = DEFAULT_POLL_TIMEOUT,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.config = config if config is not None else MinerUConfig()
        self._explicit_token = token
        self._env_file = env_file
        self._api_key_file = api_key_file
        self._http: MinerUHttp = http if http is not None else RequestsMinerUHttp()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self.poll_interval = float(poll_interval)
        self.timeout_seconds = float(timeout_seconds)

    def _token(self) -> str:
        return resolve_mineru_token(
            token=self._explicit_token,
            env_file=self._env_file,
            api_key_file=self._api_key_file,
        )

    def _api(
        self,
        method: str,
        path: str,
        token: str,
        *,
        rate_limit_retry: bool = True,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = _require_https_url(self.config.api_url.rstrip("/") + path, label="API")
        response = self._http.request(
            method,
            url,
            headers={"Authorization": f"Bearer {token}"},
            json_body=json_body,
            timeout=(30, 120),
            max_bytes=MAX_MINERU_OUTPUT_BYTES,
        )
        if response.status_code == 429:
            if rate_limit_retry:
                self._clock.sleep(_RATE_LIMIT_RETRY_SLEEP)
                return self._api(
                    method,
                    path,
                    token,
                    rate_limit_retry=False,
                    json_body=json_body,
                )
            raise _RateLimitRejection("MinerU API HTTP 429.")
        if not 200 <= response.status_code < 300:
            raise MinerUError(f"MinerU API HTTP {response.status_code}.")
        try:
            parsed = json.loads(response.body)
        except ValueError:
            raise MinerUError("MinerU API returned invalid JSON.") from None
        if not isinstance(parsed, dict) or parsed.get("code") != 0:
            raise MinerUError("MinerU API rejected request.")
        if not isinstance(parsed.get("data"), dict):
            raise MinerUError("MinerU API response data is missing.")
        return parsed["data"]

    def _transfer(
        self, method: str, url: str, *, payload: bytes | None = None
    ) -> bytes:
        checked_url = _require_https_url(url, label="transfer")
        response = self._http.request(
            method,
            checked_url,
            data=payload,
            timeout=(120 if method == "PUT" else 30, 120),
            max_bytes=MAX_MINERU_OUTPUT_BYTES,
        )
        if not 200 <= response.status_code < 300:
            raise MinerUError(f"MinerU file transfer HTTP {response.status_code}.")
        return response.body if method == "GET" else b""

    def _load_existing_batches(self) -> list[tuple[Path, dict[str, Any]]]:
        if not self.state_dir.is_dir():
            return []
        found: list[tuple[Path, dict[str, Any]]] = []
        for path in sorted(self.state_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise MinerUError(
                    f"Corrupt MinerU batch state file {path}: {exc}"
                ) from exc
            if isinstance(data, dict) and isinstance(data.get("files"), list):
                found.append((path, data))
        return found

    def _find_batch_for_input(
        self,
        batches: list[tuple[Path, dict[str, Any]]],
        *,
        path_str: str,
        pdf_sha256: str,
        pages: int,
        parser_record: dict[str, Any],
    ) -> tuple[Path, dict[str, Any], dict[str, Any]] | None:
        for batch_file, state in reversed(batches):
            if state.get("parser") != parser_record:
                continue
            outcomes = state.get("outcomes", {})
            for entry in state["files"]:
                if (
                    entry.get("path") == path_str
                    and entry.get("pdf_sha256") == pdf_sha256
                    and entry.get("pages") == pages
                    and outcomes.get(entry["data_id"]) != "superseded"
                ):
                    return batch_file, state, entry
        return None

    def parse_batch(
        self,
        inputs: Sequence[tuple[Path, int]],
        *,
        retry_failed: bool = False,
    ) -> dict[Path, tuple[bytes, MappedMinerUResult] | Exception]:
        """Submit or resume PDFs in <=50-file cloud batches with per-paper isolation."""
        pending = list(
            dict.fromkeys((Path(p).resolve(), int(pages)) for p, pages in inputs)
        )
        if not pending:
            return {}

        requested_paths = {p for p, _ in pending}
        results: dict[Path, tuple[bytes, MappedMinerUResult] | Exception] = {}
        parser_record = self.config.as_record()
        existing_batches = self._load_existing_batches()

        fresh: list[tuple[Path, int, str]] = []
        known_batches: dict[Path, dict[str, Any]] = {}

        for path, pages in pending:
            try:
                payload = path.read_bytes()
            except OSError as exc:
                results[path] = MinerUError(f"Cannot read PDF before upload: {exc}")
                continue
            if not 1 <= pages <= MAX_PDF_PAGES or len(payload) > MAX_PDF_BYTES:
                results[path] = MinerUError(
                    f"Fixed PDF exceeds MinerU limits ({MAX_PDF_BYTES} bytes, {MAX_PDF_PAGES} pages)."
                )
                continue
            pdf_sha256 = hashlib.sha256(payload).hexdigest()
            match = self._find_batch_for_input(
                existing_batches,
                path_str=str(path),
                pdf_sha256=pdf_sha256,
                pages=pages,
                parser_record=parser_record,
            )
            if match is None:
                fresh.append((path, pages, pdf_sha256))
                continue

            batch_file, state, entry = match
            if "batch_id" not in state and state.get("creation_started"):
                results[path] = MinerUUnknownBatchError(
                    f"MinerU batch creation outcome is unknown; do not resubmit. "
                    f"Verify in your MinerU dashboard and remove {batch_file} to retry.",
                    state_file=batch_file,
                )
                continue

            outcome = state.get("outcomes", {}).get(entry["data_id"])
            if outcome == "failed":
                if not retry_failed:
                    results[path] = MinerUPreviousFailureError(
                        "Previous MinerU parse failed; pass retry_failed to resubmit."
                    )
                    continue
                state.setdefault("outcomes", {})[entry["data_id"]] = "superseded"
                atomic_write_json(batch_file, state)
                fresh.append((path, pages, pdf_sha256))
                continue

            known_batches[batch_file] = state

        if not known_batches and not fresh:
            return results
        token = self._token()

        work_items: list[tuple[Path, dict[str, Any]]] = list(known_batches.items())
        for start in range(0, len(fresh), MAX_MINERU_BATCH_SIZE):
            chunk = fresh[start : start + MAX_MINERU_BATCH_SIZE]
            entries = [
                {
                    "data_id": f"{sha}-{idx}",
                    "pdf_sha256": sha,
                    "pages": pages,
                    "path": str(path),
                }
                for idx, (path, pages, sha) in enumerate(chunk)
            ]
            batch_hash = _canonical_sha256([entries, parser_record])
            batch_file = self.state_dir / f"{batch_hash}.json"
            attempt_suffix = 1
            while batch_file.exists():
                batch_hash = _canonical_sha256([entries, parser_record, attempt_suffix])
                batch_file = self.state_dir / f"{batch_hash}.json"
                attempt_suffix += 1
            work_items.append(
                (
                    batch_file,
                    {
                        "parser": parser_record,
                        "files": entries,
                        "outcomes": {},
                    },
                )
            )

        # Two-phase execution: create & upload all batches before polling any queue.
        for stage_only in (True, False):
            for batch_file, state in work_items:
                active_entries = [
                    e
                    for e in state["files"]
                    if Path(e["path"]) in requested_paths
                    and Path(e["path"]) not in results
                    and state.get("outcomes", {}).get(e["data_id"]) != "superseded"
                ]
                if not active_entries:
                    continue
                try:
                    self._advance_batch(
                        batch_file,
                        state,
                        token,
                        requested_paths,
                        results,
                        stage_only=stage_only,
                    )
                except MinerUError as exc:
                    for e in active_entries:
                        results.setdefault(Path(e["path"]), exc)
                except (KeyError, TypeError, ValueError):
                    for e in active_entries:
                        results.setdefault(
                            Path(e["path"]),
                            MinerUError("Invalid MinerU cloud response."),
                        )
        return results

    def _advance_batch(
        self,
        batch_file: Path,
        state: dict[str, Any],
        token: str,
        requested_paths: set[Path],
        results: dict[Path, tuple[bytes, MappedMinerUResult] | Exception],
        *,
        stage_only: bool,
    ) -> None:
        entries = state["files"]
        outcomes: dict[str, str] = state.setdefault("outcomes", {})

        if "batch_id" not in state:
            if state.get("creation_started"):
                raise MinerUUnknownBatchError(
                    f"MinerU batch creation outcome is unknown; do not resubmit. "
                    f"Verify in your MinerU dashboard and remove {batch_file} to retry.",
                    state_file=batch_file,
                )
            state["creation_started"] = True
            atomic_write_json(batch_file, state)
            try:
                response = self._api(
                    "POST",
                    "/file-urls/batch",
                    token,
                    json_body={
                        "files": [
                            {
                                "name": entry["data_id"] + ".pdf",
                                "data_id": entry["data_id"],
                                "is_ocr": self.config.is_ocr,
                            }
                            for entry in entries
                        ],
                        "model_version": self.config.model_version,
                        "enable_formula": self.config.enable_formula,
                        "enable_table": self.config.enable_table,
                        "language": self.config.language,
                    },
                )
            except _RateLimitRejection:
                batch_file.unlink(missing_ok=True)
                raise
            file_urls = response.get("file_urls", [])
            batch_id = response.get("batch_id")
            if len(file_urls) != len(entries) or not batch_id:
                raise MinerUError("MinerU batch upload identities are missing.")
            for u in file_urls:
                _require_https_url(u, label="upload")
            state["batch_id"] = batch_id
            state["upload_urls"] = file_urls
            state["uploaded"] = []
            state["upload_confirmed"] = []
            atomic_write_json(batch_file, state)

        confirmed: list[int] = state.setdefault("upload_confirmed", [])
        uploaded: list[int] = state.setdefault("uploaded", [])
        uncertain = [
            idx
            for idx in uploaded
            if idx not in confirmed
            and Path(entries[idx]["path"]) in requested_paths
            and outcomes.get(entries[idx]["data_id"]) != "superseded"
        ]
        if uncertain:
            rows = self._batch_rows(state, token)
            for idx in uncertain:
                if rows[entries[idx]["data_id"]]["state"] != "waiting-file":
                    confirmed.append(idx)
            atomic_write_json(batch_file, state)

        for idx, entry in enumerate(entries):
            path = Path(entry["path"])
            if (
                path not in requested_paths
                or path in results
                or idx in confirmed
                or outcomes.get(entry["data_id"]) == "superseded"
            ):
                continue
            payload = path.read_bytes()
            if hashlib.sha256(payload).hexdigest() != entry["pdf_sha256"]:
                raise MinerUError("Fixed PDF changed before upload.")
            if idx not in uploaded:
                uploaded.append(idx)
                atomic_write_json(batch_file, state)
            try:
                self._transfer("PUT", state["upload_urls"][idx], payload=payload)
            except MinerUError as exc:
                # Keep idx in `uploaded` (not `upload_confirmed`) and do NOT mark
                # terminal `failed`, so resume checks remote `waiting-file` first.
                results[path] = exc
                continue
            confirmed.append(idx)
            atomic_write_json(batch_file, state)

        if stage_only:
            return

        active_ids = [
            e["data_id"]
            for e in entries
            if Path(e["path"]) in requested_paths
            and Path(e["path"]) not in results
            and outcomes.get(e["data_id"]) not in {"superseded", "failed"}
        ]
        if not active_ids:
            return

        deadline = monotonic_now(self._clock) + self.timeout_seconds
        while True:
            rows = self._batch_rows(state, token)
            if all(rows[did]["state"] in {"done", "failed"} for did in active_ids):
                break
            remaining = deadline - monotonic_now(self._clock)
            if remaining <= 0:
                raise MinerUError(
                    "MinerU batch polling timed out; resume the saved batch."
                )
            self._clock.sleep(min(self.poll_interval, remaining))
            if monotonic_now(self._clock) >= deadline:
                raise MinerUError(
                    "MinerU batch polling timed out; resume the saved batch."
                )

        for entry in entries:
            path = Path(entry["path"])
            did = entry["data_id"]
            if (
                path not in requested_paths
                or path in results
                or outcomes.get(did) in {"superseded", "failed"}
            ):
                continue
            row = rows[did]
            try:
                if row["state"] == "failed":
                    raise MinerUError("MinerU cloud parsing failed.")
                zip_url = row.get("full_zip_url")
                if not zip_url:
                    raise MinerUError("MinerU result is missing full_zip_url.")
                raw_zip = self._transfer("GET", zip_url)
                mapped = parse_mineru_zip(raw_zip, int(entry["pages"]))
                outcomes[did] = "done"
                atomic_write_json(batch_file, state)
                results[path] = (raw_zip, mapped)
            except (MinerUError, KeyError, TypeError, ValueError) as exc:
                err = exc if isinstance(exc, MinerUError) else MinerUError(str(exc))
                outcomes[did] = "failed"
                atomic_write_json(batch_file, state)
                results[path] = err

    def _batch_rows(
        self, state: dict[str, Any], token: str
    ) -> dict[str, dict[str, Any]]:
        data = self._api("GET", "/extract-results/batch/" + state["batch_id"], token)
        entries = data.get("extract_result", [])
        rows = {row["data_id"]: row for row in entries}
        expected_ids = {entry["data_id"] for entry in state["files"]}
        if (
            len(entries) != len(state["files"])
            or len(rows) != len(entries)
            or set(rows) != expected_ids
        ):
            raise MinerUError("MinerU returned inconsistent batch identities.")
        if any(row.get("state") not in _KNOWN_REMOTE_STATES for row in rows.values()):
            raise MinerUError("MinerU returned an unknown task state.")
        return rows
