# Literature pipeline

How papers become extraction results, and the constraints on each stage. Catalog builds
from these results are in [Maintenance](maintenance.md#data-versions). Real services, model
calls and Gold access need the authorization described there. Exact options are in each
command's `--help`; all CLI subcommands emit formatted JSON to `stdout` and single-line
redacted diagnostics to `stderr`.

## Flow

Prepare (`init` → `discover` → `download` → `parse`, or offline `import`) → extract (`run` /
`resume` / `retry-network` / `retry-failed` / `finalize`) → catalog (`select` → `fetch-simbad`
→ `build` → `verify`) → site (`site build`). The maintainer chooses papers, versions and scope; the
agent runs the stages through the shared CLI and reports. No stage starts the next one.

### Prepare papers

Dates, search terms, paths and scope are chosen by the operator. Every command takes explicit
paths (`--root DIR`); there is no SQLite database and no hardcoded `.work/` path. Search,
download and MinerU parsing contact external services; `init`, `import` and `status` are
offline.

```bash
hvs-catalog prepare init --root /path/to/workspace --batch sample --from 2026-01-01 --to 2026-01-31 --term "hypervelocity star"
hvs-catalog prepare discover --root /path/to/workspace --batch sample
hvs-catalog prepare download --root /path/to/workspace --batch sample
hvs-catalog prepare parse --root /path/to/workspace --batch sample --env-file /path/to/.env
hvs-catalog prepare status --root /path/to/workspace --batch sample --output /path/to/reports
```

For individual arXiv papers without a batch, `prepare download` and `prepare parse` also
accept `--id` directly (without `--batch`).

Parsing uses the official MinerU v4 `vlm` API with `MINERU_TOKEN`. Credentials come from the
process environment or an explicit private file (`--env-file` or `--api-key-file`) and never
enter Git. Each prepared paper lands as a self-contained `PreparedPaper` directory under
`<root>/prepared/<safe-arxiv-id>/` (`paper.pdf`, `metadata.json`, `prepared.json`,
`mineru.zip`, `images/`).

### Extract

Inspect supported models, write an extraction configuration and check it offline:

```bash
hvs-catalog extract models
hvs-catalog extract config > /path/to/extraction.json
hvs-catalog extract check --config /path/to/extraction.json
hvs-catalog extract preview --paper /path/to/workspace/prepared/2601.00001 --step roster --config /path/to/extraction.json
```

Run extraction for one or more papers (or all prepared papers under `--root`), with optional
`--prepared-dir`, `--extraction-dir` and `--results-dir` overrides for multi-round
experiments sharing one `prepared/` directory:

```bash
hvs-catalog extract run --root /path/to/workspace --config /path/to/extraction.json --env-file /path/to/.env
hvs-catalog extract status --root /path/to/workspace
```

`extract run` performs roster and quantities (use `--scope roster` to stop after the roster
stage). Only complete full extractions are delivered automatically. Partial and failed papers
stay open in `extraction/` for review and can be retried more than once. When review determines
that another retry will not resolve the remaining failures, use `extract finalize --id` to
close the paper and deliver its result. Final results land under `<root>/results/<safe-arxiv-id>/`
with `run.json`, `literature_contribution.json` (when `complete` or `partial`) and
`evidence_audit.json`. `complete`, `partial` and `failed` describe delivery, not scientific
correctness. `extract resume` continues interrupted work using its frozen configuration.
`extract retry-network` handles proven-unsent network failures.

`extract retry-failed` uses the frozen configuration to rerun failed roster and quantities
steps in open papers. Repeat `--id` to select papers, or omit it to select all open extractions.
If a paper still has failed steps after a retry, it remains open and the command exits with
code `3`. Each retry archives the step's previous
records in its numbered `history/` directory and starts a new submission with the usual
correction budget. Archived requests remain part of recorded usage. Complete and partial
steps keep their existing records. A failed roster can be retried only when there are no
existing star records, because a new roster can assign its indices to different stars.
Unconfirmed requests remain subject to `extract resume` safeguards.

## Sources and materials

- Search queries each term over monthly windows (with optional `--category` filters), checks
  the UTC first-submission date, merges by bare arXiv ID and keeps every matching term.
  Downloading pins the latest version at download time; a retry never switches version. Each
  workspace holds one fixed PDF version per paper and refuses different content; a new
  version needs a new workspace. No scheduled searches, automatic new-version handling or
  journal crawling.
- arXiv requests are serialized per local workspace across processes via file lock, at least
  three seconds apart on one connection. Server cooldowns are respected; temporary errors
  retry a limited number of times; refusal stops.
- PDF admission checks type, size (200 MiB), page count (600), page structure and encryption.
  Local imports (`prepare import`) state identity, version, title, authors and provenance.
- Parsing uploads the original bytes to the MinerU v4 `vlm` batch API with English, formula
  and table recognition on and OCR off, in chunks of up to 50 files per batch. Its content is
  mapped directly to page, block and image indices; nothing is rewritten or filled in. Unknown
  batch creation is never resubmitted; resuming queries known tasks only.
- Model material keeps official text, tables, author captions and original images and drops
  parser-generated image descriptions. Steps select up to the route's image cap (tables first,
  then other images) and transmit selected images in original paper order. Text-only mode
  sends no images and cannot cite them.

## Science rules and model input

- [rules.toml](../src/hvs_catalog/science/rules.toml) is the only source of the model's
  science rules: four approved rules and the definitions and common units of 11 quantities.
  Its reading copy is [science-rules.md](science-rules.md). Changes to meaning need the
  maintainer's approval.
- System prompts ([prompts.toml](../src/hvs_catalog/extract/prompts.toml)) contain only the
  task, science rules, material description and submission behavior; field filling lives in
  the tool descriptions and schemas. Prompts never contain Gold, scores, review decisions or
  run management.
- Models, routes and parameters come from [models.toml](../src/hvs_catalog/extract/models.toml)
  via two channels: DeepSeek official API (`DEEPSEEK_API_KEY`) and Token Dance
  (`TOKENDANCE_API_KEY`). Actual sent and omitted parameters are recorded; frozen
  configurations do not follow default changes. Changing one step's model does not affect the
  other step.
- All local extraction requests share one file-locked rate limit. Only isolated network
  failures retry (connection errors before sending, 429, temporary 5xx/408/499, broken streams
  and timeouts); authentication, format, parameter, size and `completion_unknown` failures
  never auto-retry.

## Extraction and evidence

- The roster model expands identifier ranges and submits each star; the program never guesses
  members. Quantities are submitted per star as `quantities → quantity + values`.
- Original number strings, error and bound forms, units, conditions, sources and evidence are
  kept as written. Nothing is evaluated, converted, zero-padded or completed. One-sided
  errors, zeros, negatives and multiple values are valid. Endpoint inclusion is filled only
  when stated.
- Each roster task and each star's quantities get an initial submission plus at most two full
  corrections with full revalidation. When corrections run out, the latest readable round is
  used; rounds are never spliced or chosen by valid count. Invalid stars or values are dropped
  whole with their reasons; other valid results are kept. A legal empty roster is a complete
  delivery.
- Text evidence is checked for page, block and quote; image evidence only for location and
  binding, not content. A non-verbatim quote is recorded as a warning in `evidence_audit.json`
  and does not block results. Invalid JSON or schema, missing locations, unsent images and
  broken bindings are hard errors.

## Storage and recovery

- All persistent state lives in plain versioned JSON files (`format_version: 1`) with atomic
  writes and `fcntl.flock` directory locks (see [ADR 0001](adr/0001-pure-filesystem-deep-modules.md)).
  There is no SQLite database.
- `PreparedPaper` and `FinalLiteratureResult` (see [ADR 0002](adr/0002-final-literature-result-delivery-seam.md))
  are self-contained directories that can be copied or moved freely; readers verify SHA-256
  digests and reject symlinks and path traversal.
- Interrupted runs (`Ctrl-C`, exit code `130`) release workspace locks and preserve on-disk
  progress for `prepare` and `extract resume`. Resumable incomplete outcomes exit with code `3`.

## Gold and offline scoring

- Gold lives in the private repository `hvs-catalog-gold`: per paper `data/<safe-arxiv-id>/`
  with `paper.pdf` (ignored by Git) and a human-confirmed `annotation.json`. Changes go
  through `gold check`, `gold compare`, `gold inspect-save`, maintainer confirmation, and
  atomic `gold save --expected-new ...` (see `hvs-catalog gold --help`).
- Scoring is strictly offline (`hvs-catalog score run --manifest FILE --output DIR`), taking
  an explicit manifest that maps each paper to its Gold directory and `FinalLiteratureResult`
  directory (or omitted for missing deliveries). It writes a frozen `scoring-inputs.json`,
  `scoring-report.json` and CSV tables, and replays identically via `score replay`.
- Compare two or more rounds on the same plan with
  `hvs-catalog score compare --report LABEL=PATH --report LABEL=PATH --output DIR`, which
  writes `comparison.json` and `comparison.md`.
- Experiments fix materials, code, rules, prompts, model parameters, rounds, concurrency,
  retries, metrics, budget and stop conditions in advance and get approval. The overall API
  budget reference is 1000 RMB; warn and wait before a run that may exceed 100 RMB. Failures,
  empty and partial results stay in the denominator.
- Gold50 was used in development; results on it are not a blind test. An independent
  evaluation freezes the tested versions first and uses papers not used in development.
