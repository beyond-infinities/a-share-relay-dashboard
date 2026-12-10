---
name: diff-review-workflow
description: >-
  Use before committing medium-to-large changes (L2/L3, after brief user confirmation)
  or whenever the user explicitly requests a diff/code review. Runs isolated, zero-bias
  parallel reviewers via `run_workflow` with dynamic lens selection, hybrid model tiering
  (`inherit` for deep logic/concurrency/contracts, `flash` for hygiene/privacy), and
  strict compact JSON output to prevent main-session attention dilution.
---

# Independent Parallel Diff Review Workflow

## 1. Trigger & Confirmation Discipline

- **Default Gate (L2 / L3 changes: ≥ 4 files or core logic / schema / concurrency / multi-page UI)**:
  - Before committing or declaring done, briefly tell the user you plan to run `diff-review-workflow`, list the **selected reviewer lenses and model tiers** (typically 2–3 lenses), and **wait for user confirmation** before launching.
- **Explicit User Command** (e.g. "审一下 diff", "跑并行 review", "快速审 diff", "全量深度审 diff"):
  - Run immediately without extra confirmation.
- **Model Tier Modes**:
  - **Default (Hybrid)**: Deep lenses (`A`/`B`/`C`) use `"inherit"`; mechanical hygiene lens (`D`) uses `"flash"`.
  - **Fast override** (user asks for quick review): All active lenses use `"flash"`.
  - **Deep override** (user asks for full deep review): All active lenses use `"inherit"`.

## 2. Step 1 — Inspect Diff Scope & Dynamically Select Lenses

Run `git status --short` and `git diff --stat` (include staged changes via `git diff --cached --stat`; pass `-c safe.directory=<REPO_ROOT>` from `config.local.toml` if needed). If the working tree is clean and the user asks to review the last commit, target `HEAD~1..HEAD`.

Activate **only** the lenses whose paths appear in the diff (avoid launching idle reviewers):

| Lens ID | Trigger Paths | Default Model | Focus Checklist |
| :--- | :--- | :--- | :--- |
| **A · Quant & Guardrails** | `src/analytics.py`, `src/anomaly_monitor.py`, `src/kline_engine.py`, `src/theme_engine.py`, `src/history_sync.py`, `src/sync.py`, `src/fetcher.py`, `src/strategies.py`, `src/strategy_engine.py`, `src/trade_*.py`, `src/common/*` | `inherit` | Suspended stock 0-price guard; pre-close (`15:00`) & Baostock (`17:30`) `sync_checkpoint` guards; QFQ vs unadjusted price alignment; BJ `920xxx` prefix priority; empty-pool / `None` safety; zero lookahead bias. |
| **B · Concurrency, Locks & Perf** | `src/storage/*`, `src/db.py`, `src/history_store.py`, `src/pipeline.py`, `src/sync_jobs.py`, `ui/*`, `app.py` | `inherit` | Single-connection DuckDB reads (never open DuckDB inside loops); `RLock` & SQLite WAL compliance; `@st.cache_data` keyed by `get_db_cache_fingerprint()`; no global `os.environ` mutation in worker threads; offline-first zero-redundant HTTP; no `st.tabs()` regression; `PINNED_STOCK_COLS` & `apply_chart_layout()`. |
| **C · Contracts & Compatibility** | `src/migrations.py`, `src/storage/*`, `src/db.py`, `src/history_store.py`, `ui/tab_market.py`, `@dataclass` models, public function signatures, `docs/DATA_CONTRACTS.md` | `inherit` | Class A/B/C schema compatibility (zero loss of `daily_summary.notes`, `trade_executions`, `trade_round_trips` tags, `CUSTOM_*` themes); facade re-export compatibility; `docs/DATA_CONTRACTS.md` & Changelog sync; `JobLogRecord` secret masking. |
| **D · Hygiene, Tests & Privacy** | **Always active** | `flash` | Dead imports, unused locals, stale variables; missing edge-case or empty-state unit tests; `WORKSPACE_NAV` / `PAGE_TOC_MAP` / `render_section_anchor` sync; zero hardcoded local drive paths, proxy ports, webhook URLs, or personal DB stats in tracked files. |

## 3. Step 2 — Run Isolated Parallel Reviewers via `run_workflow`

Read the builtin `run-workflow` skill before invoking `run_workflow`. Write a small script (in the conversation scratch directory or inline) that collects the diff directly inside Python (keeping raw diff text out of the main conversation) and fans out via `parallel(...)`:

- Prefer `type_name="research"` (read-only sandbox); if unavailable or unsuitable for a custom lens, use `type_name="self"` with an explicit read-only instruction ("Do NOT edit files or run mutating commands").
- Enforce a compact JSON `schema` so every reviewer returns structured findings via `finish` (zero prose bloat):

```python
import subprocess

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "lens": {"type": "string"},
        "verdict": {"type": "string", "enum": ["pass", "issues_found"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
                    "file": {"type": "string"},
                    "line": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "file", "issue", "fix"],
            },
        },
    },
    "required": ["lens", "verdict", "findings"],
}

def get_diff_text(git_args, max_chars=45000):
    res = subprocess.run(["git", *git_args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    text = res.stdout.strip()
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [diff truncated; inspect changed files directly with read_file]"
    return text

# Build `active_lenses = [(lens_name, model_tier, checklist), ...]` from changed files,
# then pass `diff_text` + changed file list to each isolated reviewer:
phase("Parallel Diff Review")
results = await parallel(
    active_lenses,
    lambda item: agent(
        prompt=(
            f"You are an independent read-only code reviewer for lens: {item[0]}.\n"
            f"Checklist: {item[2]}\n"
            "Rules: Do NOT edit files. Inspect changed files via read_file if context is needed. "
            "Report ONLY concrete, verified defects in the diff (max 8 findings; 1 concise sentence each). "
            "Ignore pure formatting preferences. Return strict JSON via finish.\n\n"
            f"Changed files:\n{changed_files_str}\n\nDiff:\n{diff_text}"
        ),
        schema=REVIEW_SCHEMA,
        role=f"Review: {item[0]}",
        type_name="research",
        model=item[1],
    ),
)
for r in results:
    log(f"[{r['lens']}] verdict={r['verdict']} findings={len(r['findings'])}")
print(results)
```

> **Tip**: Because `parallel()` cancels siblings if any single agent fails to call `finish`, keep the JSON schema flat and instruct reviewers to always call `finish` even when `findings` is empty (`verdict="pass"`).

## 4. Step 3 — Triage, Fix & Final Verification

1. Merge and deduplicate findings into a concise severity-ordered summary (`blocker` → `major` → `minor`) for the user.
2. Verify each reported finding against actual code (discard false positives explicitly).
3. Fix all verified `blocker` and `major` items (confirming first if any fix alters contracts or user-facing scope).
4. Re-run syntax checks (`py_compile`) and the full offline test suite:
   ```powershell
   & '.\.venv\Scripts\python.exe' -m pytest -v
   ```
   Confirm **0 errors, 0 warnings** before committing.
