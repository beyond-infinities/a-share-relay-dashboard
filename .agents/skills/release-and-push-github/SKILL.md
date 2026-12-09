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

1. **Quality Gate**: Run `py_compile` across modified modules and full `pytest -v` (must pass with 0 warnings).
2. **Governance Docs**: Update `STATUS.md` and `docs/DEVELOPER_CONTEXT.md` (plus `DECISIONS.md` / `docs/PITFALLS.md` / `docs/USER_GUIDE.md` per `.agents/rules/iteration-discipline.md`).
3. **Privacy Audit**: Run `git status -uall` (passing `-c safe.directory=<REPO_ROOT>` from `config.local.toml` if Windows Git reports dubious ownership) and confirm ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker exports are staged; scan tracked docs to ensure no hardcoded local drive paths, proxy ports, or personal trade counts leaked.
4. **Commit & Push**: Commit sandboxed; push `origin main` (if direct HTTPS resets, inspect `[network].git_push_proxy` in `config.local.toml` or Windows system proxy `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` and pass `-c http.proxy=...` per command).
