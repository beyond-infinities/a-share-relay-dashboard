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

Only the registered engineer may perform an authorized delivery. Follow [the session checks](../../../docs/AI_COLLABORATION.md#roles), inspect `inbox` and run `audit` before each delivery. Reconcile the new HEAD and renew the plan after each commit. Leave private sync records to the sync role.

1. **Local Config & Scope**: Inspect `config.local.toml` via `python -m src.config` for `[git].safe_directory` and `[network].git_push_proxy`. Confirm the requested scope. Perform only the actions explicitly authorized by the user (commit, push, release).
2. **Governance Docs**: Update `STATUS.md` (public milestone only; keep machine-local DB stats in gitignored `STATUS.local.md`) and `docs/DEVELOPER_CONTEXT.md` (plus `DECISIONS.md` / `docs/PITFALLS.md` / `docs/USER_GUIDE.md` per `.agents/rules/iteration-discipline.md`).
3. **Privacy Audit**: Run `git status -uall` (passing `-c safe.directory=<REPO_ROOT>` from `config.local.toml` if Windows Git reports dubious ownership) and confirm ZERO files under `data/`, `.venv/`, `config.local.toml`, `STATUS.local.md`, `*.local.*`, or broker exports are staged; scan tracked docs to ensure no hardcoded local drive paths, proxy ports, webhook URLs, or personal trade counts leaked.
4. **Review & Verification**: For L2/L3, reuse the independent review of the same candidate under [AI_COLLABORATION.md](../../../docs/AI_COLLABORATION.md) §§1–2. Run [diff-review-workflow](../diff-review-workflow/SKILL.md) for any outstanding scope, including documentation. Verify `py_compile` on changed Python modules and full `pytest -v` (0 errors, 0 warnings).
5. **Commit & Push**: Before committing, compare `git diff --cached` with the verified candidate and run `git diff --cached --check`. Resolve any mismatch first, repeating privacy checks, verification and applicable review for the changed scope. For an authorized push to `origin main`, if direct HTTPS resets, pass `[network].git_push_proxy` from `config.local.toml` or Windows system proxy `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` via `-c http.proxy=...` per command.
