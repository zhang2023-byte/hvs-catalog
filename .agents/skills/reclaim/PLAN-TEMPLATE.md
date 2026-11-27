# Live Progress Tracker (`PLAN.md`) Template

Read this in Phase 0 when initializing `<task_dir>/PLAN.md`.

## Separation of Concerns

Keep `PLAN.md` as a short, live construction dashboard so each kind of truth lives in one place:

- **Workflow & collaboration rules** → `SKILL.md` (linked at the top so fresh sessions read it immediately).
- **Hard-to-reverse architecture decisions** → `docs/adr/`.
- **Canonical domain terms** → `GLOSSARY.md`.
- **Per-module spec & interactive acceptance** → `<task_dir>/modules/<module>/{spec.md, explore.*, out/}`.

## Mandatory Update Triggers

1. **Phase 0 approved**: Create `PLAN.md`.
2. **Step 1 progress / downstream decision**: Record module details in `modules/<module>/spec.md`; put only brief cross-module reminders in `PLAN.md` Section 4.
3. **Step 2 + code-review complete**: Mark the module ready for Step 3 and link `modules/<module>/explore.*` (e.g., `explore.ipynb`).
4. **Step 3 approved & committed**: Mark the module Done, clear its finished reminders, and advance Section 1 to the next module.

## Template

```markdown
# <Project> — Reclaim Progress Tracker

> **Single sources of truth (read on session start)**:
> - Repo rules: `AGENTS.md`, `docs/maintenance.md` (if present)
> - Workflow (read and follow): `.agents/skills/reclaim/SKILL.md`
> - Architecture decisions: `docs/adr/`
> - Domain terms: `GLOSSARY.md`

## 1. Current Checkpoint (<YYYY-MM-DD>)

- **Completed**: <accepted & committed modules>
- **Active module**: Module <N> (`<name>`) — Step <1|2|3> (`<task_dir>/modules/<module>/`)
- **Next action**: <one exact sentence so a fresh session resumes immediately>

## 2. Repo & Local Asset State

- **Active branch**: `<branch>` (base `<commit>`)
- **Backup branch**: `<backup-branch>` (read-only, if rebuilding)
- **Local untracked assets** (preserve unless explicitly approved):
  - `<path>` — <role>

## 3. Module Roadmap

| # | Module | Status | Current Step | Module Folder |
|---|---|---|---|---|
| 1 | `<leaf>` | Done / Active / Pending | — | `modules/<mod>/` |

## 4. Downstream Notes (Unstarted Modules Only)

- **Module <N> (`<name>`)**: <1–3 bullets of decisions already settled during earlier modules; remove once Module <N> is accepted.>
```
