# Final Literature Result Delivery Seam with Explicit Failed State

Status: accepted

Downstream consumers (`catalog` and `evaluate`) need a self-sufficient per-paper delivery directory (`results/<safe-arxiv-id>/`, `format_version: 1`) without reading internal extraction run logs. We adopt a two-shape folder contract:

- **`complete` or `partial`**: Exactly three files — `run.json`, `literature_contribution.json`, and `evidence_audit.json` — pinned to each other by SHA-256 digests and paper identity.
- **`failed`**: Exactly one file — `run.json` (`completion: "failed"`, non-empty `error`, fixed PDF digest/origin, `software_version`, and `rules` version + digest; no science or audit files).

`catalog` reads with `allow_failed=False` and explicitly rejects `failed` papers; `evaluate` reads with `allow_failed=True` so failed extractions remain cleanly in the L0 denominator.

## Simplifications over Legacy v2 Delivery

- Dropped the legacy `source` pointer to `history/extraction` because the delivery is self-sufficient (carrying `software_version` and `rules` fingerprint directly).
- Dropped duplicated `evidence_audit` lists inside `run.json` star diagnostics; quote mismatches live exclusively in `evidence_audit.json`.
- Renamed `run.json`'s `objects` / `source_index` to `stars` / `roster_index` (paired with `result_index`) to match `literature_contribution.json`'s `stars` terminology.

## Consequences

- Production `storage` code accepts only `format_version: 1`; offline verification of Module 4 (`catalog`) against the 413 historical v2 folders in `.work/literature/results/` uses a small test-only adapter rather than carrying v2 parsing in production code.
