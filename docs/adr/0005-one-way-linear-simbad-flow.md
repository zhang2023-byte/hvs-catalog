# One-Way Linear SIMBAD Flow Over Version-Scoped Cache

Status: accepted

Legacy `hvs_catalog.catalogue` coupled paper-to-paper grouping with an automatic second-pass SIMBAD back-merge (`combine_snapshots`), making star membership depend implicitly on external database aliases. In `hvs_v2.catalog`, builds follow a strictly one-way linear flow: apply approved PDF corrections in memory, standardize all quantities once per paper, form paper-to-paper groups, and only then resolve each final group against a version-scoped local SIMBAD cache (`simbad-cache/`). Distinct groups resolving to the same SIMBAD `main_id` never auto-merge; they enter `.queue.json` (`same_simbad_object`) for explicit human `merge` or `separate` review.

## Considered Options

- **Querying live SIMBAD on every `catalog build`**: Rejected because a release cycle runs repeated review-and-rebuild iterations, live TAP queries take several minutes and can drift mid-review, and a fresh version-scoped `simbad-cache/` per data release already guarantees current SIMBAD data while keeping builds offline and reproducible.
- **Keeping automatic SIMBAD back-merge**: Rejected because silent second-pass merges couple external SIMBAD changes to catalog membership and obscure provenance.

## Consequences

- `fetch_simbad` and `build_catalog` are separate commands: `build_catalog` is strictly offline and deterministic against `simbad-cache/`.
- Updating `docs/maintenance.md` (`Data versions`) for the one-way SIMBAD flow and version-scoped `simbad-cache/` is deferred to Phase 2 cutover.
