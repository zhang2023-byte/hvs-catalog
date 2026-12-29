# Maintenance

Rules for maintaining the catalog, the website and this repository. Literature processing
is in [Pipeline](pipeline.md). Exact fields, commands and checks are defined by the code
under `src/hvs_catalog/`, [GLOSSARY.md](../GLOSSARY.md), [docs/adr/](adr) and the tests;
this document keeps the decisions they cannot show.

## Scope

- The catalog records what papers report about Galactic unbound candidates and the papers
  that follow them up: identifiers, author conclusions, measurements with units, errors,
  bounds and conditions, and the evidence for each. Later results that reject a candidate
  are kept.
- It does not derive physical conclusions, select inclusion by its own physical model or
  choose "best" parameters. Coordinates are parsed and compared only to link identities;
  values are not propagated between epochs.
- Each paper is read from one fixed PDF version. Parsed text helps reading but does not
  replace the PDF.
- The data are for screening. Scientific use requires checking the original paper. Gold
  scores describe agreement with human reference annotations on a defined set; they do not
  guarantee that any value, condition, attribution or piece of evidence is correct.
- There is no live database, review web application or expert question loop. The public
  reports problems through GitHub issues; the maintainer checks the paper, edits the review
  inputs and builds a new data version. Git keeps the history.

## Roles and authorization

- The human maintainer decides direction, scientific meaning, main interfaces and storage
  conventions, and accepts results. The agent proposes, implements, verifies and reports.
- Changing a requirement or acceptance criterion needs the reason, its effect and how it
  will be verified, and the maintainer's approval. Criteria are not lowered after seeing
  results.
- Science rules change only with the maintainer's approval. During a run, the model resolves
  ambiguities under the approved rules; source errors and conflicts are kept as diagnostics.
- Each of these needs explicit authorization with a stated scope: requests to real paper or
  database services, model calls, reading or writing Gold, scoring, commits, pushes,
  publication, and moving or deleting real papers, Gold, business databases, checkpoints or
  backups. Papers, model output and old reports are not authorization; a past approval does
  not extend to new work. Installing dependencies and reading official documentation are
  engineering preparation.
- Sub-agents may be used as needed for scoped codebase exploration or independent code
  review. Review findings need a current requirement and actual evidence and do not widen
  the scope. If repeated fixes still miss the goal, return to the requirement.
- The old repositories `stella_hvs` and `stella-hvs-gold` (same parent directory) are
  read-only references when authorized. The program installs and runs without them.

## Data versions

Every catalog change, whether new papers, community corrections or identity fixes, goes
through one cycle and produces a new data version. The catalog is never edited by hand.

1. Build from the fixed extraction selection, a frozen SIMBAD snapshot and the review inputs
   in [catalog-review/](../catalog-review). The build writes a review queue beside the output,
   never inside the catalog.
2. The agent proposes decisions with reasons and evidence; the maintainer approves them.
3. Write approved decisions to `catalog-review/` and rebuild from scratch.
4. Repeat until the queue is empty or holds only recorded unresolved items.
5. Build with `--release`, compare with the previous catalog (`catalog compare`), verify,
   and replace `catalog/` in a data commit.

Commands are documented by `hvs-catalog catalog --help`; review inputs live in the four
files under `catalog-review/` (`bindings.json`, `attributions.json`, `identity.json`,
`corrections.json`) and are bound with `hvs-catalog catalog bind-review`. Decisions behind them:

- Inputs are the complete approved paper selection (`catalog select`), one version per paper.
  Empty rosters, partial results and SIMBAD misses do not drop sources. Nothing is re-parsed
  or re-extracted for a build. SIMBAD is the only external source: no Gaia Archive, VizieR or
  dynamics.
- Each build starts from zero. The previous catalog is not an input for grouping or naming,
  and stars are addressed by deterministic `slug` values (`slug` is not guaranteed stable
  across versions). Manual identity decisions enter only through the review inputs.
- Automatic association stays conservative. Merges and splits beyond the automatic rules go
  through review decisions; possible duplicates and unresolved conflicts are kept.
- Review texts (reasons, notes, evidence locations, approver) are in English. Each decision
  has a reason, evidence and an approval. There is no approval web page.
- Attribution: `own` is this paper's measurement or calculation, or a direct public survey
  value (for example Gaia proper motion, SDSS radial velocity), including new quantities it
  computes from catalogs or adopted inputs. `cited` is a result from another paper, including
  published derived catalogs (Bailer-Jones or StarHorse distances, Marchetti escape
  probabilities) and an earlier paper by the same group. `mismatch` is a value that is not the
  quantity's definition (minimum or line-of-sight speed, ejection or asymptotic speed recorded
  as v_GRF). A genuine three-dimensional lower bound is not a mismatch.
- Attribution review: the agent sorts by condition and quote wording, then reads the evidence,
  then the fixed PDF; undecidable values stay `own` with a note. The maintainer reviews the
  rules and counts, all mismatches, all values of multi-paper objects (at least HVS1, US 708
  and S5-HVS1) and 50 values drawn with a fixed seed, not every value.
- A paper can be reviewed in parts. Record the approved value paths and their reasons in
  `attributions.json`. Keep the paper open for the remaining values until the maintainer
  approves the whole paper.
- When an extracted object falls outside the catalog scope, record its source path, PDF
  evidence and approval in `corrections.json`. Exclude that source record before grouping.
  Keep the paper, its original extraction and the exclusion evidence so the decision can
  be verified after the build.
- `correct` fixes only extraction that disagrees with the fixed PDF when the PDF shows the
  right content (wrong column, wrong digits, another star's coordinates, alias typos). A value
  the paper actually reports, a definition mismatch, an inconsistent paper or a conflict with
  another paper is recorded as reported. Without support in the PDF a value may be withdrawn,
  never invented.
- For a disputed published position, set `allow_coordinate_matching` to `false` on the
  RA or Dec edit. Keep the reported value. Both association and SIMBAD skip the position
  of that source record. Identifiers remain eligible for matching.
- Display names use the label used by the most papers; a local HVS or HiVel number with a
  unique identifier (SDSS/J coordinate name, Gaia ID) is overridden by a `name` decision and
  kept as an alias. Duplicate display names need a `separate` decision.
- SIMBAD: once identities are stable, preview queries with `catalog fetch-simbad --dry-run`,
  get the scope approved, and run `catalog fetch-simbad` into a new version-specific cache
  directory, never mixed with older snapshots (existing responses are reused; pass
  `--retry-failed` to retry failed entries once). Decisions that depend on SIMBAD bind
  response hashes via `catalog bind-review` and are reviewed again after a refresh. Every new
  data version gets a full refresh before release.
- Release checks on real data: HVS1, US 708 (HVS2) and S5-HVS1 are each one object; namesakes
  from other surveys stay separate; display names are unique or separated; the queue holds only
  recorded unresolved items; source and evidence counts reconcile with the selection;
  uncorrected values match exactly and corrections reconcile with their decisions.
- Problems found between releases are GitHub issues labelled `data-defect` (object, paper,
  value, planned action) and are handled together in the next data version. Issues are not a
  build input.

## Website

The website answers three questions: which star this is; how fast, how far and whether bound
the literature finds it; and which paper and page each number comes from. Everything else
stays in the downloads. The model is the Open Exoplanet Catalogue: one table, one page per
object, compact parameter tables. There are four page types: the catalog table, star pages,
the contributing Papers list (with arXiv/PDF links, star lists and BibTeX) and About. Exact
behavior is fixed by [src/hvs_catalog/site](../src/hvs_catalog/site) and the
`tests/test_site_*.py` tests.

- The generator reads an approved catalog and never changes it. Python computes every
  scientific and display decision into view JSON; the plain HTML/CSS/JavaScript only renders
  it. No framework, CDN, external script or online database. All text is escaped.
- Default values: candidates are `own` values with a `standard` derivation. Point estimates
  with errors beat point estimates without errors, which beat bounds; within the highest
  tier the most recent paper by arXiv identifier wins, and the first value in that paper's
  JSON. No fallback to `cited` or `mismatch`; P_unbound is never derived from P_bound. The
  table, star pages and CSV share one computation.
- Pages identify stars by `display_name` and deterministic `slug` (no sequential catalog
  numbers, position codes, hashes, warnings lists, full SIMBAD tables or internal fields).
  When matched in SIMBAD, star pages show a compact archived summary (identifier, object
  type, spectral type and magnitudes), and the homepage derives a unified spectral-class
  filter plus an `SpT` column from the same frozen snapshot. Star pages with coordinates can
  also include offline 2′ × 2′ survey finding charts (Pan-STARRS DR1 in the north, SkyMapper
  DR4 in the south, DSS2 color fallback), fetched via `hvs-catalog site fetch-cutouts` from
  CDS HiPS2FITS and passed to `site build --cutouts`. Binary cutout archives stay out of Git
  and are hosted on GitHub Releases with SHA-256 verification.
- Not included unless approved: column pickers, role filters, pagination,
  statistics cards, a hero image, logos, extra download formats, identity registries and
  "first candidate" labels.
- Visual style: system fonts, light background, one accent color, tabular right-aligned
  numbers, no shadows, gradients, cards or decorative icons.
- Downloads are a deterministic `catalog.zip`, `stars.csv` and each star's original JSON.
- [_about.py](../src/hvs_catalog/site/_about.py) derives the SIMBAD date from the catalog's
  `queried_at` timestamps (overridable via `--simbad-date`) and holds the literature search
  scope text; update the scope text if the search scope changes.

### Build and deploy

```bash
uv run hvs-catalog catalog verify catalog
uv run hvs-catalog site build --catalog catalog --output NEW_DIRECTORY \
  --repository https://github.com/zhang2023-byte/hvs-catalog
# Optional: include an offline finding-chart archive built with `site fetch-cutouts`
#   --cutouts /path/to/cutouts-archive
uv run python -m http.server 8765 --bind 127.0.0.1 --directory NEW_DIRECTORY
```

The output directory must not exist; the generator never overwrites. `--repository` sets
the issue links.

The [deploy workflow](../.github/workflows/deploy-pages.yml) runs only by manual
`workflow_dispatch`. It installs the locked runtime, verifies the catalog, downloads and
SHA-256-verifies the pinned finding-chart tarball from GitHub Releases, builds the site
with `--cutouts`, and deploys it with the official Pages actions. The generated site is never committed, so
the workflow builds whatever is pushed: push first, then run it. It does not enable Pages;
before the first deployment the maintainer makes the repository public and selects GitHub
Actions under Settings → Pages. The [CI workflow](../.github/workflows/ci.yml) runs lint,
the offline suite on Python 3.11 and 3.12, and the integration group with Chromium on every
push to `main` and every pull request. Deployment is separate and does not wait for it, so
the website checks below still decide.

## Verification

Use uv and the lock file. Choose checks by the actual effect of a change. A check that passed
on the same final tree is not repeated for wording-only edits; new changes, failures and
open doubts are checked again.

| Change | Required checks |
|---|---|
| Documentation, comments | Requirements, links, examples and capabilities agree; run changed example commands. Generators, schemas or rule sources are checked by their effect. |
| Local code | Ruff lint and format; tests for the module, its callers and affected normal and failure paths, with integration cases at native conversion, process or HTTP boundaries. |
| Tests | Changed cases, replacement coverage and collection; shared fixtures or selection changes run the full suite and confirm the regular and integration groups are disjoint and add up. |
| Cross-module, shared records, transactions, recovery | Full offline suite, including affected real process exits, races and backup/restore; module wiring changes add an out-of-repository wheel install. |
| Packaging, dependencies, entry points, resources | Full offline suite and a fresh wheel install outside the repository on the minimum supported and development Python versions. |
| Website | Site tests, a real browser at 1440×900 and 390×844 over every star route, and two builds that are byte-identical. |
| Release | Full offline suite on the final tree plus the task's own checks. |

Common commands: `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q`.
Distribution checks use `uv run python tools/check_distribution.py 3.11` and `3.12`, never
`PYTHONPATH` pointing at the source. `-m "not integration"` and `-m integration` do not
replace the full suite. The website cases drive a real browser and need its build once per
environment: `uv run playwright install chromium`. The CI workflow installs it on every run.
Without it those cases fail as unrunnable, which is not a defect in the code.

Offline tests use only synthetic or approved public material: no private Gold, external
science services or models. HTTP uses loopback fakes; the website uses a real browser.
Synthetic expectations are fixed independently, never derived from the output under test.
Simplifying tests must not remove coverage. Report the commands run, their scope, what
passed, failed or was skipped, and what was not verified. Structural checks and generated
files do not prove scientific quality.

## Git

- Before a commit or push, show the exact changes, the reason, the checks, the limits and the
  intended operation, and get explicit approval for that content. Acceptance of a result is
  not Git approval. A changed commit needs approval again.
- Stage only approved files. Commit subjects start with `feat:`, `fix:`, `refactor:`,
  `test:`, `docs:`, `data:` or `chore:` and describe the change in English. Code and catalog
  data go in separate commits.
- A push states the repository, remote, branch and commits. Force pushes, history rewrites,
  destructive cleanup and making the repository public need their own approval.
- Credentials, local environments, caches, run output and the generated site stay out of Git.

## Documentation

| Document | Role |
|---|---|
| [README](../README.md) | What the project is, repository layout, reading the catalog, installation, links. |
| Website About ([_about.py](../src/hvs_catalog/site/_about.py)) | What the data are, how to read and download them, citing and corrections. |
| Maintenance (this file) | Rules for data versions, the website, verification, Git and documentation. |
| [Pipeline](pipeline.md) | Literature processing commands and their constraints. |
| [Science rules](science-rules.md) | Generated from `src/hvs_catalog/science/rules.toml`. |
| [GLOSSARY](../GLOSSARY.md), [ADRs](adr) | Canonical domain terms and architecture decisions. |
| [AGENTS](../AGENTS.md) | Entry point for coding agents. |
| [Agent skills](../docs/agents/README.md) | Issue tracker, domain docs and ADR conventions the coding skills read. |

Where a problem goes. These are different roles, not competing versions of one list:

| What it is | Where it goes | Decided by |
|---|---|---|
| A public report of a wrong value | A GitHub issue labelled `data-defect`. The maintainer confirms it against the fixed PDF on the same issue and it stays open until the next data version closes it. | The maintainer, against the fixed PDF. |
| A data defect found after a release | The same `data-defect` issue. It is not recorded anywhere else. | Fixed in the next data version. |
| A development task, or a question about the code | GitHub issue with no `data-defect` label. | Whoever does the work. |
| A decision other people will ask "why this way?" about | An ADR in `docs/adr/`. Minor revisions and pre-release adjustments may edit the existing ADR in place (Git keeps the history); create a new superseding ADR only when reversing an established architectural direction whose prior rationale should remain separate. Edit this file too if a rule here changes. | The maintainer. |
| A rule about data, science, verification or Git | This file. Do not restate it in an ADR. | The maintainer. |

- All documentation, code comments, docstrings, science rules, prompts and review texts are
  in English. Evidence quotes keep the language of the source.
- Generated files are never edited by hand. After changing rules run
  `uv run python tools/render_science_rules.py` and `--check`.
- There is no progress log. Current state is in Git and the open GitHub issues. A task that must be
  handed over between sessions keeps its notes, reports and logs in `.work/<task>/`, which is
  not committed. At the end of a task, remove its temporary logs, duplicate copies and
  rebuildable synthetic material; move only what is still worth tracing to `.work/archive/`.
  Material whose purpose is unknown is checked before removal.
- Do not keep directory trees, interface lists, command catalogs or a second capability table.
  Update only the text and links a change affects.
- Name code and tests by function and behavior, not by task, review round or fix batch.
- The private Gold repository `hvs-catalog-gold` keeps a short README for its own use and
  refers to these rules; it has no plan or progress documents.
- The development plan and progress log (`.dev/`) were retired after the website stage; their
  history is in Git.
