---
name: diff-review-workflow
description: >-
  Use for L2/L3 candidate sign-off or explicit diff/code reviews. Coordinate
  independent read-only review via native Codex agents, Antigravity run_workflow,
  or an explicitly assigned cross-model reviewer. Reuse verified results.
---

# Independent Parallel Diff Review Workflow

## 1. Trigger & Confirmation Discipline

- The writer follows [AI_COLLABORATION.md](../../../docs/AI_COLLABORATION.md) §§1–2 for roles, authorization and review reuse. Announce the selected lenses and reviewer arrangement. Proceed with standing or explicit authorization, otherwise ask once before launching.
- An assigned reviewer inspects the candidate directly, returns findings and stops. Only the writer coordinates agents, changes files and performs final verification.

## 2. Step 1 — Inspect Diff Scope & Dynamically Select Lenses

Identify the requested baseline and candidate. For pending work use `git status --short -uall`, `git diff` and `git diff --cached`. Inspect in-scope new files directly. For a proposed commit review the staged content, including any differences from the working tree. For a committed change use the requested range (last commit: `HEAD~1..HEAD`). Exclude private files and unrelated work.

Select lenses by affected behavior. Include D and group related checks to avoid redundant reads. The model column applies to Antigravity.

| Lens ID | Trigger Paths | Default Model | Focus Checklist |
| :--- | :--- | :--- | :--- |
| **A · Quant & Guardrails** | `src/analytics.py`, `src/anomaly_monitor.py`, `src/kline_engine.py`, `src/theme_engine.py`, `src/history_sync.py`, `src/sync.py`, `src/fetcher.py`, `src/strategies.py`, `src/strategy_engine.py`, `src/trade_*.py`, `src/common/*` | `inherit` | Suspended stock 0-price guard; pre-close (`15:00`) & Baostock (`17:30`) `sync_checkpoint` guards; QFQ vs unadjusted price alignment; BJ `920xxx` prefix priority; empty-pool / `None` safety; zero lookahead bias. |
| **B · Concurrency, Locks & Perf** | `src/storage/*`, `src/db.py`, `src/history_store.py`, `src/pipeline.py`, `src/sync_jobs.py`, `ui/*`, `app.py` | `inherit` | Single-connection DuckDB reads (never open DuckDB inside loops); `RLock` & SQLite WAL compliance; `@st.cache_data` keyed by `get_db_cache_fingerprint()`; no global `os.environ` mutation in worker threads; offline-first zero-redundant HTTP; no `st.tabs()` regression; `PINNED_STOCK_COLS` & `apply_chart_layout()`. |
| **C · Contracts & Compatibility** | `src/migrations.py`, `src/storage/*`, `src/db.py`, `src/history_store.py`, `ui/tab_market.py`, `@dataclass` models, public function signatures, `docs/DATA_CONTRACTS.md` | `inherit` | Class A/B/C schema compatibility (zero loss of `daily_summary.notes`, `trade_executions`, `trade_round_trips` tags, `CUSTOM_*` themes); facade re-export compatibility; `docs/DATA_CONTRACTS.md` & Changelog sync; `JobLogRecord` secret masking. |
| **D · Hygiene, Tests & Privacy** | **Always active** | `flash` | Dead imports, unused locals, stale variables; missing edge-case or empty-state unit tests; `WORKSPACE_NAV` / `PAGE_TOC_MAP` / `render_section_anchor` sync; zero hardcoded local drive paths, proxy ports, webhook URLs, or personal DB stats in tracked files. |

## 3. Step 2 — Choose one independent review path

Give reviewers the goal, acceptance criteria, baseline, candidate paths (including new files), relevant contracts, test evidence and assigned checks. Keep the candidate stable during review. Reviewers inspect the actual diff and callers, and report missing evidence when coverage is incomplete.

### Codex

Use a fresh native subagent with an independent context for each distinct assignment. Prefer a read-only sandbox where available. Explicitly require read-only work, no edits, staging, commits, external calls or writes to real databases. One agent may cover several lenses. Use the available model configuration. Wait for results and verify coverage before sign-off.

Return a compact verdict (`通过`, `有阻塞`, `证据不足`) and up to three prioritized findings with severity, path/line, trigger, impact and verification method. If no independent agent is available, hand off the pending review per the collaboration agreement.

### User-assigned cross-model review

Use the handoff in §3 of the collaboration agreement. Reuse a qualifying review on the same candidate, then proceed to triage.

### Antigravity

Announce model tiers. Default to `inherit` for A/B/C and `flash` for D. Use all `flash` for a requested fast review or all `inherit` for a deep review.

Read the builtin `run-workflow` skill before invoking `run_workflow`. Write a small script (in the conversation scratch directory or inline) that collects the diff directly inside Python (keeping raw diff text out of the main conversation) and fans out via `parallel(...)`:

- Prefer `type_name="research"` (read-only sandbox); if unavailable or unsuitable for a custom lens, use `type_name="self"` with an explicit read-only instruction ("Do NOT edit files or run mutating commands").
- Enforce a compact JSON `schema` so every reviewer returns structured findings via `finish` (zero prose bloat):

```python
import subprocess

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "lens": {"type": "string"},
        "verdict": {"type": "string", "enum": ["pass", "issues_found", "insufficient_evidence"]},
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
            "Report up to 3 verified defects with trigger, impact and verification. "
            "Use insufficient_evidence if you cannot inspect the candidate. "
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

> Always call `finish`, including when findings are empty. Use `pass` only after checking the assigned scope.

## 4. Step 3 — Triage, Fix & Final Verification

1. The writer records the review source, remaining evidence gaps and up to three highest-impact findings (`blocker` → `major` → `minor`). Keep incomplete reviews pending.
2. Verify each reported finding against actual code (discard false positives explicitly).
3. Fix all verified `blocker` and `major` items (confirming first if any fix alters contracts or user-facing scope).
4. Re-run syntax checks (`py_compile`) and satisfy the [required verification plan](../../../docs/REQUESTS.md#test-scope). For a full run outside the controller, use the following command.
   ```powershell
   & '.\.venv\Scripts\python.exe' -m pytest -v
   ```
   Confirm **0 errors, 0 warnings** in the required scope. Record partial coverage accurately.
