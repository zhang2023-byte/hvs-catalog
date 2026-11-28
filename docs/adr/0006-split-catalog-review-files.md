# Four Single-Responsibility Catalog Review Files

Status: accepted

Legacy `catalog-review/papers.json` mixed two unrelated concerns: SHA-256 bindings for every paper referenced anywhere in review (forcing `values_reviewed: false` boilerplate) and value-attribution exceptions for contributing papers. In `hvs_v2.catalog`, `catalog-review/` is split into four single-responsibility JSON files:

- `bindings.json`: uniform machine-maintained SHA-256 table (`paper`, `science_sha256`, `pdf_sha256`) filled by `bind_review`.
- `attributions.json`: reviewed contributing papers and non-`own` value exceptions only (removing `values_reviewed: false` and `default_attribution`).
- `identity.json`: manual grouping (`merge`/`separate`), naming (`name`), and SIMBAD (`approve`/`reject`, with optional `unresolved: true`) decisions.
- `corrections.json`: fixed-PDF transcription edits (`edit`) and hallucinated-value withdrawals (`withdraw`).

## Considered Options

- **Keeping a single `papers.json` with `values_reviewed: false`**: Rejected because every paper touched by an identity or correction decision polluted the attribution review list and conflated machine-managed hashes with human review sign-off.

## Consequences

- `bind_review` writes missing hashes only into `bindings.json` and missing SIMBAD response digests into `identity.json`, never silently overwriting existing hashes without explicit refresh flags.
- Historical `catalog-review/` files will be rewritten cleanly under the new four-file layout during full re-extraction rather than migrated automatically.
