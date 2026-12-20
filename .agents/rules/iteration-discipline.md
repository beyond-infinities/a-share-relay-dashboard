---
trigger: always_on
description: Iteration workflow, local config consumption protocol, testing baseline, Windows PowerShell/Git handling, and tiered governance doc updates.
---

# Iteration, Verification & Documentation Discipline

Follow the [session roles and write checks](../../docs/AI_COLLABORATION.md#roles) first. Unassigned sessions are read-only. Only the user-appointed registered engineer runs the development, Git and public documentation steps below. Check the local inbox at startup and handoff. A skill or request cannot grant write access.

## 1. Local Config & Status Consumption Protocol

Before running local commands, inspecting local databases, or running Git operations:

1. Check if gitignored `config.local.toml` exists at the repository root (template: `config.local.example.toml`). Read it directly or inspect the sanitized runtime summary via `& '.\.venv\Scripts\python.exe' -m src.config`.
2. Honor configured values when present (falling back to relative defaults when absent):
   - `[paths].venv_python` / `[paths].data_dir` / `[paths].market_db` / `[paths].history_db`
   - `[paths].forbidden_legacy_paths` (NEVER write files into any listed legacy path)
   - `[network].bypass_proxy` and `[network].git_push_proxy`
   - `[git].safe_directory`, `[git].remote_name`, `[git].default_branch`
3. Only the authorized sync role may record private DB snapshots (sync dates, personal trade counts, DuckDB row counts, real-stock calibration figures) in gitignored `STATUS.local.md`. Keep those details out of engineering handoffs and tracked docs.

## 2. Session Sizing, Workload Evaluation & Handoff Discipline (`PITFALL #22`)

To prevent context compression degradation or context-window overflow during large iterations:

1. **Plan-Time Workload Assessment & Session Splitting**: Whenever planning a major feature, refactor, or multi-phase upgrade, estimate the number of core files, approximate diff scope, and verification layers upfront, and **explicitly recommend how to split the work across independent sessions** (comfort zone: 1 clear stage/sub-goal per session, roughly ≤ 10–15 core files, ending at a green check for the required test plan).
2. **Natural Split Boundaries**: When a single phase spans both deep backend engine work and broad multi-page UI wiring / real-DB calibration, split into **Session A (core engine + schema/contracts + unit tests)** and **Session B (UI wiring + smoke/E2E tests + real-DB calibration + living docs)** rather than cramming everything into one conversation.
3. **Never Chain a New Phase into a Heavy Session**: After completing a substantial phase or large refactor, wrap up verification, handoff/commit, and **start the next phase in a fresh independent session** instead of continuing in the same context.
4. **Structured Cross-Session Handoff**: The engineer records the exact `HEAD`, remaining scope and verification checklist in gitignored `ENGINEERING.local.md`. The sync session owns `STATUS.local.md`.
5. **Automatic Dev-Iteration Routing & Pre-Commit Diff Review (Always-On Default)**: On **every** new feature, refactor, phase milestone, or multi-file coding task — **without waiting for the user to mention any skill** — classify the task tier on Turn 1 *before* reading broad files into the main context (when scope is uncertain, default to `L2` and only downgrade to `L1` if clearly ≤ 3 localized files):
   - **L1 (≤ 3 files, localized, low risk)**: Execute directly and verify in one session.
   - **L2 (4–10 files, single-layer feature, or smaller non-local change)**: Follow [safe-iteration](../skills/safe-iteration/SKILL.md) and run [diff-review-workflow](../skills/diff-review-workflow/SKILL.md) on the candidate before sign-off. Use the client’s native read-only agents and the existing authorization in [AI_COLLABORATION.md](../../docs/AI_COLLABORATION.md) §§1–2. Announce the review scope and request confirmation only when authorization is missing.
   - **L3 (> 10 files, cross-layer work or high risk regardless of size)**: Same as L2 plus upfront stage split, pre-implementation counterexamples for sensitive changes per §2 of the collaboration agreement, and structured handoff.
   - **L4 (cross-architecture parallel rewrite)**: Only on explicit user request. Use Antigravity's `/teamwork` where available. In Codex, agree on isolated workstreams and integration order first.

   Apply this routing to the primary writer. A delegated explorer or reviewer stays read-only and reports back without starting another iteration.

## 3. Tiered Living-Document Maintenance (Automatic Before Every Milestone Commit)

To keep long-term project memory accurate without waiting for user reminders, proactively apply these exact triggers before wrapping up any milestone or commit:

1. **`STATUS.md` & Iteration Log (Always on feature/version milestone)**: Update version badge, public capabilities, automated test count, and deferred backlog whenever a feature or version bump ships. Always append a concise row to `docs/DEVELOPER_CONTEXT.md` Section 9 (and update `docs/USER_GUIDE.md` / `README.md` / `docs/ROADMAP.md` when user-facing UI or priorities change).
2. **`docs/PITFALLS.md` (Always on real bug/trap/engineering lesson)**: Whenever you hit and resolve a non-trivial external-API quirk, rate limit, concurrency lock, UI/layout/testing trap, Windows/PowerShell/proxy bug, or numerical edge case, proactively append a concise entry (Symptom → Root Cause → Proven Fix) without hardcoding machine-local paths or ports.
3. **`DECISIONS.md` (Only on significant ADR trade-offs)**: Proactively append a numbered `ADR-NNN` entry whenever making an enduring architectural, IA/layout, schema, data-source, or financial-methodology trade-off (skip for minor CSS tweaks or typo fixes).

## 4. Verification Baseline Before Claiming Done

- Run syntax check (`py_compile`) across modified files, check config resolution (`python -m src.config`), and use the [risk-based verification plan](../../docs/REQUESTS.md#test-scope) from the main checkout. The engineering review tier is independent of test scope. The controller recomputes coverage at delivery. Use a fresh full suite for releases, integrated worktrees, critical changes and uncertain impact. Outside the controller, run the following full check when a required scope is unavailable or full coverage is due.
  ```powershell
  & '.\.venv\Scripts\python.exe' -m pytest -v
  ```
- Every required test must pass with **0 errors and 0 warnings**. Full verification includes `tests/test_config.py` guardrails for `config.local.example.toml`, `.agents/rules/*.md` frontmatter, `.agents/skills/*/SKILL.md`, and `LICENSE`.
- For financial/quantitative formulas (emotion score, FIFO PnL, dragon scores, severe-anomaly deviation), always perform a read-only spot-check against at least one real stock and trading day from the local DB before shipping. Record only the verification outcome in the engineering handoff.
- Keep `pandas` pinned `<3.0.0` in `requirements.txt` to avoid dependency backtracking with Streamlit/AKShare, and ensure any new dependency is compatible with `GPL-3.0-or-later`.

## 5. Windows PowerShell 5.1 & Git Conventions

- Never chain commands with `&&` or `||` in Windows PowerShell 5.1; use `;` and check `$LASTEXITCODE`.
- Always invoke quoted executable paths with `& '...\python.exe'`.
- Avoid nested double quotes or `<>` inside inline `python -c "..."` strings in PowerShell; write temporary diagnostic scripts to scratch files instead.
- If Git reports dubious ownership on a non-system drive, pass `-c safe.directory=<REPO_ROOT>` (read from `[git].safe_directory` in `config.local.toml` if present).
- Before pushing to GitHub, verify `git status -uall` shows ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker trade exports, and verify no tracked doc hardcodes machine-local paths, proxy ports, or secrets. If direct HTTPS push to `github.com` resets, inspect `[network].git_push_proxy` in `config.local.toml` or Windows system proxy (`HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings`) and pass `-c http.proxy=...` per command without altering global Git config.
