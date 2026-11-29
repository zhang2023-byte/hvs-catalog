"""Offline Gold management, manifest-driven scoring and self-contained replay."""

from .batch import replay, score_manifest
from .gold import GoldAnnotation, GoldCheck, PdfEvidence, check_gold, compare_gold
from .reports import compare_reports
from .store import inspect_save, read_gold, save_gold

__all__ = [
    "GoldAnnotation",
    "GoldCheck",
    "PdfEvidence",
    "check_gold",
    "compare_gold",
    "compare_reports",
    "inspect_save",
    "read_gold",
    "replay",
    "save_gold",
    "score_manifest",
]
