# HVS Catalog

Domain vocabulary for extracting hypervelocity star candidates and measurements from literature and publishing a verifiable catalog.

## Language

**Science Rules**:
The canonical English clauses (`S01`–`S04`) and 11 physical quantity definitions in `rules.toml` that govern what stars and values qualify for inclusion.
_Avoid_: Extraction config, prompt rules

**Prepared Paper**:
A self-contained per-paper folder (`paper.pdf`, `metadata.json`, `prepared.json`, optional `mineru.zip`, and `images/`) handed from `prepare` to `extract`, indexing text (`T:pX-bY`) and image (`I:pX-bY`) locations.
_Avoid_: Source package, extraction input bundle

**Roster**:
The first-stage list of eligible candidate stars (`candidates_found` or `follow_up`) identified in a single paper before per-star quantity extraction.
_Avoid_: Object list, candidate index

**Literature Contribution**:
A single paper's validated scientific output (`literature_contribution.json`) recording paper metadata, retained stars with raw reported values and evidence, and notes.
_Avoid_: Science record, extraction payload

**Evidence Audit**:
A non-blocking report (`evidence_audit.json`) listing text quotes that did not appear verbatim in their cited text block (`whitespace_difference`, `exact_match_elsewhere`, or `unknown`).
_Avoid_: Quote policy, validation errors

**Final Literature Result**:
A self-contained per-paper delivery folder (`results/<safe-arxiv-id>/`) handed from `extract` to `catalog` and `evaluate`: three files (`run.json`, `literature_contribution.json`, `evidence_audit.json`) for `complete`/`partial`, or one file (`run.json`) for `failed`.
_Avoid_: Run archive, delivery bundle

**Released Catalog**:
The published `catalog/` directory (`manifest.json`, paper/star indices, per-star JSON, and provenance) consumed by `site` and external astronomers.
_Avoid_: Star database

**Workspace**:
The Git-ignored local directory (`workspace/`) holding long-lived operational literature and catalog-build data (`literature/{staging,prepared,extraction,results}/`, `catalog-builds/`), distinct from ephemeral scratch notes in `.work/`.
_Avoid_: Business space, `.work` data
