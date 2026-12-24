---
trigger: always_on
description: Data source selection, zero-cost API constraints, config-driven DB paths, DuckDB/SQLite concurrency locks, and data integrity guards.
---

# Data & External API Rules

## 1. Approved Zero-Cost Data Sources

- **Daily EOD Pools (`market.db`)**: Eastmoney `push2ex` via AKShare (`zt`, `prev_zt`, `zb`, `dt` pools), with `_verify_eastmoney_qdate()` pre-open guard and strict abort on partial transient failure (never overwrite DB with `dt_count=0` on timeout).
- **Market & Severe-Anomaly Benchmark Indices**: Tencent `ak.index_zh_daily_tx` primary, Sina `ak.index_zh_daily_sina` fallback. Never rely on Eastmoney `push2his` for indices (`Push2RateLimitError`).
  - Official severe-anomaly benchmarks: 沪主板→`sh000002` (上证A指), 深主板→`sz399107` (深证A指), 创业板→`sz399102` (创业板综), 科创板→`sh000688` (科创50).
- **Historical Daily OHLCV & Pruned 5m Bars**: Baostock (`adjustflag="3"` unadjusted for `daily_bars` limit-up/down fidelity; `adjustflag="2"` forward-adjusted for `recent_qfq_bars`; `frequency="5"` for pruned divergence days). Use `baostock_session` for serialized SDK access, with a 15–20 second timeout on each SDK socket. Keep the process default unchanged. Close failed connections and limit retries to recoverable reads.
- **Same-Day Spot Close Top-Up**: 1-shot batched `https://qt.gtimg.cn/q=...` (50 stocks per request, zero WAF).
- **Modern Concept Multi-Label Tagging**: Eastmoney F10 `https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code={SH/SZ}{code}` (`IS_PRECISE is not None` filter + `stock_f10_checkpoint` incremental cache) + user-curated `CUSTOM_*` Kaipanla themes.

## 2. Hard Prohibitions

- **No paid APIs** (e.g., Tushare Pro 5000-pt endpoints) and **no reverse-engineering** of private app encryption/auth.
- **Never bulk-scrape Eastmoney `push2` concept endpoints** (rate-limited after page 4) or Tonghuashun constituent pages (HTTP 403).
- **Never hit `web.ifzq.gtimg.cn` with concurrent thread pools** (triggers Tencent WAF HTTP 501).
- **Never mutate global `os.environ` inside worker threads**: for thread-safe direct-connect proxy bypass in `requests`, always use a per-request `sess = requests.Session(); sess.trust_env = not bypass_proxy`.
- **Never hardcode database paths or machine-local proxy preferences**: always resolve default SQLite/DuckDB paths via `DEFAULT_DB_PATH` (`src/db.py`) / `DEFAULT_HISTORY_DB_PATH` (`src/history_store.py`) and default proxy behavior via `get_default_bypass_proxy()` (`src/config.py`), so `config.local.toml` overrides work uniformly across UI, pipelines, and CLI scripts.
- **Never run multi-process concurrent DuckDB writers**: all DuckDB connections in `src/history_store.py` MUST go through `get_history_connection()` (which acquires the per-file `threading.RLock`), and SQLite connections in `src/db.py` MUST keep WAL mode + `timeout=30.0` + `busy_timeout=15000`.
- **Never block the UI with long syncs**: all sync/rebuild actions belong in `src/pipeline.py` and execute asynchronously via `SyncJobManager` (`src/sync_jobs.py`), with Stage 4 (wave rebuild / pruned 5m) kept decoupled from daily 15:35 fast sync and defaulting to the 30-day incremental window.
