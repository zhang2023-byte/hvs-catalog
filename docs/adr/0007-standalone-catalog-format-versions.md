# Standalone Format Versions on Catalog-Domain Files

Status: accepted

ADR 0003 initially restricted `format_version: 1` to the four top-level manifests (`prepared.json`, `run.json`, catalog `manifest.json`, and Gold `annotation.json`). In `hvs_v2.catalog`, several catalog-domain artifacts are loaded, edited, or cached independently without a sibling manifest (`selection.json`, the four `catalog-review/*.json` files, `simbad-cache/*.json`, `Released Catalog` index/star/provenance files, and `<output>.queue.json`). This ADR amends ADR 0003 by placing `format_version: 1` directly on every standalone catalog-domain JSON contract so each file validates its own schema explicitly.

## Considered Options

- **Keeping `format_version` strictly on `manifest.json` only**: Rejected because `selection.json`, `catalog-review/*.json`, `simbad-cache/*.json`, and `.queue.json` exist before `manifest.json` is built, and individual `stars/<slug>.json` files are often inspected or consumed standalone.

## Consequences

- Production `hvs_v2.catalog` rejects missing or unsupported `format_version` values on all catalog-domain JSON files.
- ADR 0003 remains in effect for `PreparedPaper`, `FinalLiteratureResult`, `rules.toml`, and Gold annotations.
