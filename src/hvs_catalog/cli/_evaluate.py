"""Adapt Gold management and offline scoring commands."""

import argparse
from pathlib import Path

import hvs_catalog.evaluate

from ._arguments import UsageError
from ._output import Unsuccessful


def register_gold(actions):
    check = actions.add_parser(
        "check", help="Validate an annotation and its fixed PDF."
    )
    check.add_argument("--annotation", type=Path, required=True)
    check.set_defaults(handler=_check_gold)

    compare = actions.add_parser(
        "compare", help="Compare two Gold annotations for the same paper."
    )
    compare.add_argument("--before", type=Path, required=True)
    compare.add_argument("--after", type=Path, required=True)
    compare.set_defaults(
        handler=lambda args: hvs_catalog.evaluate.compare_gold(args.before, args.after)
    )

    inspect = actions.add_parser(
        "inspect-save", help="Inspect a prospective Gold save."
    )
    _save_arguments(inspect)
    inspect.set_defaults(
        handler=lambda args: hvs_catalog.evaluate.inspect_save(
            args.annotation, args.target, expected_old=args.expected_old
        )
    )

    save = actions.add_parser(
        "save", help="Publish a checked Gold annotation atomically."
    )
    _save_arguments(save)
    save.add_argument("--expected-new", required=True, metavar="SHA256")
    save.set_defaults(
        handler=lambda args: hvs_catalog.evaluate.save_gold(
            args.annotation,
            args.target,
            expected_new=args.expected_new,
            expected_old=args.expected_old,
        )
    )

    read = actions.add_parser(
        "read", help="Read the fingerprint of a saved Gold annotation."
    )
    read.add_argument("--target", type=Path, required=True)
    read.set_defaults(handler=lambda args: hvs_catalog.evaluate.read_gold(args.target))


def register_score(actions):
    run = actions.add_parser("run", help="Score the inputs in an explicit manifest.")
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.set_defaults(handler=_score_run)

    replay = actions.add_parser(
        "replay", help="Replay scores from a frozen input bundle."
    )
    replay.add_argument("--inputs", type=Path, required=True)
    replay.set_defaults(handler=lambda args: hvs_catalog.evaluate.replay(args.inputs))

    compare = actions.add_parser(
        "compare", help="Compare two or more reports with the same plan."
    )
    compare.add_argument(
        "--report",
        type=_labeled_report,
        metavar="LABEL=PATH",
        action="append",
        required=True,
    )
    compare.add_argument("--output", type=Path, required=True)
    compare.set_defaults(handler=_score_compare)


def _save_arguments(parser):
    parser.add_argument("--annotation", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--expected-old", metavar="SHA256")


def _check_gold(args):
    result = hvs_catalog.evaluate.check_gold(args.annotation)
    payload = {"ready": result.ready, "errors": result.errors}
    if not result.ready:
        return Unsuccessful(payload, 1, "Gold annotation did not pass validation.")
    return payload


def _score_run(args):
    report = hvs_catalog.evaluate.score_manifest(args.manifest, args.output)
    return {
        "output": args.output,
        "input_sha256": report["input_sha256"],
        "papers": len(report["papers"]),
        "micro": report["micro"],
    }


def _labeled_report(value):
    label, separator, path = value.partition("=")
    if not separator or not label.strip() or not path.strip():
        raise argparse.ArgumentTypeError("expected a nonempty LABEL=PATH")
    return label, Path(path)


def _score_compare(args):
    if len(args.report) < 2:
        raise UsageError("Provide at least two --report LABEL=PATH arguments.")
    if len({label for label, _ in args.report}) != len(args.report):
        raise UsageError("Each --report label must be unique.")
    return hvs_catalog.evaluate.compare_reports(args.report, args.output)
