---
trigger: always_on
description: Iteration workflow, local config consumption protocol, testing baseline, Windows PowerShell/Git handling, and tiered governance doc updates.
---

# Iteration, Verification & Documentation Discipline

## 1. Local Config & Status Consumption Protocol

Before running local commands, inspecting local databases, or running Git operations:

1. Check if gitignored `config.local.toml` exists at the repository root (template: `config.local.example.toml`). Read it directly or inspect the sanitized runtime summary via `& '.\.venv\Scripts\python.exe' -m src.config`.
2. Honor configured values when present (falling back to relative defaults when absent):
   - `[paths].venv_python` / `[paths].data_dir` / `[paths].market_db` / `[paths].history_db`
   - `[paths].forbidden_legacy_paths` (NEVER write files into any listed legacy path)
   - `[network].bypass_proxy` and `[network].git_push_proxy`
   - `[git].safe_directory`, `[git].remote_name`, `[git].default_branch`
3. Keep personal/machine-local DB snapshots (sync dates, personal trade counts, DuckDB row counts, real-stock calibration figures) strictly in gitignored `STATUS.local.md` — NEVER write them into `STATUS.md` or other tracked docs.

## 2. Tiered Living-Document Maintenance (Automatic Before Every Milestone Commit)

To keep long-term project memory accurate without waiting for user reminders, proactively apply these exact triggers before wrapping up any milestone or commit:

1. **`STATUS.md` & Iteration Log (Always on feature/version milestone)**: Update version badge, public capabilities, automated test count, and deferred backlog whenever a feature or version bump ships. Always append a concise row to `docs/DEVELOPER_CONTEXT.md` Section 9 (and update `docs/USER_GUIDE.md` / `README.md` / `docs/ROADMAP.md` when user-facing UI or priorities change). Update local DB numbers only in gitignored `STATUS.local.md`.
2. **`docs/PITFALLS.md` (Always on real bug/trap/engineering lesson)**: Whenever you hit and resolve a non-trivial external-API quirk, rate limit, concurrency lock, UI/layout/testing trap, Windows/PowerShell/proxy bug, or numerical edge case, proactively append a concise entry (Symptom → Root Cause → Proven Fix) without hardcoding machine-local paths or ports.
3. **`DECISIONS.md` (Only on significant ADR trade-offs)**: Proactively append a numbered `ADR-NNN` entry whenever making an enduring architectural, IA/layout, schema, data-source, or financial-methodology trade-off (skip for minor CSS tweaks or typo fixes).

## 3. Verification Baseline Before Claiming Done

- Run syntax check (`py_compile`) across modified files, check config resolution (`python -m src.config`), and run the full offline unit test suite from the repository root (`<REPO_ROOT>`):
  ```powershell
  & '.\.venv\Scripts\python.exe' -m pytest -v
  ```
- Every test must pass with **0 errors and 0 warnings** (including `tests/test_config.py` guardrails for `config.local.example.toml`, `.agents/rules/*.md` frontmatter, `.agents/skills/*/SKILL.md`, and `LICENSE`).
- For financial/quantitative formulas (emotion score, FIFO PnL, dragon scores, severe-anomaly deviation), always spot-check against at least one real stock & real trading day from the local DB before shipping (store machine-local calibration notes in `STATUS.local.md`, never in tracked docs).
- Keep `pandas` pinned `<3.0.0` in `requirements.txt` to avoid dependency backtracking with Streamlit/AKShare, and ensure any new dependency is compatible with `GPL-3.0-or-later`.

## 4. Windows PowerShell 5.1 & Git Conventions

- Never chain commands with `&&` or `||` in Windows PowerShell 5.1; use `;` and check `$LASTEXITCODE`.
- Always invoke quoted executable paths with `& '...\python.exe'`.
- Avoid nested double quotes or `<>` inside inline `python -c "..."` strings in PowerShell; write temporary diagnostic scripts to scratch files instead.
- If Git reports dubious ownership on a non-system drive, pass `-c safe.directory=<REPO_ROOT>` (read from `[git].safe_directory` in `config.local.toml` if present).
- Before pushing to GitHub, verify `git status -uall` shows ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker trade exports, and verify no tracked doc hardcodes machine-local paths, proxy ports, or secrets. If direct HTTPS push to `github.com` resets, inspect `[network].git_push_proxy` in `config.local.toml` or Windows system proxy (`HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings`) and pass `-c http.proxy=...` per command without altering global Git config.
