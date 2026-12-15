---
name: calibrate-anomaly-and-data
description: >-
  Use when verifying post-close data freshness in market.db/history.duckdb or
  calibrating severe abnormal fluctuation (10d 100% / 30d 200% deviation and
  T+1..T+5 trigger space) against real broker terminal figures for specific stocks.
---

# Calibrate Anomaly & Post-Close Data (Skeleton)

Apply [the session roles](../../../docs/AI_COLLABORATION.md#roles). Read-only checks stop before any refresh or record update. Only the authorized sync role may run step 3 or update its handoff after `check sync STATUS.local.md`. Route engineering changes through `request sync`.

> Status: Minimal scaffold — expand with concrete diagnostic scripts/checklists as edge cases arise.

## Outline

1. **Resolve Active DB Paths & Check Freshness**: Run `& '.\.venv\Scripts\python.exe' -m src.config` (or call `src.config.load_local_config()`) to confirm active `market_db_path` / `history_db_path`, then inspect latest `trade_date` across SQLite `market.db` (`daily_summary`), DuckDB `daily_bars`, `index_daily_bars` (4 exchange benchmarks), and `recent_qfq_bars`.
2. **Verify Reference Stock**: Compare a benchmark stock's forward-adjusted (前复权) close, benchmark index return (`sh000002` / `sz399107` / `sz399102` / `sh000688`), 10d/30d rolling max deviation, and `T+1..T+5` trigger ratios via `src/anomaly_monitor.py`.
3. **Refresh Stale Candidate Data**: If `recent_qfq_bars` lags `as_of_date`, run `sync_benchmark_indices()` and `sync_anomaly_candidates_qfq()` (Baostock `adjustflag='2'` + `qt.gtimg.cn` batch top-up; avoid `web.ifzq.gtimg.cn` concurrency).
4. **Validate & Record Locally**: Confirm 2-decimal percentage alignment and passing `pytest tests/test_anomaly.py`; write machine-specific sync dates or stock calibration snapshots ONLY to gitignored `STATUS.local.md` (never `STATUS.md`).
