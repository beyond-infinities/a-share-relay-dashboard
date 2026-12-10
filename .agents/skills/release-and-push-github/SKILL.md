---
name: release-and-push-github
description: >-
  Use when preparing a milestone commit, verifying privacy exclusions, updating
  governance docs (STATUS.md / DEVELOPER_CONTEXT.md), and pushing safely to the
  GitHub origin/main repository on Windows.
---

# Release & Push to GitHub (Skeleton)

> Status: Minimal scaffold — expand with tagging/changelog steps if semantic git tags are adopted later.

## Outline

1. **Read Local Config, Diff Review & Quality Gate**: Inspect `config.local.toml` if present (via `python -m src.config`) to read `[git].safe_directory` and `[network].git_push_proxy`. For L2/L3 changes (≥ 4 files or core logic/schema/UI updates) where `diff-review-workflow` has not yet been run in this iteration, briefly propose the planned reviewer lenses and ask the user whether to run it before committing. Run `py_compile` across modified modules and full `pytest -v` (must pass with 0 warnings, including `tests/test_config.py` guardrails for `config.local.example.toml`, `.agents/rules/*.md` frontmatter, `.agents/skills/*/SKILL.md`, and `LICENSE`).
2. **Governance Docs**: Update `STATUS.md` (public milestone only; keep machine-local DB stats in gitignored `STATUS.local.md`) and `docs/DEVELOPER_CONTEXT.md` (plus `DECISIONS.md` / `docs/PITFALLS.md` / `docs/USER_GUIDE.md` per `.agents/rules/iteration-discipline.md`).
3. **Privacy Audit**: Run `git status -uall` (passing `-c safe.directory=<REPO_ROOT>` from `config.local.toml` if Windows Git reports dubious ownership) and confirm ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker exports are staged; scan tracked docs to ensure no hardcoded local drive paths, proxy ports, webhook URLs, or personal trade counts leaked.
4. **Commit & Push**: Commit cleanly; push `origin main` (if direct HTTPS resets, pass `[network].git_push_proxy` from `config.local.toml` or Windows system proxy `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` via `-c http.proxy=...` per command).
