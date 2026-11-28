# Interactive Acceptance Guide (`explore.ipynb` / `explore.*`)

Read this in Step 3 before creating the module's interactive acceptance artifact in `<task_dir>/modules/<module>/`.

## Purpose & Scope Boundary

- **Automated tests (`pytest` / test suite)** own edge-case defenses, tamper/symlink rejections, lock conflicts, differential checks, and architecture redlines. Do **not** duplicate test dashboards, AST source inspectors, or synthetic tamper demos inside the acceptance notebook.
- **The acceptance artifact (`explore.ipynb` or stack-native `explore.*`)** walks a **single core business happy path end-to-end** on real inputs so the maintainer can click through cell by cell and see the real core deliverables land on disk as expected.

## Layout & Medium

Each module keeps all task artifacts in one dedicated folder:

```text
<task_dir>/modules/<module>/
├── spec.md          # Step 1 agreed specification
├── explore.ipynb    # Step 3 pre-executed, single-path end-to-end acceptance walkthrough
├── inputs/          # Optional real upstream artifacts or cached real samples used by the walkthrough
└── out/             # Real files/folders written when running the walkthrough
```

- **Jupyter Notebook (`explore.ipynb`, default)** whenever a kernel exists for the stack, pre-executed with saved cell outputs so the maintainer can inspect results immediately or run cells top-to-bottom.
- **Stack-native executable walkthrough (`explore.<ext>` + saved output transcript)** only when the runtime has no notebook kernel.

## Input & External-Call Rules

- **Prefer real data over synthetic fixtures**: Reuse real upstream module outputs or real repository data whenever available (for pure leaf modules with no upstream artifacts, use 1–2 minimal excerpts from real rules or real papers). Never bury the notebook under hundreds of lines of fake-data builders.
- **Safe re-run gate for paid/network calls**: Whenever a core step talks to an external or paid API (arXiv, MinerU, LLM, live SIMBAD, etc.), place an explicit `REFRESH_LIVE = False` flag at the top of that cell so repeated **Run All** clicks reuse locally cached real artifacts at zero cost; set it to `True` only when intentionally refreshing from the live service.
- **Authorization first**: If gathering initial real samples requires live external/paid requests, obtain explicit scope approval from the maintainer before running them.

## Required Structure

1. **Setup Cell**:
   - Walk up from `Path.cwd()` to locate the repository root (`pyproject.toml` or `.git`) and wire `src/` onto `sys.path` if needed.
   - Point to the module's real inputs (`inputs/` or upstream artifacts) and reset/recreate `out/` cleanly on every run.
2. **Core Business Flow (One Short Step per Stage)**:
   - Pair every code cell with a short plain-language Markdown cell right above it answering three questions in 2–4 lines:
     1. What inputs enter this step?
     2. What business operation does this step perform?
     3. What on-disk files or key output fields should the maintainer inspect to verify it succeeded?
   - Keep each code cell brief (roughly **5–25 lines**): call public module APIs directly and print the key summary and generated file paths. Avoid long helper scaffolding inside the notebook.

## Pre-Execution Check

Run every cell in order from a clean `out/` directory and save all outputs inside the notebook. Confirm zero errors, clean `out/` artifacts, and clear readable outputs before presenting Step 3.
