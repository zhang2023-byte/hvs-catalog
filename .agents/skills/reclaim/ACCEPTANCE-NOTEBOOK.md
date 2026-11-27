# Interactive Acceptance Guide (`explore.ipynb` / `explore.*`)

Read this in Step 3 before creating the module's interactive acceptance artifact in `<task_dir>/modules/<module>/`.

## Layout & Medium

Each module keeps all of its task artifacts in one dedicated folder:

```text
<task_dir>/modules/<module>/
├── spec.md          # Step 1 agreed specification
├── explore.ipynb    # Step 3 pre-executed interactive walkthrough + live test dashboard (or stack-native explore.*)
└── out/             # Real files/folders written by running the acceptance artifact
```

- **Jupyter Notebook (`explore.ipynb`, default)** whenever a kernel exists for the stack (Python, TypeScript via Deno kernel, Julia, R, Rust `evcxr`), pre-executed with saved cell outputs so the maintainer can inspect outputs immediately and edit/re-run cells live.
- **Stack-native executable walkthrough (`explore.<ext>` + saved output transcript/HTML)** only when the runtime has no notebook kernel (e.g., Go/C or browser-rendered UI modules).

## Required Structure

### Setup Cell / Block
- Walk up from the current working directory to locate the repository root (project manifest or `.git`) and wire the local source path if needed.
- Reset and recreate `<task_dir>/modules/<module>/out/` so every run starts clean.

### Part 1 — Public Capabilities Walkthrough (One Cell / Section per Capability)
- Exercise each public capability with **rich, representative multi-case scenarios** (partial failures, index shifts, multiple warning categories, optional fields, explicit `failed` states).
- Print actual generated on-disk files or payloads (JSON, Markdown, directory listings) so every field is visible directly in the output.
- Demonstrate 2–4 concrete malformed-input or tamper rejections per seam, printing the actual raised errors and restoring tampered files in cleanup (`finally` / `defer`) so `out/` stays valid.

### Part 2 — One-Stop Live Test Dashboard
1. **Full-suite summary**:
   - Run the module's test target via the project's test runner with color flags disabled and ANSI escapes stripped (`\x1b\[[0-9;]*m`) so IDE runners with `FORCE_COLOR=1` parse cleanly.
   - Map every test case name to a concise one-line explanation in the maintainer's working language, grouped by test file with pass/fail badges and parametrized counts (`x17`, `x12`).
   - Print raw `stdout` and `stderr` whenever parsed test count is `0`.
2. **Keyword inspector**:
   - Expose a single editable `KEYWORD = "..."` variable at the top of the cell/section.
   - Parse matching test files (via AST or structured parser) to print the full source of every matching test case, then run the test runner filtered by `<KEYWORD>` live below it.

### Python / `pytest` Mechanics
- **Root & import setup**: Walk up from `Path.cwd()` to `pyproject.toml` or `.git` and prepend `src/` to `sys.path`.
- **Summary runner**: Invoke `[sys.executable, "-m", "pytest", "<test_target>", "-v", "--tb=short", "--color=no"]` and strip ANSI escapes before parsing.
- **Keyword inspector**: Parse matching test files with Python `ast` to print matching `test_*` function source, then run `pytest -v -k <KEYWORD>`.

## Pre-Execution Check

Execute every cell/section in order with `FORCE_COLOR=1` set in the environment and save the real outputs inside the artifact. Confirm zero unhandled exceptions, zero missing test descriptions, and 100% passing tests before presenting Step 3.
