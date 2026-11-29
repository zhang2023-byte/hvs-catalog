"""Validate command-line values and argument combinations."""

from argparse import ArgumentTypeError
from datetime import date


class UsageError(ValueError):
    """A command-line argument combination rejected by the parser."""


def calendar_date(value):
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ArgumentTypeError("expected a YYYY-MM-DD date") from None
    if parsed.isoformat() != value:
        raise ArgumentTypeError("expected a YYYY-MM-DD date")
    return parsed
