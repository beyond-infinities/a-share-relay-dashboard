---
trigger: always_on
description: Engineering development workflow standards, data model & interface contract changelog obligations, job-logging audit discipline, and performance/caching red lines.
---

# Engineering Standards, Data Contracts & Performance Discipline

## 1. Standard Feature Iteration Workflow

Only the registered engineer follows this sequence for features or refactors. Apply [the session role checks](../../docs/AI_COLLABORATION.md#roles) before editing. Other roles hand off engineering needs without changing project files.

1. **Scope, Tier Routing & Session-Split First**: Automatically apply the Turn-1 L1–L4 routing & `safe-iteration` workflow from `.agents/rules/iteration-discipline.md` (no user reminder needed). Before modifying tables, dataclasses, external APIs, or cross-module interfaces, define the exact schema/model/interface contract (and verify backward compatibility with existing local SQLite/DuckDB files). For large features, multi-module refactors, or multi-phase milestones, **explicitly evaluate workload upfront** (touched modules, estimated diff size, test & verification surface) and **propose a concrete Session-Split Plan** whenever the work exceeds a comfortable single-session context budget (~10–15 core code files or multiple decoupled layers such as backend engine + multi-tab UI + full doc refresh), so no single conversation degrades under context compression or overflows (`PITFALL #22`). Each planned session must satisfy its verification scope.
2. **Modular Implementation**: Keep pure business logic in `src/*.py` (zero Streamlit imports) and presentation/caching orchestration in `ui/*.py` + thin `app.py`.
3. **Contract Documentation & Changelog**: Update [docs/DATA_CONTRACTS.md](../../docs/DATA_CONTRACTS.md) in the SAME milestone whenever adding/changing any SQLite/DuckDB table, `@dataclass` model, local file format, external endpoint, or cross-module public API, and append a versioned row to its **Contract Changelog**.
4. **Offline Verification & Guardrails**: Add/update offline unit tests under `tests/`, run `py_compile`, `python -m src.config`, and verify the [required test scope](../../docs/REQUESTS.md#test-scope) with 0 errors and 0 warnings. For full checks run `pytest -v`, ensuring `tests/test_contracts.py`, `tests/test_migrations.py`, `tests/test_ui_navigation.py`, `tests/test_ui_smoke.py`, `tests/test_e2e_pipeline.py`, and `tests/test_golden_regression.py` pass with zero drift. For major refactors, also capture before/after read-only local fingerprints via `python -m src.diagnostics`.
5. **Living Docs & Real-Data Spot-Check**: Apply `.agents/rules/iteration-discipline.md` to public milestones and read-only spot-checks. Only the authorized sync role records private calibration details in gitignored `STATUS.local.md`.

## 2. Data Model & Interface Contract Rules

- **Single Source of Truth**: [docs/DATA_CONTRACTS.md](../../docs/DATA_CONTRACTS.md) is the authoritative registry of all SQLite tables, DuckDB tables, structured local files, Python `@dataclass` models, external data contracts, and core internal APIs.
- **Versioned Schema Evolution & Class A/B/C Compatibility Policy**: Every SQLite/DuckDB schema change MUST go through `src/migrations.py` (`schema_migrations` version table + SQLite `PRAGMA user_version` + automatic pre-upgrade backup under `<data_dir>/backups/`):
  - **Class A (Safe Additive · Default)**: `CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ... ADD COLUMN` with defaults/nullable, `CREATE INDEX`, or JSON extension keys (`extra_json`). Existing user databases upgrade in-place with zero loss of `daily_summary.notes`, `trade_executions`, `trade_round_trips` tags, `sync_job_logs`, or `CUSTOM_*` themes.
  - **Class B (Derived Recomputation)**: Recompute derived analytics tables (`hist_market_daily`, `theme_waves`, `dragon_candidates`) without touching raw bars or user asset tables.
  - **Class C (Breaking · Prohibited by default)**: Primary key changes, column drops, or unit changes require an approved ADR in `DECISIONS.md`, pre-migration backup, and idempotent migration tests in `tests/test_migrations.py`.
- **Versioned Extensible Logs**: Any new background sync pipeline, maintenance job, or on-demand write-back action MUST emit a structured `JobLogRecord` (`schema_version` + `db_delta` + `extra`) via `SyncJobManager` or `record_standalone_job_log()` in `src/job_logger.py`, with sensitive fields (`webhook`, `token`, `secret`, `proxy`) automatically masked.

## 3. Performance & Caching Red Lines

Learned directly from real-DB profiling across 3.7M+ rows of `daily_bars`:

1. **No Uncached Heavy Queries on Streamlit Main Rerun Path**: Any read costing `> 50 ms` (such as `scan_market_severe_anomalies`, `get_history_stats`, `load_f10_stats`, `get_dragon_stats`, or `load_stock_kline_bundle`) MUST be cached via `@st.cache_data` keyed by `ui/common.py::get_db_cache_fingerprint()` (checking SQLite+WAL and DuckDB+WAL `mtime_ns + size` plus manual bust counter), never left uncached on click reruns.
2. **Single-Connection Batch Reads for Embedded DuckDB**: Opening/closing a 400MB DuckDB file costs ~35 ms per cycle. Consolidate multi-table reads for a single logical view into ONE `get_history_connection(..., read_only=True)` helper (e.g., `load_stock_kline_duckdb_payload`, `load_stocks_preclose_on_date`), and NEVER open DuckDB inside a Python `for` loop over stocks.
3. **Current-State SQL Pre-Filters**: When pre-filtering multi-million-row windows before Python loops, filter against current-state metrics (e.g., `arg_max(close, trade_date) / MIN(close)` with safe bounds) rather than loose historical highs (`MAX/MIN`) that flood Python loops during bull markets.
4. **Offline-First Zero-Redundant Network Calls**: Never fire synchronous HTTP requests (e.g., `qt.gtimg.cn`) when local DB data is already fresh (`missing_days == []`) or when viewing historical dates; restrict automatic live top-ups strictly to exact 1-day post-close gaps (`len(missing_days) == 1`) with tight connect/read timeouts and short TTL cache.
