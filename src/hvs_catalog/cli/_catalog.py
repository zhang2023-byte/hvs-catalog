"""Adapt released catalog and static site commands."""

import json
from pathlib import Path

import hvs_catalog.catalog
from hvs_catalog.site import build_site, fetch_cutouts

from ._arguments import calendar_date
from ._output import Unsuccessful


def register(actions):
    check = actions.add_parser("check-inputs", help="Verify final literature results.")
    check.add_argument("--results", type=Path, required=True)
    check.set_defaults(
        handler=lambda args: hvs_catalog.catalog.check_inputs(args.results)
    )

    select = actions.add_parser(
        "select", help="Freeze a selection of verified results."
    )
    select.add_argument("--results", type=Path, required=True)
    select.add_argument("--output", type=Path, required=True)
    select.set_defaults(
        handler=lambda args: hvs_catalog.catalog.select_papers(
            args.results, args.output
        ).model_dump(mode="json")
    )

    fetch = actions.add_parser(
        "fetch-simbad", help="Fetch or preview queries for a SIMBAD snapshot."
    )
    fetch.add_argument("--selection", type=Path, required=True)
    fetch.add_argument("--cache", type=Path, required=True)
    fetch.add_argument("--review", type=Path)
    fetch.add_argument("--dry-run", action="store_true")
    fetch.add_argument("--retry-failed", action="store_true")
    fetch.set_defaults(handler=_fetch_simbad)

    build = actions.add_parser("build", help="Build and verify a new catalog offline.")
    build.add_argument("--selection", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--data-version", required=True)
    build.add_argument("--simbad", type=Path)
    build.add_argument("--review", type=Path)
    build.add_argument("--queue", type=Path)
    build.add_argument("--release", action="store_true")
    build.set_defaults(handler=_build)

    bind = actions.add_parser(
        "bind-review", help="Fill or refresh catalog review bindings."
    )
    bind.add_argument("review_dir", type=Path, metavar="REVIEW_DIR")
    bind.add_argument("--selection", type=Path, required=True)
    bind.add_argument("--simbad", type=Path)
    bind.add_argument("--refresh-paper", action="append", default=[])
    bind.add_argument("--refresh-decision", action="append", default=[])
    bind.set_defaults(handler=_bind_review)

    verify = actions.add_parser("verify", help="Verify a released catalog offline.")
    verify.add_argument("catalog_dir", type=Path, metavar="CATALOG_DIR")
    verify.set_defaults(
        handler=lambda args: hvs_catalog.catalog.verify_catalog(
            args.catalog_dir
        ).model_dump(mode="json")
    )

    compare = actions.add_parser("compare", help="Compare two released catalogs.")
    compare.add_argument("old_dir", type=Path, metavar="OLD_DIR")
    compare.add_argument("new_dir", type=Path, metavar="NEW_DIR")
    compare.set_defaults(
        handler=lambda args: hvs_catalog.catalog.compare_catalogs(
            args.old_dir, args.new_dir
        )
    )


def register_site(actions):
    cutouts = actions.add_parser(
        "fetch-cutouts", help="Fetch or preview survey finding charts."
    )
    cutouts.add_argument("--catalog", type=Path, required=True)
    cutouts.add_argument("--output", type=Path, required=True)
    cutouts.add_argument("--slug", action="append", dest="slugs")
    cutouts.add_argument("--dry-run", action="store_true")
    cutouts.add_argument("--retry-failed", action="store_true")
    cutouts.set_defaults(handler=_fetch_cutouts)

    build = actions.add_parser(
        "build", help="Generate a static site and its downloads."
    )
    build.add_argument("--catalog", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--repository", required=True, metavar="HTTPS_URL")
    build.add_argument("--simbad-date", type=calendar_date, metavar="YYYY-MM-DD")
    build.add_argument("--cutouts", type=Path)
    build.set_defaults(handler=_build_site)


def _fetch_simbad(args):
    summary = hvs_catalog.catalog.fetch_simbad(
        hvs_catalog.catalog.load_selection(args.selection),
        args.cache,
        review_dir=args.review,
        dry_run=args.dry_run,
        retry_failed=args.retry_failed,
    )
    if not args.dry_run and summary["failed"] > 0:
        return Unsuccessful(summary, 1, "Some SIMBAD queries failed.")
    return summary


def _build(args):
    manifest, queue = hvs_catalog.catalog.build_catalog(
        hvs_catalog.catalog.load_selection(args.selection),
        args.output,
        data_version=args.data_version,
        simbad_cache=args.simbad,
        review_dir=args.review,
        queue_path=args.queue,
        release=args.release,
    )
    return {
        "manifest": manifest.model_dump(mode="json"),
        "queue": queue.model_dump(mode="json"),
    }


def _bind_review(args):
    return hvs_catalog.catalog.bind_review(
        args.review_dir,
        hvs_catalog.catalog.load_selection(args.selection),
        simbad_cache=args.simbad,
        refresh_papers=args.refresh_paper,
        refresh_decisions=args.refresh_decision,
    )


def _fetch_cutouts(args):
    summary = fetch_cutouts(
        args.catalog,
        args.output,
        slugs=args.slugs,
        dry_run=args.dry_run,
        retry_failed=args.retry_failed,
    )
    if not args.dry_run and summary["failed"] > 0:
        return Unsuccessful(summary, 1, "Some cutout downloads failed.")
    return summary


def _build_site(args):
    build_site(
        args.catalog,
        args.output,
        args.repository,
        simbad_date=args.simbad_date.isoformat()
        if args.simbad_date is not None
        else None,
        cutouts=args.cutouts,
    )
    index = json.loads((args.output / "index.json").read_bytes())
    return {
        "output": args.output,
        "data_version": index["data_version"],
        "stars": index["star_count"],
        "papers": index["paper_count"],
    }
