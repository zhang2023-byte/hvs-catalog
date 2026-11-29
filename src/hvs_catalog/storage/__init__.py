"""Safe cross-seam folder storage for PreparedPaper and FinalLiteratureResult."""

from ._fs import StorageError, safe_paper_dirname
from .prepared import (
    PREPARED_FORMAT_VERSION,
    LoadedPreparedPaper,
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    prepared_paper_dir,
    read_prepared_paper,
    write_prepared_paper,
)
from .results import (
    FINAL_RESULT_FORMAT_VERSION,
    CompletionStatus,
    FinalRun,
    LoadedFinalResult,
    PdfProvenance,
    RosterDiagnostics,
    StarDiagnostics,
    final_result_dir,
    read_final_result,
    write_final_result,
)

__all__ = [
    "FINAL_RESULT_FORMAT_VERSION",
    "PREPARED_FORMAT_VERSION",
    "CompletionStatus",
    "FinalRun",
    "LoadedFinalResult",
    "LoadedPreparedPaper",
    "PdfProvenance",
    "PreparedBlock",
    "PreparedDocument",
    "PreparedImage",
    "PreparedMetadata",
    "RosterDiagnostics",
    "StarDiagnostics",
    "StorageError",
    "final_result_dir",
    "prepared_paper_dir",
    "read_final_result",
    "read_prepared_paper",
    "safe_paper_dirname",
    "write_final_result",
    "write_prepared_paper",
]
