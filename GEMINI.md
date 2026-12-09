# Gemini / AI Agent Entrypoint Bridge

This repository's single source of truth for agent constitution, rules, and workflows is:

1. **Project Constitution**: Read [AGENTS.md](AGENTS.md) first (do not duplicate rules here).
2. **Specialized Rules**: Follow `.agents/rules/iteration-discipline.md`, `.agents/rules/data-and-apis.md`, and `.agents/rules/ui-and-conventions.md` (auto-loaded via `trigger: always_on` in Antigravity; read explicitly in clients that only load `GEMINI.md`).
3. **Machine-Local Overrides (Gitignored)**: Before running local commands, DB checks, or Git operations, check if `config.local.toml` and `STATUS.local.md` exist in the repository root (or run `.\.venv\Scripts\python.exe -m src.config`). Honor `[paths].forbidden_legacy_paths`, `[git].safe_directory`, and `[network].git_push_proxy`, and never commit local files or write machine-specific paths/stats into tracked docs.
4. **Skills**: Activate matching workflows under `.agents/skills/*/SKILL.md` when applicable.
