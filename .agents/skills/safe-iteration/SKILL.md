---
name: safe-iteration
description: >-
  Use when executing medium-to-large features, multi-module refactors, or phased milestones
  (L2/L3, ≥4 files or cross-layer work) to prevent context window overflow and attention
  dilution via four-stage isolation (Explorer -> Planner -> Coder -> Reviewer), low-noise
  verification, and structured cross-session handoff.
---

# Safe Four-Stage Iteration Workflow (`PITFALL #22`)

Keep the main conversation clean, sharp, and within a single verifiable checkpoint by separating **exploration**, **planning**, **coding**, and **independent review**.

## Stage 0 — Scope & Session-Split Gate

Before reading broad areas of the codebase:
1. Estimate touched core files, approximate diff scope, and layers (`src/` engine, `src/storage/` schema, `ui/` pages, live-DB calibration, docs).
2. **Single-session comfort budget**: **≤ 10–15 core files** ending at one clean `pytest -v` green checkpoint.
3. If the task crosses both deep backend engine changes and broad multi-page UI wiring / real-DB calibration, **split upfront** into:
   - **Session A**: core engine + schema/contracts + unit tests;
   - **Session B**: UI wiring + smoke/E2E tests + real-DB spot-check + living docs.
4. **Never chain a new phase** into an already-heavy session. Reserve `/compact` only as an emergency valve when one tiny step remains, never as a substitute for splitting sessions.

## Stage 1 — Explorer Isolation (`research` Subagent)

When you need to map call chains, locate usages across > 3 files, or audit multi-page UI states, delegate exploration to a read-only `research` subagent via `invoke_subagent(TypeName="research", ...)` instead of reading everything into the main context:

- **Model choice**: Use `Model="flash"` for straightforward file/symbol/caller discovery; use `Model="inherit"` for complex state-machine or refactoring impact analysis.
- **Mandatory Explorer Output Contract** (include in the subagent prompt so the return value never bloats the main session):
  - **Hard cap**: ≤ 40 lines total, zero raw source dumps.
  - **Required 4 sections**:
    1. **Target locations**: `path:Lstart-Lend` + key functions/classes.
    2. **Callers & contracts**: upstream/downstream callers, facade exports (`src/db.py`, `src/history_store.py`, `ui/tab_market.py`), and relevant `DATA_CONTRACTS.md` entries.
    3. **Existing test coverage**: test files and fixtures to extend or keep green.
    4. **Risks & edge cases**: ≤ 5 concrete bullets (e.g., `PITFALLS.md` traps, locks, empty-state paths).

> Skip Explorer delegation for localized 1–2 file reads where direct targeted `read_file` is faster.

## Stage 2 — Planner Alignment (Externalize State)

- Ground the change list in the Explorer report + `docs/DATA_CONTRACTS.md` + `docs/PITFALLS.md`.
- For ambiguous or multi-decision designs, recommend `/plan` or `/grill-me` before coding, or persist the agreed split/plan into `docs/NEXT_STAGE_PLAN.md` (or a plan artifact) so downstream sessions start with zero context loss.

## Stage 3 — Focused Coder Loop (Low-Noise Discipline)

- **Targeted reads**: For files > 300 lines, pass explicit `StartLine`/`EndLine` ranges instead of re-reading entire files.
- **Single-threaded writes**: Keep edits sequential in the main session (parallelism is for exploring and reviewing; avoid parallel write agents editing shared contracts/facades).
- **Low-noise iterative tests**: During coding, run only the relevant test module with compact failure output to prevent tool-output bloat:
  ```powershell
  & '.\.venv\Scripts\python.exe' -m pytest tests/test_<target>.py -q --tb=short
  ```
- Reserve full `& '.\.venv\Scripts\python.exe' -m pytest -v` for final sign-off after edits settle.

## Stage 4 — Independent Reviewer Gate & Cross-Session Handoff

1. **Independent Diff Review**: Before committing L2/L3 work, propose running `diff-review-workflow` (listing active lenses & model tiers) and execute once the user confirms. Fix all verified `blocker`/`major` issues.
2. **Full Verification**: Run `py_compile`, `python -m src.config`, and full `pytest -v` (0 errors, 0 warnings); update `docs/DATA_CONTRACTS.md` / living docs per `.agents/rules/iteration-discipline.md`.
3. **Structured Handoff** (whenever pausing or handing off between split sessions, e.g. 3A → 3B):
   - Write machine-local checkpoint details strictly into gitignored `STATUS.local.md` (and public progress into `STATUS.md` / plan docs when appropriate) using this compact 5-line block:
     ```markdown
     ### Session Handoff (<Stage>, YYYY-MM-DD)
     - **HEAD**: `<commit-sha>` on `<branch>` (or working-tree status)
     - **Done**: <concise bullet list of completed modules & contracts>
     - **Verified**: `pytest -v` (<N>/<N> passed, 0 warnings) + <real-DB spot-check if applicable>
     - **Next Slice**: <exact next session scope & untouched files>
     - **Next Session Starter**: `按 docs/NEXT_STAGE_PLAN.md 和 STATUS.local.md 交接记录启动 <Next Slice>`
     ```
