# Interactive Acceptance Notebook (`explore.ipynb`) Guide

Read this in Step 3 before creating `<task_dir>/modules/<module>/explore.ipynb`.

## Layout

Each module keeps all of its task artifacts in one dedicated folder:

```text
<task_dir>/modules/<module>/
├── spec.md          # Step 1 agreed specification
├── explore.ipynb    # Step 3 pre-executed interactive walkthrough + live test dashboard
└── out/             # Real files/folders written by running explore.ipynb
```

## Required Notebook Structure

### Setup Cell
- Walk up from `Path.cwd()` to locate the repository root (`pyproject.toml` or `.git`) and add `src/` to `sys.path`.
- Reset and recreate `<task_dir>/modules/<module>/out/` so every run starts clean.

### Part 1 — Public Capabilities Walkthrough (One Cell per Capability)
- Exercise each public capability with **rich, representative multi-case scenarios** (partial failures, index shifts, multiple warning categories, optional fields, explicit `failed` states).
- Print actual generated on-disk files (JSON, Markdown, directory listings) so every field is visible directly in the notebook output.
- Demonstrate 2–4 concrete malformed-input or tamper rejections per seam, printing the actual raised errors and restoring tampered files in `finally:` so `out/` stays valid.

### Part 2 — One-Stop Live Test Dashboard
1. **Full-suite summary cell**:
   - Run `pytest` with `[sys.executable, "-m", "pytest", "<test_target>", "-v", "--tb=short", "--color=no"]` and strip ANSI escapes (`\x1b\[[0-9;]*m`) so IDE kernels with `FORCE_COLOR=1` parse cleanly.
   - Map every test function name to a concise one-line explanation in the maintainer's working language, grouped by test file with pass/fail badges and parametrized counts (`x17`, `x12`).
   - Print raw `proc.stdout` and `proc.stderr` whenever parsed test count is `0`.
2. **Keyword inspector cell**:
   - Expose a single editable `KEYWORD = "..."` variable at the top of the cell.
   - Parse matching test files with `ast` to print the full source of every matching test function, then run `pytest -v -k <KEYWORD>` live below it.

## Pre-Execution Check

Execute every code cell of `explore.ipynb` in order with `FORCE_COLOR=1` set in the environment and save the real outputs inside the `.ipynb` file. Confirm zero exceptions, zero missing test descriptions, and 100% passing tests before presenting Step 3.
