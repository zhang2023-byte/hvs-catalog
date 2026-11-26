# Pure Filesystem Storage and Seven Acyclic Deep Modules

Status: accepted

The original `hvs_catalog` codebase accumulated LangGraph `StateGraph` wrappers around 1- and 2-node linear flows, dual SQLite databases (`business.db` and `checkpoint.db`), six circular dependency pairs across packages, and mixed LLM prompts into the scientific rules layer. We are rebuilding the system in parallel under `src/hvs_v2/` as seven acyclic deep modules over a pure filesystem workspace, with zero SQLite databases and zero LangGraph dependencies.

## Module Graph and Ownership

- `science` (pure leaf, zero I/O, zero LLM concepts): `rules.toml`, `docs/science-rules.md` rendering, `LiteratureContribution` validation/serialization, `EvidenceAudit` quote checking, and `normalize_catalog_identifier`.
- `storage` (depends only on `science`): safe atomic folder I/O and integrity checks for the cross-seam paper directories (`PreparedPaper` and `FinalLiteratureResult`).
- `prepare` (arXiv + MinerU adapters → writes `PreparedPaper`).
- `extract` (LLM adapter, owns `prompts.toml` and `submit_roster`/`submit_quantities` tool schemas → reads `PreparedPaper`, writes `FinalLiteratureResult`).
- `catalog` (SIMBAD adapter → reads `FinalLiteratureResult` and `catalog-review/`, writes `Released Catalog`).
- `site` (reads `Released Catalog`, writes deterministic static site and downloads).
- `evaluate` (reads `FinalLiteratureResult` and private Gold → Gold checks and L0/L1/L2 scoring).

Long-lived operational data (`literature/{prepared,extraction,results}/`, `catalog-builds/`) lives in a single Git-ignored and wheel-excluded `workspace/` directory inside the repository for single-folder convenience, while CLI commands always accept explicit directory paths and `.work/` stays reserved for ephemeral scratch notes.

## Considered Options

- **Keeping a combined `science` module that included prompts and folder I/O**: Rejected because only `extract` consumes prompts/submission schemas, and mixing filesystem seams into `science` obscured the boundary between pure scientific standards and on-disk delivery integrity.
- **Retaining SQLite for resume/state tracking**: Rejected because per-paper atomic JSON files and self-contained folders are human-inspectable, trivially resumable, and eliminate checkpoint/database lock complexity.

## Consequences

- `hvs_v2` does not read legacy `.work/literature/history/` SQLite workspaces or legacy `benchmark` relocator archives.
- AST-based module dependency tests enforce the acyclic layering on every run.
