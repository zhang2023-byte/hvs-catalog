"""Adapt extraction commands to the public extract and storage interfaces."""

import json
from dataclasses import asdict
from pathlib import Path

import hvs_catalog.extract
from hvs_catalog.prepare import parse_arxiv_identifier
from hvs_catalog.storage import FinalRun, read_prepared_paper, safe_paper_dirname

from ._output import Unsuccessful


def register(actions):
    models = actions.add_parser("models", help="List supported extraction models.")
    models.set_defaults(handler=lambda args: hvs_catalog.extract.list_models())
    config = actions.add_parser(
        "config", help="Print the default extraction configuration."
    )
    config.set_defaults(
        handler=lambda args: hvs_catalog.extract.load_extraction_config().model_dump(
            mode="json"
        )
    )
    check = actions.add_parser(
        "check", help="Validate an extraction configuration offline."
    )
    check.add_argument("--config", type=Path)
    check.set_defaults(
        handler=lambda args: hvs_catalog.extract.check_extraction_config(
            hvs_catalog.extract.load_extraction_config(args.config)
        )
    )
    preview = actions.add_parser(
        "preview", help="Preview the prompt and request for a prepared paper."
    )
    preview.add_argument("--paper", type=Path, required=True)
    preview.add_argument("--step", choices=("roster", "quantities"), required=True)
    preview.add_argument("--config", type=Path)
    preview.add_argument("--identifier", action="append")
    preview.set_defaults(handler=_preview)

    run = actions.add_parser("run", help="Extract one or more prepared papers.")
    _workspace_paths(run)
    _selection(run)
    run.add_argument("--config", type=Path)
    run.add_argument("--scope", choices=("full", "roster"), default="full")
    run.set_defaults(handler=_run)

    resume = actions.add_parser(
        "resume", help="Resume extraction with its frozen configuration."
    )
    _workspace_paths(resume)
    _selection(resume)
    resume.add_argument("--scope", choices=("full", "roster"))
    resume.set_defaults(handler=_resume)

    retry = actions.add_parser(
        "retry-network", help="Retry proven-unsent network failures."
    )
    _workspace_paths(retry)
    _selection(retry)
    retry.set_defaults(handler=_retry_network)

    retry_failed = actions.add_parser(
        "retry-failed", help="Retry failed stages of open extractions."
    )
    _workspace_paths(retry_failed)
    _selection(retry_failed)
    retry_failed.set_defaults(handler=_retry_failed)

    finalize = actions.add_parser(
        "finalize", help="Close an extraction and publish its final result."
    )
    _workspace_paths(finalize)
    finalize.add_argument("--id", required=True, help="Bare arXiv identifier.")
    finalize.set_defaults(handler=_finalize)

    status = actions.add_parser(
        "status", help="Show read-only status for one or all seen papers."
    )
    _workspace_paths(status, prepared=False)
    status.add_argument("--id", help="Bare arXiv identifier.")
    status.set_defaults(handler=_status)


def _workspace_paths(parser, *, prepared=True):
    parser.add_argument("--root", type=Path, required=True)
    if prepared:
        parser.add_argument("--prepared-dir", type=Path)
    parser.add_argument("--extraction-dir", type=Path)
    parser.add_argument("--results-dir", type=Path)


def _selection(parser):
    parser.add_argument(
        "--id",
        action="append",
        help="Bare arXiv identifier. Repeat to select multiple papers.",
    )
    parser.add_argument("--env-file", type=Path)


def _workspace(args):
    return hvs_catalog.extract.ExtractionWorkspace(
        args.root,
        prepared_root=getattr(args, "prepared_dir", None),
        extraction_root=args.extraction_dir,
        results_root=args.results_dir,
    )


def _bare_id(value):
    parsed = parse_arxiv_identifier(value)
    if parsed.version is not None:
        raise ValueError("Expected a bare arXiv identifier.")
    return parsed.canonical_id


def _selected(ids):
    return None if ids is None else [_bare_id(value) for value in ids]


def _preview(args):
    return hvs_catalog.extract.preview_prompt(
        read_prepared_paper(args.paper),
        hvs_catalog.extract.load_extraction_config(args.config),
        step=args.step,
        identifiers=args.identifier,
    )


def _run(args):
    return _reports(
        _workspace(args).extract(
            config=hvs_catalog.extract.load_extraction_config(args.config),
            arxiv_ids=_selected(args.id),
            scope=args.scope,
            env_file=args.env_file,
        )
    )


def _resume(args):
    return _reports(
        _workspace(args).resume(
            arxiv_ids=_selected(args.id), scope=args.scope, env_file=args.env_file
        )
    )


def _retry_network(args):
    return _reports(
        _workspace(args).retry_network_failures(
            arxiv_ids=_selected(args.id), env_file=args.env_file
        )
    )


def _retry_failed(args):
    return _reports(
        _workspace(args).retry_failed(
            arxiv_ids=_selected(args.id), env_file=args.env_file
        ),
        incomplete_message="Extraction remains open for review.",
    )


def _reports(
    reports, *, incomplete_message="Extraction is incomplete and can be resumed."
):
    payload = [asdict(report) for report in reports]
    outcomes = {report.outcome for report in reports}
    if outcomes & {"failed", "stopped_auth"} or any(
        report.roster_status == "failed" and report.outcome != "partial"
        for report in reports
    ):
        return Unsuccessful(
            payload, 1, "Extraction failed or stopped on authentication."
        )
    if outcomes & {"partial", "completion_unknown"}:
        return Unsuccessful(payload, 3, incomplete_message)
    return payload


def _finalize(args):
    final = _workspace(args).finalize(_bare_id(args.id))
    payload = {"output": final.folder, "run": final.run.model_dump(mode="json")}
    if final.run.completion == "failed":
        return Unsuccessful(payload, 1, "Extraction was finalized as failed.")
    return payload


def _status(args):
    workspace = _workspace(args)
    if args.id is not None:
        return _paper_status(workspace, _bare_id(args.id))

    ids = set()
    for root, record_name in (
        (workspace.extraction_root, "state.json"),
        (workspace.results_root, "run.json"),
    ):
        if not root.exists():
            continue
        for folder in root.iterdir():
            if (
                folder.name.startswith(".")
                or folder.is_symlink()
                or not folder.is_dir()
            ):
                continue
            record = folder / record_name
            if record.is_symlink():
                raise hvs_catalog.extract.ExtractStateError(
                    "Symbolic link in paper status records."
                )
            if not record.is_file():
                continue
            raw = record.read_bytes()
            if record_name == "run.json":
                arxiv_id = FinalRun.model_validate_json(raw).arxiv_id
            else:
                arxiv_id = json.loads(raw)["arxiv_id"]
            arxiv_id = _bare_id(arxiv_id)
            if safe_paper_dirname(arxiv_id) != folder.name:
                raise hvs_catalog.extract.ExtractStateError(
                    "Paper status record differs from its directory."
                )
            ids.add(arxiv_id)
    return [_paper_status(workspace, arxiv_id) for arxiv_id in sorted(ids)]


def _paper_status(workspace, arxiv_id):
    extraction = workspace.extraction_dir(arxiv_id)
    if extraction.is_symlink() or (extraction / "state.json").is_symlink():
        raise hvs_catalog.extract.ExtractStateError(
            "Symbolic link in paper status records."
        )
    return workspace.status(arxiv_id)
