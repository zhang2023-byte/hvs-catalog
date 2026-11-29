"""Render readable English science rules from packaged rules.toml; --check reads only."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hvs_catalog.science import RulesError, load_rules

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs/science-rules.md"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        output = args.output.resolve()
        rendered = load_rules().render_markdown()
        if args.check:
            if not output.exists() or output.read_text(encoding="utf-8") != rendered:
                print(
                    f"Science rules document is missing or out of date: {output}",
                    file=sys.stderr,
                )
                return 1
            print("Science rules check passed.")
            return 0
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        print(f"Wrote {output}")
    except (OSError, RulesError, ValueError) as exc:
        print(f"Failed to render science rules: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
