---
name: safe-iteration
description: >-
  Use when executing medium-to-large features, multi-module refactors, or phased milestones
  (L2/L3, ≥4 files or cross-layer work) to prevent context window overflow and attention
  dilution via four-stage isolation (Explorer -> Planner -> Coder -> Reviewer), low-noise
  verification, and structured cross-session handoff.
---

# Safe Four-Stage Iteration Workflow (`PITFALL #22`)

Use [project subagents](../../../docs/NATIVE_AGENTS.md) only for bounded read-only assignments. `relay_engineer` may assess scope, while a fresh `relay_qa` can independently review actual changes. Only the registered parent writes code. An unavailable custom role must be reported accurately. An independent read-only reviewer with access to the candidate can still complete the review.

Start with `inbox --open --brief` and inspect only relevant IDs. Follow [the request workflow](../../../docs/REQUESTS.md) for confirmed scope, version planning, verification evidence and user acceptance. Preserve ticket IDs and the next action in the handoff. A green test run alone cannot close a ticket.

Keep the main conversation clean, sharp, and within a single verifiable checkpoint by separating **exploration**, **planning**, **coding**, and **independent review**.

## Stage 0 — Scope & Session-Split Gate

Before reading broad areas of the codebase:
1. Estimate touched core files, approximate diff scope, and layers (`src/` engine, `src/storage/` schema, `ui/` pages, live-DB calibration, docs).
2. **Single-session comfort budget**: **≤ 10–15 core files** ending at one green checkpoint for the required test scope.
3. If the task crosses both deep backend engine changes and broad multi-page UI wiring / real-DB calibration, **split upfront** into:
   - **Session A**: core engine + schema/contracts + unit tests;
   - **Session B**: UI wiring + smoke/E2E tests + real-DB spot-check + living docs.
4. **Never chain a new phase** into an already-heavy session. Use a fresh chat and the Stage 4 handoff for the next phase.

## Stage 1 — Read-Only Exploration

For call chains across > 3 files or multi-page UI states, delegate targeted exploration. Follow [AI_COLLABORATION.md](../../../docs/AI_COLLABORATION.md) §§1–2 for roles and authorization.

- **Codex**: Use a native subagent with a scoped, read-only assignment. Give it the goal, relevant paths and output limits. If unavailable, the writer may do targeted reads directly. Reserve independent review for a fresh agent.
- **Antigravity**: Use `invoke_subagent(TypeName="research", ...)`, with `Model="flash"` for discovery and `Model="inherit"` for complex state machines or impact analysis.
- **Mandatory Explorer Output Contract** (include in the subagent prompt so the return value never bloats the main session):
  - **Hard cap**: ≤ 40 lines total, zero raw source dumps.
  - **Required 4 sections**:
    1. **Target locations**: `path:Lstart-Lend` + key functions/classes.
    2. **Callers & contracts**: upstream/downstream callers, facade exports (`src/db.py`, `src/history_store.py`, `ui/tab_market.py`), and relevant `DATA_CONTRACTS.md` entries.
    3. **Existing test coverage**: test files and fixtures to extend or keep green.
    4. **Risks & edge cases**: ≤ 5 concrete bullets (e.g., `PITFALLS.md` traps, locks, empty-state paths).

> For localized reads, inspect the relevant files directly.

## Stage 2 — Planner Alignment (Externalize State)

- Ground the change list in the Explorer report + `docs/DATA_CONTRACTS.md` + `docs/PITFALLS.md`.
- State scope, acceptance criteria and verification plan. For high-risk work, obtain the counterexamples required by the collaboration agreement before coding. Resolve new business definitions with the user. Use a short in-chat plan or Antigravity's `/plan` or `/grill-me` where available.

## Stage 3 — Focused Coder Loop (Low-Noise Discipline)

- **Targeted reads**: For files > 300 lines, pass explicit `StartLine`/`EndLine` ranges instead of re-reading entire files.
- **Single-threaded writes**: Keep edits sequential in the main session (parallelism is for exploring and reviewing; avoid parallel write agents editing shared contracts/facades).
- **Low-noise iterative tests**: During coding, run only the relevant test module with compact failure output to prevent tool-output bloat:
  ```powershell
  & '.\.venv\Scripts\python.exe' -m pytest tests/test_<target>.py -q --tb=short
  ```
- Use the [test scope policy](../../../docs/REQUESTS.md#test-scope) for sign-off. Request a fresh full suite for release.

## Stage 4 — Independent Reviewer Gate & Cross-Session Handoff

1. **Prepare the candidate**: Include required updates to `docs/DATA_CONTRACTS.md` and living docs per `.agents/rules/iteration-discipline.md`. Identify all changed and new files in scope.
2. **Independent Diff Review**: Apply [diff-review-workflow](../diff-review-workflow/SKILL.md) to the L2/L3 candidate using the current client's review path. The writer verifies findings and fixes confirmed blockers and major issues.
3. **Verification** Run `py_compile` on changed Python modules, `python -m src.config`, and the required verification plan (0 errors, 0 warnings). Record the scope and any evidence reuse. If files change after review, verify the affected behavior and obtain focused review of the delta, including any late documentation changes.
4. **Structured Handoff** (whenever pausing or handing off between split sessions, e.g. 3A → 3B):
   - The registered engineer checks `inbox` and `audit` under [the handoff rules](../../../docs/AI_COLLABORATION.md#roles), then records the checkpoint in gitignored `ENGINEERING.local.md`. Keep private data out of the engineering handoff.
     ```markdown
     ### Session Handoff (<Stage>, YYYY-MM-DD)
     - **HEAD**: `<commit-sha>` on `<branch>` (or working-tree status)
     - **Done**: <concise bullet list of completed modules & contracts>
     - **Verified**: required suite and scope (<N> passed, 0 warnings) + <real-DB spot-check if applicable>
     - **Next Slice**: <exact next session scope & untouched files>
     - **Next Session Starter**: `核对用户指定的主写、ENGINEERING.local.md 和本地需求，接续 <Next Slice>`
     ```
