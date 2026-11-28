# Deterministic Slug Star Identities

Status: accepted

Legacy `hvs_catalog.catalogue` assigned sequential `hvs-catalog-NNNNNN` IDs from scratch on every release, requiring `next_id` and `retired_ids` bookkeeping even though the IDs were never stable across releases. In `hvs_v2.catalog`, each star is addressed on disk and in URLs by a deterministic lowercase ASCII `slug` derived from its human-facing `display_name` (`stars/<slug>.json`, `provenance/<slug>_provenance.json`), disambiguating base-slug collisions by earliest chronological bare arXiv ID (then `-2`, `-3`). `catalog_id`, `next_id`, and `retired_ids` are removed.

## Considered Options

- **Keeping `hvs-catalog-NNNNNN` as an internal filename key**: Rejected because sequential IDs are unstable across releases, add state bookkeeping (`next_id`/`retired_ids`), and still force downstream static-site views to derive readable URL slugs separately.

## Consequences

- Downstream Module 5 (`site`) drops the `catalog_id` column and routes directly by `slug` and `display_name`.
- Cross-version catalog comparison (`compare_catalogs`) matches stars strictly by source-record membership, independent of `slug` or `display_name` changes.
- Updating `docs/maintenance.md` (`Data versions`) to retire `hvs-catalog-NNNNNN` is deferred to Phase 2 cutover while legacy `hvs_catalog` remains the shipping release tool.
