"""Parse commands, dispatch to domain interfaces, and present CLI results."""

import argparse
from importlib.metadata import version

from hvs_catalog.extract import ExtractError
from hvs_catalog.extract import RateLimitError as LlmRateLimitError
from hvs_catalog.prepare import (
    ArxivError,
    PrepareError,
    RateLimitError,
    RateLimitStateError,
)
from hvs_catalog.site import CutoutError

from . import _catalog, _evaluate, _extract, _prepare
from ._arguments import UsageError
from ._output import Unsuccessful, format_exception, json_text, report_error

__all__ = ["build_parser", "main"]


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        # argparse may quote rejected values and unexpected credentials.
        if message.startswith("unrecognized arguments:"):
            message = "Unrecognized arguments. See --help for available options."
        elif ": invalid " in message:
            argument, _, detail = message.partition(": invalid ")
            message = f"{argument}: invalid {detail.partition(':')[0]}."
        elif ": ignored explicit argument " in message:
            argument, _, _ = message.partition(": ignored explicit argument ")
            message = f"{argument}: this option takes no value."
        self.exit(2, f"Error: {' '.join(message.splitlines())}\n")


def build_parser():
    parser = Parser(
        prog="hvs-catalog", description="Build and evaluate the HVS catalog."
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('hvs-catalog')}"
    )
    groups = parser.add_subparsers(dest="group", metavar="GROUP")
    for name, description, register in (
        ("prepare", "Discover and prepare literature.", _prepare.register),
        ("extract", "Configure and run literature extraction.", _extract.register),
        ("catalog", "Assemble and verify catalogs.", _catalog.register),
        ("site", "Publish a static catalog site.", _catalog.register_site),
        ("gold", "Validate and manage Gold annotations.", _evaluate.register_gold),
        ("score", "Run and compare offline evaluations.", _evaluate.register_score),
    ):
        group = groups.add_parser(name, help=description, description=description)
        actions = group.add_subparsers(dest="action", metavar="ACTION", required=True)
        register(actions)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.group is None:
        parser.print_help()
        return 0
    try:
        result = args.handler(args)
        payload = result.payload if isinstance(result, Unsuccessful) else result
        print(json_text(payload), end="")
    except UsageError as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        report_error("Interrupted.")
        return 130
    except (
        ArxivError,
        CutoutError,
        ExtractError,
        LlmRateLimitError,
        PrepareError,
        RateLimitError,
        RateLimitStateError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        OverflowError,
    ) as exc:
        report_error(format_exception(args.group, args.action, exc))
        return 1
    if isinstance(result, Unsuccessful):
        report_error(result.message)
        return result.code
    return 0
