"""Adapt preparation commands and their progress callbacks."""

import csv
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import hvs_catalog.prepare

from ._arguments import UsageError, calendar_date
from ._output import Unsuccessful, json_text, sanitize_diagnostic

_ARXIV_TRANSPORT_ISSUES = frozenset(
    error.__name__
    for error in (
        hvs_catalog.prepare.ArxivTransportError,
        hvs_catalog.prepare.ArxivConnectionError,
        hvs_catalog.prepare.ArxivTimeoutError,
        hvs_catalog.prepare.ArxivResponseSizeError,
        hvs_catalog.prepare.ArxivHttpError,
        hvs_catalog.prepare.ArxivAuthError,
        hvs_catalog.prepare.ArxivRateLimitedError,
        hvs_catalog.prepare.ArxivServerError,
    )
)


def register(actions):
    init = actions.add_parser("init", help="Initialize an offline preparation batch.")
    _batch_arguments(init, required=True)
    init.add_argument("--from", dest="date_from", type=calendar_date, required=True)
    init.add_argument("--to", dest="date_to", type=calendar_date, required=True)
    init.add_argument("--term", action="append", required=True)
    init.add_argument("--category", action="append", default=[])
    init.add_argument("--round", type=int, default=1)
    init.set_defaults(handler=_init)

    discover = actions.add_parser(
        "discover", help="Discover papers for a batch on arXiv."
    )
    _batch_arguments(discover, required=True)
    discover.add_argument("--max-queries", type=int)
    discover.add_argument("--output", type=Path)
    discover.set_defaults(handler=_discover)

    download = actions.add_parser(
        "download", help="Download fixed PDFs for a batch or selected papers."
    )
    _paper_arguments(download)
    download.set_defaults(handler=_download)

    parse = actions.add_parser(
        "parse", help="Parse staged PDFs with MinerU and publish prepared papers."
    )
    _paper_arguments(parse)
    credentials = parse.add_mutually_exclusive_group()
    credentials.add_argument("--env-file", type=Path)
    credentials.add_argument("--api-key-file", type=Path)
    parse.add_argument("--retry-failed", action="store_true")
    parse.set_defaults(handler=_parse)

    local = actions.add_parser("import", help="Import a fixed local arXiv PDF offline.")
    local.add_argument("--root", type=Path, required=True)
    local.add_argument("--file", type=Path, required=True)
    local.add_argument("--id", required=True)
    local.add_argument("--version", type=int)
    local.add_argument("--title", required=True)
    local.add_argument("--author", action="append", required=True)
    local.add_argument("--provenance", required=True)
    local.set_defaults(handler=_import_local)

    status = actions.add_parser(
        "status", help="Read a batch manifest and optionally export reports."
    )
    _batch_arguments(status, required=True)
    status.add_argument("--output", type=Path)
    status.set_defaults(handler=_status)


def _batch_arguments(parser, *, required):
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--batch", required=required)


def _paper_arguments(parser):
    _batch_arguments(parser, required=False)
    parser.add_argument(
        "--id",
        action="append",
        help="Repeat to select multiple papers. Use bare IDs for batches and parsing.",
    )
    parser.add_argument("--output", type=Path)


def _init(args):
    return hvs_catalog.prepare.PrepareWorkspace(args.root).init_batch(
        args.batch,
        submitted_from=args.date_from,
        submitted_to=args.date_to,
        terms=args.term,
        categories=args.category,
        round_seq=args.round,
    )


def _import_local(args):
    metadata = hvs_catalog.prepare.PrepareWorkspace(args.root).import_local_pdf(
        args.file,
        arxiv_id=args.id,
        version=args.version,
        title=args.title,
        authors=args.author,
        provenance=args.provenance,
    )
    return metadata.model_dump(mode="json")


def _progress(event):
    print(
        f"{event['stage'].capitalize()} {event['current']}/{event['total']}: {event['state']}",
        file=sys.stderr,
        flush=True,
    )


def _stage_started(stage):
    print(f"{stage.capitalize()}: started", file=sys.stderr, flush=True)


def _safe_issue(issue):
    if issue and "message" in issue:
        return {**issue, "message": sanitize_diagnostic(issue["message"])}
    return issue


def _safe_manifest(manifest):
    papers = []
    for paper in manifest["papers"]:
        issue = paper.get("issue")
        if issue:
            paper = {**paper, "issue": _safe_issue(issue)}
        papers.append(paper)
    return {**manifest, "papers": papers}


def _batch_reports(workspace, args, manifest):
    if args.output is None:
        return _safe_manifest(manifest)

    args.output.mkdir(parents=True, exist_ok=True)
    # Keep the workspace's raw diagnostics out of the published CLI export.
    with TemporaryDirectory(dir=args.output) as stage_dir:
        json_path, csv_path = workspace.export_reports(
            args.batch, output_dir=Path(stage_dir)
        )
        payload = _safe_manifest(json.loads(json_path.read_bytes()))
        json_path.write_text(json_text(payload), encoding="utf-8")
        with csv_path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            fieldnames, rows = reader.fieldnames, list(reader)
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                if row["issue"]:
                    row["issue"] = json.dumps(
                        _safe_issue(json.loads(row["issue"])),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                writer.writerow(row)
        payload["reports"] = {
            "manifest": json_path.replace(args.output / json_path.name),
            "list": csv_path.replace(args.output / csv_path.name),
        }
    return payload


def _status(args):
    workspace = hvs_catalog.prepare.PrepareWorkspace(args.root)
    return _batch_reports(workspace, args, workspace.get_manifest(args.batch))


def _discover(args):
    workspace = hvs_catalog.prepare.PrepareWorkspace(args.root)
    _stage_started("discover")
    manifest = workspace.discover(
        args.batch, max_queries=args.max_queries, progress=_progress
    )
    payload = _batch_reports(workspace, args, manifest)
    if not manifest["discovery_complete"]:
        return Unsuccessful(payload, 3, "Batch discovery is incomplete.")
    return payload


def _selection(args):
    if args.batch is None and not args.id:
        raise UsageError("Provide --batch or at least one --id.")
    if args.id is None:
        return None
    identifiers = list(
        dict.fromkeys(
            hvs_catalog.prepare.parse_arxiv_identifier(value) for value in args.id
        )
    )
    if (args.batch is not None or args.action == "parse") and any(
        identifier.version is not None for identifier in identifiers
    ):
        raise ValueError("This selection requires bare arXiv identifiers.")
    return identifiers


def _batch_papers(workspace, args, stage, operation, identifiers, **kwargs):
    manifest = workspace.get_manifest(args.batch)
    if not manifest["discovery_complete"]:
        payload = _batch_reports(workspace, args, manifest)
        return Unsuccessful(
            payload, 3, "Finish batch discovery before preparing papers."
        )

    selected = (
        [identifier.canonical_id for identifier in identifiers] if identifiers else None
    )
    _stage_started(stage)
    manifest = operation(args.batch, identifiers=selected, progress=_progress, **kwargs)
    if stage == "download":
        field, ready = "download", {"downloaded", "imported"}
    else:
        field, ready = "preparation", {"finished"}
    papers = [
        paper
        for paper in manifest["papers"]
        if selected is None or paper["arxiv_id"] in selected
    ]
    issues = [
        issue
        for paper in papers
        if (issue := paper.get("issue")) and issue["stage"] == stage
    ]
    payload = _batch_reports(workspace, args, manifest)
    if stage == "download" and any(
        issue.get("message", "").partition(":")[0] in _ARXIV_TRANSPORT_ISSUES
        for issue in issues
    ):
        return Unsuccessful(payload, 1, "An arXiv request failed.")
    if issues or any(paper[field]["state"] not in ready for paper in papers):
        return Unsuccessful(payload, 3, f"Some papers still need {stage} work.")
    return payload


def _direct_report(papers, args, stage):
    payload = {"format_version": 1, "papers": papers}
    if args.output is not None:
        args.output.mkdir(parents=True, exist_ok=True)
        report = args.output / "manifest.json"
        with TemporaryDirectory(dir=args.output) as stage_dir:
            staged = Path(stage_dir) / report.name
            staged.write_text(json_text(payload), encoding="utf-8")
            staged.replace(report)
        payload["reports"] = {"manifest": report}
    if any(paper["state"] == "failed" for paper in papers):
        return Unsuccessful(payload, 3, f"Some papers still need {stage} work.")
    return payload


def _download(args):
    identifiers = _selection(args)
    workspace = hvs_catalog.prepare.PrepareWorkspace(args.root)
    if args.batch is not None:
        return _batch_papers(
            workspace, args, "download", workspace.download_batch, identifiers
        )

    papers = []
    for number, identifier in enumerate(identifiers, 1):
        event = {"stage": "download", "current": number, "total": len(identifiers)}
        _progress({**event, "state": "started"})
        try:
            metadata = workspace.download_paper(identifier.versioned_id)
        except (
            hvs_catalog.prepare.ArxivPdfError,
            hvs_catalog.prepare.PdfValidationError,
        ) as exc:
            paper = {
                "arxiv_id": identifier.canonical_id,
                "state": "failed",
                "error_type": type(exc).__name__,
                "error": sanitize_diagnostic(str(exc)),
            }
        else:
            paper = {**metadata.model_dump(mode="json"), "state": "downloaded"}
        papers.append(paper)
        _progress({**event, "state": paper["state"]})
    return _direct_report(papers, args, "download")


def _parse(args):
    identifiers = _selection(args)
    workspace = hvs_catalog.prepare.PrepareWorkspace(args.root)
    # MinerUClient resolves credentials only when a request or poll is needed.
    http = _MinerUProgress(hvs_catalog.prepare.RequestsMinerUHttp())
    client = hvs_catalog.prepare.MinerUClient(
        workspace.mineru_state_dir,
        env_file=args.env_file,
        api_key_file=args.api_key_file,
        http=http,
    )
    workspace = hvs_catalog.prepare.PrepareWorkspace(args.root, mineru=client)
    if args.batch is not None:
        result = _batch_papers(
            workspace,
            args,
            "parse",
            workspace.parse_batch,
            identifiers,
            retry_failed=args.retry_failed,
        )
    else:
        result = _parse_selected(workspace, args, identifiers)
    if isinstance(result, Unsuccessful) and http.failure:
        return Unsuccessful(result.payload, 1, http.failure)
    return result


def _parse_selected(workspace, args, identifiers):
    selected = [identifier.canonical_id for identifier in identifiers]
    print(
        f"Parse: started for {len(selected)} selected paper(s)",
        file=sys.stderr,
        flush=True,
    )
    results = workspace.parse_papers(selected, retry_failed=args.retry_failed)
    papers = []
    for number, arxiv_id in enumerate(selected, 1):
        outcome = results[arxiv_id]
        if isinstance(outcome, Exception):
            paper = {
                "arxiv_id": arxiv_id,
                "state": "failed",
                "error_type": type(outcome).__name__,
                "error": sanitize_diagnostic(str(outcome)),
            }
        else:
            paper = {
                **outcome.metadata.model_dump(mode="json"),
                "state": "finished",
                "prepared_dir": outcome.folder,
            }
        papers.append(paper)
        _progress(
            {
                "stage": "parse",
                "current": number,
                "total": len(selected),
                "state": paper["state"],
            }
        )
    return _direct_report(papers, args, "parse")


class _MinerUProgress:
    """Report submission, upload, and polling through the public HTTP seam."""

    def __init__(self, http):
        self.http = http
        self.failure = None

    def request(self, method, url, **kwargs):
        print(f"Parse: MinerU {method} request", file=sys.stderr, flush=True)
        try:
            response = self.http.request(method, url, **kwargs)
        except (OSError, hvs_catalog.prepare.MinerUError):
            self.failure = "A MinerU request failed."
            raise
        if response.status_code in {401, 403} and "Authorization" in (
            kwargs.get("headers") or {}
        ):
            self.failure = "MinerU authentication failed."
        elif response.status_code >= 400 and response.status_code != 429:
            self.failure = "A MinerU request failed."
        return response
