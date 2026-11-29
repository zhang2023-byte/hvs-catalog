# Four Independent Version Axes and Canonical Science Rules Digest

Status: accepted

Legacy `hvs_catalog` accumulated overlapping version numbers (`rules.toml` `format_version = 4`, `flow_version = 3`, catalog `rules_version = 6`, raw-file `rules.toml` SHA-256). We retain only four independent version axes — each stored in a single place and updated only when its own contract changes, never in lockstep:

1. **Software package version** (`pyproject.toml`): semver (`1.0.0` at rebuild cutover).
2. **Science rules version** (`rules.toml`): positive integer (`version = 1`), paired with a SHA-256 digest computed over **canonicalized scientific content** (`{version, rules, quantities}` only) rather than raw TOML bytes, so comments or whitespace formatting do not invalidate the scientific fingerprint.
3. **Persistent file format version** (`format_version: 1`): positive integer placed on each standalone persisted JSON contract (`prepared.json`, `run.json`, Gold `annotation.json`, catalog-domain JSON files such as `manifest.json` / `selection.json` / `catalog-review/*.json` / `simbad-cache/*.json` / `stars/<slug>.json` / `.queue.json`, and evaluation manifests/inputs/reports/comparisons), incremented only on breaking structure changes so every file validates its own schema explicitly even when read outside a manifest.
4. **Catalog data release version** (`data_version`, e.g. `2026-11-30`): passed at catalog build time for each published edition.

## Consequences

- Legacy header fields (`format_version`, `review_status`, `review_note`, `instruction_language`) are removed from `rules.toml` and rejected if re-introduced.
- Existing private Gold annotations (`hvs-catalog-gold`) store the legacy raw-byte `0.6.1` digest and will undergo an explicit one-time fingerprint alignment when Module 6 (`evaluate`) is built.
