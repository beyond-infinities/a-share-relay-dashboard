---
description: Iteration workflow, testing baseline, Windows PowerShell/Git handling, and tiered governance doc updates.
---

# Iteration, Verification & Documentation Discipline

## 1. Tiered Living-Document Maintenance

To keep long-term project memory accurate without noisy boilerplate, apply these exact triggers at the end of a task:

1. **`STATUS.md` (Always on feature/version milestone)**: Update version badge, latest capabilities, live verification metrics, and deferred backlog whenever a feature or version bump ships. Also append the concise row to `docs/DEVELOPER_CONTEXT.md` Section 9 (and update `docs/USER_GUIDE.md` if user-facing UI changed).
2. **`docs/PITFALLS.md` (Always on real bug/trap)**: Whenever you hit and resolve a non-trivial external-API quirk, rate limit, concurrency lock, Windows/PowerShell/proxy bug, or numerical edge case, append a concise entry (Symptom → Root Cause → Proven Fix).
3. **`DECISIONS.md` (Only on significant ADR trade-offs)**: Append a numbered `ADR-NNN` entry ONLY when making an enduring architectural, schema, data-source, or financial-methodology trade-off (skip for minor CSS tweaks or typo fixes).

## 2. Verification Baseline Before Claiming Done

- Run syntax check (`py_compile`) across modified files and full offline unit test suite from the repository root (`<REPO_ROOT>`, or `[paths].repo_root` / `[paths].venv_python` if configured in `config.local.toml`):
  ```powershell
  & '.\.venv\Scripts\python.exe' -m pytest -v
  ```
- Every test must pass with **0 errors and 0 warnings**.
- For financial/quantitative formulas (emotion score, FIFO PnL, dragon scores, severe-anomaly deviation), always spot-check against at least one real stock & real trading day from the local DB before shipping (store machine-local DB snapshots in gitignored `STATUS.local.md`, never in tracked docs).
- Keep `pandas` pinned `<3.0.0` in `requirements.txt` to avoid dependency backtracking with Streamlit/AKShare.

## 3. Windows PowerShell 5.1 & Git Conventions

- Never chain commands with `&&` or `||` in Windows PowerShell 5.1; use `;` and check `$LASTEXITCODE`.
- Always invoke quoted executable paths with `& '...\python.exe'`.
- Avoid nested double quotes or `<>` inside inline `python -c "..."` strings in PowerShell; write temporary diagnostic scripts to scratch files instead.
- If Git reports dubious ownership on a non-system drive, pass `-c safe.directory=<REPO_ROOT>` (can be read from `[git].safe_directory` in `config.local.toml`).
- Before pushing to GitHub, verify `git status -uall` shows ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker trade exports, and verify no tracked doc hardcodes machine-local paths or ports. If direct HTTPS push to `github.com` resets, inspect `[network].git_push_proxy` in `config.local.toml` or Windows system proxy (`HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings`) and pass `-c http.proxy=...` per command without altering global Git config.
