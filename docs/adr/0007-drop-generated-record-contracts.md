# Drop Generated Record Contract Files

Status: accepted

Legacy `hvs_catalog` maintained ~40 derived contract files under `contracts/generated/` rendered from Pydantic models by `tools/render_record_contracts.py`, creating heavy documentation churn on every schema adjustment while duplicating the source models themselves. At rebuild cutover, we remove `contracts/generated/` and `tools/render_record_contracts.py`, retaining only `docs/science-rules.md` (rendered from `rules.toml` and verified by tests) alongside concise human-facing docs.

## Considered Options

- **Keeping `contracts/generated/` regenerated in CI**: Rejected because Pydantic models and tests already serve as the executable schema source of truth, whereas ~40 generated Markdown/JSON files bloated diffs without preventing contract drift.

## Consequences

- `contracts/generated/` and `tools/render_record_contracts.py` remain untouched while legacy `hvs_catalog` runs side-by-side and are deleted at Phase 2 cutover.
- `docs/science-rules.md` stays generated from `rules.toml` because non-engineer readers and LLM extraction review rely directly on the human-readable scientific rules reference.
