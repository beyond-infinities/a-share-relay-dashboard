# Developer & AI Handoff Context

> Purpose: Complete technical context (PRD, architecture, database schema, external API quirks, verified versions, and roadmap) so any developer or future AI session can immediately understand, maintain, and extend this project without re-discovering constraints.

---

## 1. Product Requirements Document (PRD)

### 1.1 Product Positioning
- **Name**: A股短线连板接力盘后复盘看板 (`a-share-relay-dashboard`)
- **User & Environment**: Single-user, local Windows desktop web app for **post-close analysis (after 15:30 CST)**. Not for live intraday tick monitoring or automated order execution.
- **Trading Focus & Priority**:
  - **P0 (Current Release — Delivered)**: **连板接力 (Consecutive Board Relay)** — tier promotion funnel (`1进2`, `2进3`, `3进4`, `4板+`), consecutive-board ladder with board-shape tagging and seal ratio, yesterday's high-board failure feedback (`断板反馈` / nuclear-button detection), broken-board & limit-down risk pools.
  - **P1 (Current Release — Baseline Delivered, Expandable)**: **情绪冰点监控 (Emotion Freeze & Cycle)** — 5-factor composite emotion score (0–100), phase classification, multi-day history charts with freeze (`<22`) and overheated (`>=78`) zones.
  - **P1 (Current Release — Baseline Delivered, Expandable)**: **题材轮动 (Theme / Industry Rotation)** — today's industry limit-up stacking (consecutive vs. first board), 10-day active industry heatmap, industry drill-down.
  - **P1 (Current Release — Delivered)**: **每日复盘笔记 (Daily Journal)** — auto-generated daily Markdown brief + persistent user notes in SQLite preserved across re-syncs.

### 1.2 Key Non-Functional Requirements
1. **Pure Python Stack**: Zero Node.js/React build pipeline; single `.venv` + SQLite file (`data/market.db`).
2. **A-Share Visual Convention**: Red (`#ef4444`) = Up / Limit-Up / Positive; Green (`#22c55e`) = Down / Limit-Down / Negative; Cyan (`#38bdf8`) = Emotion Freeze.
3. **Offline-First & Idempotent Sync**: UI always reads from SQLite; fetching only runs when the user clicks sync buttons. Re-syncing (`force=True`) must never overwrite `daily_summary.notes`.
4. **Network Resilience**: Must handle Windows local HTTP proxies (e.g., local proxy ports causing SSL handshake timeouts on Eastmoney `push2ex.eastmoney.com`), transient timeouts, and AKShare date-window exceptions gracefully.

---

## 2. Verified Runtime & Dependency Versions

Verified in `.venv` on Windows on `2026-12-01`:

| Component | Exact Observed Version | Notes |
| :--- | :--- | :--- |
| **OS** | Windows | Local desktop environment |
| **Python** | `3.12.3` | Local `.venv` (Python 3.10+ supported) |
| **SQLite** | `3.45.1` | Built-in `sqlite3` module |
| **akshare** | `1.20.70` | Note function renames in `1.20.44+` (see Section 5) |
| **streamlit** | `1.67.0` | Dark theme configured in `.streamlit/config.toml` |
| **pandas** | `2.3.3` | Pinned `<3.0.0` in `requirements.txt` to avoid pip dependency backtracking against `3.1.2` |
| **plotly** | `7.2.0` | Used via `st.plotly_chart` |
| **pytest** | `9.2.0` | Unit & integration test runner |
| **requests / urllib3** | `2.34.2` / `2.8.0` | Used internally by AKShare |

---

## 3. Architecture & Module Map

```text
[ AKShare (Eastmoney / Sina) ]
            │
            ▼
     src/fetcher.py        (Retry + optional NO_PROXY="*" bypass + schema normalization)
            │
            ▼
    src/analytics.py       (Promotion rates, board shapes, emotion score, daily brief)
            │
            ▼
      src/sync.py          (Batch/single-day orchestration, skips unsettled/non-trading dates)
            │
            ▼
       src/db.py           (SQLite persistence in data/market.db; preserves user notes)
            │
            ▼
        app.py             (Streamlit 4-tab UI + Plotly charts)
```

### File Inventory
- `src/config.py` + `config.local.example.toml`: Optional machine-local TOML configuration loader (`tomllib`, zero extra deps; gitignored `config.local.toml` overrides `data_dir`, `market_db`, `history_db`, `bypass_proxy`, `webhook_url`, Git `safe_directory`/`git_push_proxy`, and Agent guardrails; CLI check via `python -m src.config`).
- `AGENTS.md` + `GEMINI.md` + `.agents/rules/*.md` (`trigger: always_on`) + `.agents/skills/*/SKILL.md`: Project agent constitution, Gemini bridge, auto-loaded domain rules, and workflow runbooks.
- `LICENSE`: Official GNU General Public License v3.0 (`GPL-3.0-or-later`).
- `app.py`: Streamlit entrypoint. Sidebar sync controls, 6-card KPI header, 4 tabs (`连板梯队与接力台`, `情绪周期与冰点监控`, `题材梯队与轮动`, `每日复盘笔记`).
- `src/db.py`: SQLite schema initialization (`init_db`), atomic per-day snapshot writes (`save_day_snapshot`), note updates (`update_daily_note`), and query helpers (`list_synced_dates`, `load_daily_summaries`, `load_day_data`, `load_recent_zt_industries`).
- `src/fetcher.py`: Trading calendar (`get_recent_trade_dates`), index series (`fetch_index_series`), and 4 pool fetchers (`fetch_day_pools`) with normalization (`normalize_zt_pool`, `normalize_prev_zt_pool`, `normalize_zb_pool`, `normalize_dt_pool`).
- `src/analytics.py`: `classify_board_shape`, `enrich_zt_pool`, `annotate_prev_zt_promotions`, `compute_tier_promotions`, `compute_emotion_score_and_phase`, `build_daily_summary`, `build_broken_high_boards`, `generate_daily_brief`.
- `src/sync.py`: `sync_trade_dates` and `sync_latest_n_days` returning `SyncResult`.
- `tests/test_analytics.py` & `tests/test_db_sync.py`: Automated tests covering analytics math, edge cases, and SQLite sync/note preservation.
- `.streamlit/config.toml`: Dark theme (`#0b0f17` background, `#ef4444` primary) and headless server setting.
- `run.bat`: Windows one-click launcher.

---

## 4. SQLite Database Schema (`data/market.db`)

All `trade_date` values are stored as 8-digit strings (`YYYYMMDD`).

1. **`daily_summary`** (`PK: trade_date`)
   - Breadth & height: `zt_count`, `lianban_count`, `dt_count`, `zb_count`, `zb_rate`, `max_height`
   - Next-day premium: `prev_zt_count`, `prev_zt_avg_pct`, `prev_zt_win_rate`, `prev_lb_count`, `prev_lb_avg_pct`, `prev_lb_win_rate`
   - Promotion rates: `promo_1_to_2_rate`, `promo_2_to_3_rate`, `promo_lb_rate`
   - Benchmark & volume: `sh_index_close`, `sh_index_pct`, `total_amount` (`sh000001.amount + sz399001.amount`)
   - Emotion & journal: `emotion_score`, `emotion_phase`, `notes`, `synced_at`
2. **`zt_pool`** (`PK: (trade_date, code)`) — Today's limit-up stocks (`lianban_count`, `first_seal_time`, `last_seal_time`, `bomb_count`, `seal_amount`, `limit_stat`, `turnover_rate`, `amount`, `float_mv`, `total_mv`, `industry`).
3. **`prev_zt_pool`** (`PK: (trade_date, code)`) — Yesterday's limit-up stocks with today's performance (`yesterday_lianban`, `pct_chg`, `today_promoted`, `today_lianban`, `yesterday_seal_time`, `industry`).
4. **`zb_pool`** (`PK: (trade_date, code)`) — Today's broken-board stocks (`first_seal_time`, `bomb_count`, `pct_chg`, `limit_stat`, `industry`).
5. **`dt_pool`** (`PK: (trade_date, code)`) — Today's limit-down stocks (`continuous_dt`, `open_count`, `seal_amount`, `last_seal_time`, `board_amount`, `industry`).
6. **`tier_promotions`** (`PK: (trade_date, from_tier)`) — Pre-computed tiers `1, 2, 3, 4` (`from_count`, `promoted_count`, `promotion_rate`, `avg_pct`, `win_rate`, `promoted_stocks_json`).

---

## 5. External Data Contract & AKShare Quirks

### 5.1 Endpoints Used (`akshare==1.20.70`)
| Purpose | AKShare Function | Notes / Source Behavior |
| :--- | :--- | :--- |
| Trading calendar | `ak.calendar_trade_date_hist_sina()` | Renamed from `tool_trade_date_hist_sina` in `1.20.45`. Returns future dates up to year-end (`2026-12-31`), so `fetcher.py` filters `d <= today`. |
| Index close & market turnover | `ak.index_zh_daily_em(symbol=...)` | Renamed from `stock_zh_index_daily_em` in `1.20.44`. Called for `sh000001` and `sz399001` (`start_date` padded `-15` days to compute `pct_change`). |
| Today limit-up pool | `ak.stock_zt_pool_em(date=YYYYMMDD)` | Eastmoney `push2ex.eastmoney.com/getTopicZTPool`. Returns `连板数`, `首次/最后封板时间`, `炸板次数`, `封板资金`, `所属行业`, `涨停统计`. |
| Yesterday limit-up pool | `ak.stock_zt_pool_previous_em(date=YYYYMMDD)` | Eastmoney `getYesterdayZTPool`. Returns `昨日连板数` (equals `T-1` `lianban_count`) and today's `涨跌幅`. Numeric columns are not pre-cast by AKShare, so `normalize_prev_zt_pool` enforces `pd.to_numeric`. |
| Broken-board pool | `ak.stock_zt_pool_zbgc_em(date=YYYYMMDD)` | Eastmoney `getTopicZBPool`. **Hard limit**: raises `ValueError` if `date` is older than 30 calendar days. |
| Limit-down pool | `ak.stock_zt_pool_dtgc_em(date=YYYYMMDD)` | Eastmoney `getTopicDTPool`. **Hard limit**: raises `ValueError` beyond 30 calendar days. **AKShare bug**: does not guard `data_json["data"] is None` before `len(data_json["data"]["pool"])`, raising `TypeError` when 0 limit-downs exist; `_retry_call` catches `TypeError` containing `"NoneType"` and returns empty DataFrame. |

### 5.2 Proxy Handling Note
On Windows, `requests` honors registry proxy settings (`urllib.request.getproxies()`), which may point to a local proxy port (e.g., `http://127.0.0.1:<port>`) and cause SSL handshake `ReadTimeout` against `push2ex.eastmoney.com`.
- `fetcher.py` provides `_proxy_context(bypass_proxy=True)` setting `NO_PROXY="*"` during calls.
- `app.py` defaults the sidebar checkbox `直连模式 (绕过系统代理)` to `True`.

---

## 6. Analytics & Emotion Scoring Specs

### 6.1 Promotion Matching (`annotate_prev_zt_promotions`)
Instead of relying solely on having `T-1` already in SQLite, promotion status for day `T` is computed by matching `prev_zt_pool(T).code` against `zt_pool(T).code`. This guarantees accurate `1进2`, `2进3`, `3进4`, and `4板+` promotion rates even when syncing only a single day.

### 6.2 Emotion Score Formula (`compute_emotion_score_and_phase`)
Composite `0–100` score:
- `25%` **Height**: `clamp(max_height / 8.0 * 100)`
- `25%` **Yesterday Consecutive-Board Premium**: `clamp((prev_lb_avg_pct + 4.0) / 10.0 * 100)` (falls back to `prev_zt_avg_pct` if `prev_lb_count == 0`)
- `20%` **Net Limit Breadth**: `clamp(zt_count - 1.5 * dt_count)`
- `15%` **Relay Promotion Rate**: `clamp(effective_promo / 60.0 * 100)` (`promo_lb_rate`, falling back to `promo_1_to_2_rate` or `15.0`)
- `15%` **Seal Stability**: `clamp(100 - zb_rate * 1.5)`

Phase cutoffs:
- `< 22`: `冰点期`
- `22 – 39.9`: `弱修复 / 试错期`
- `40 – 59.9`: `震荡分歧期`
- `60 – 77.9`: `主升发酵期`
- `>= 78`: `高潮过热期`

---

## 7. Commands for Development & Verification

```powershell
# Inspect resolved local configuration (masked)
.\.venv\Scripts\python.exe -m src.config

# Run automated test suite (mocked network, temp SQLite, plus config/rules/license guardrails)
.\.venv\Scripts\python.exe -m pytest -v

# Syntax verification
.\.venv\Scripts\python.exe -m py_compile app.py src\db.py src\fetcher.py src\analytics.py src\sync.py

# CLI backfill (bypassing system proxy)
.\.venv\Scripts\python.exe -c "from src.sync import sync_latest_n_days; print(sync_latest_n_days(days=10, bypass_proxy=True))"

# Launch Streamlit UI
.\.venv\Scripts\python.exe -m streamlit run app.py --server.port 8501 --server.address 127.0.0.1 --server.headless true --browser.gatherUsageStats false
```

---

## 8. Roadmap / Suggested Next Extensions (Phase 2)

1. **Deepen `题材轮动` (Theme Rotation)**:
   - Currently uses Eastmoney's single `所属行业` tag from `zt_pool`. Next step: add a `stock_concepts` or `concept_daily` table using `ak.stock_board_concept_name_em()` / `ak.stock_board_concept_hist_em()` (or Tonghuashun concept tags) so multi-concept leaders (e.g., AI + 华为 + 机器人) map to all active themes rather than one industry.
2. **Deepen `情绪冰点` (Freeze-Point Signals)**:
   - Add full-market `涨跌家数比` (up/down count across all ~5,000 A-shares) and `跌停封单额 / 核按钮指数` (`prev_zt` stocks opening or closing `<= -9%`), plus `微盘股 / 中证2000` benchmark overlay in Tab 2.
3. **龙虎榜 & 游资席位 (`lhb_detail`)**:
   - Add a post-17:30 optional sync for `ak.stock_lhb_detail_em()` to annotate high-board relay stocks in Tab 1 with notable seat net buy/sell (`席位净买入`).
4. **Individual Stock K-line Drawer**:
   - Use `ak.stock_zh_a_hist()` on click/selection in Tab 1 to plot the recent 30-day candlestick + volume chart of any selected relay leader.

---

## 9. Iteration Log

| Version | Date | Summary of Changes | Files Modified |
| :--- | :--- | :--- | :--- |
| `v1.0.0` | 2026-12-01 | Initial release: AKShare fetcher with retry & proxy bypass, SQLite persistence (`data/market.db`), 4-tier relay promotion funnel, board-shape tagging, 5-factor emotion scoring, 4-tab Streamlit UI, user & developer docs. | `app.py`, `src/*.py`, `tests/*.py`, `docs/*.md`, `README.md`, `run.bat` |
| `v1.0.1` | 2026-12-01 | **UI Layout Fix**: Extracted shared `apply_chart_layout()` helper in `app.py` to separate chart titles (`y=0.97`, `yanchor="top"`) from horizontal legends (`y=1.02`, `yanchor="bottom"`) with `t=72` top margin, eliminating title/legend overlap across all Plotly charts without altering other components. | `app.py`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.0.2` | 2026-12-01 | **Heatmap Axis Fix**: Set `xaxis=dict(type="category")`, `yaxis=dict(type="category")`, and `xgap=2, ygap=2` on Tab 3's industry rotation heatmap (`fig_hm`) so `MM-DD` date strings render as equal-width columns instead of being misparsed by Plotly into a compressed `Jan 2000–Jan 2001` date axis. | `app.py`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.0.3` | 2026-12-02 | **Sharing & Git Prep**: Added `.gitignore` (excludes `.venv/`, `data/*.db`, caches) and upgraded `run.bat` to auto-create `.venv` and install `requirements.txt` on first launch for friends on Windows with Python 3.10+. | `.gitignore`, `run.bat`, `README.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.1.0` | 2026-12-08 | **Phase 2A (Unified Schema + Trade Record Attribution)**: Added Phase 2 blueprint (`docs/PHASE2_BLUEPRINT.md`); added `trade_executions`, `trade_round_trips`, `strategy_runs`, `strategy_signals` to SQLite; implemented `src/trade_importer.py` (`TradeSourceAdapter` + `CSVExcelTradeAdapter` supporting UTF-8/GB18030/THS tab `.xls` + SHA-256 deduplication); implemented FIFO round-trip matching & emotion/tier attribution in `src/trade_analytics.py` (auto-refreshed on market sync); added Tab 5 (`💼 交割单与交易归因`) in `app.py` and full tests in `tests/test_trades.py`. | `docs/PHASE2_BLUEPRINT.md`, `src/db.py`, `src/trade_importer.py`, `src/trade_analytics.py`, `src/sync.py`, `app.py`, `tests/test_trades.py`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md`, `README.md` |
| `v1.1.1` | 2026-12-08 | **Sync Stability & Index Source Fix**: Switched `fetch_index_series()` primary source to Tencent `ak.index_zh_daily_tx` (with Sina `index_zh_daily_sina` fallback) to eliminate Eastmoney `Push2RateLimitError` causing `None` on `sh_index_pct`/`total_amount`; added pre-09:30 cutoff in `get_recent_trade_dates()`, `qdate` verification (`_verify_eastmoney_qdate`) to stop pre-open calls from saving prior-day data under today's date, and strict transient-failure abort in `sync.py` so partial timeouts never overwrite DB with `0` counts. | `src/fetcher.py`, `src/sync.py`, `tests/test_db_sync.py`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.2.0` | 2026-12-08 | **Phase 2B (DuckDB History Store & Automated BS Attribution)**: Added `duckdb` & `baostock` to `requirements.txt`; built `src/history_store.py` (`data/history.duckdb` schema for `stock_meta`, `daily_bars`, `sync_checkpoint`, `hist_market_daily`, `hist_industry_daily`) and resumable `src/history_sync.py` + `sync_history.bat`; added automated BS diagnosis (`diagnose_entry_bs`, `diagnose_exit_bs`, `post_exit_3d_max_pct`, `entry_sector_rank`, `entry_amount_ratio`) with DuckDB fallback in `src/trade_analytics.py` and interactive Candlestick + B/S replay chart in Tab 5 of `app.py`. | `requirements.txt`, `.gitignore`, `sync_history.bat`, `src/db.py`, `src/history_store.py`, `src/history_sync.py`, `src/trade_analytics.py`, `app.py`, `tests/test_history_and_bs.py`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.3.0` | 2026-12-08 | **UI Column Pinning + Phase 2C (Strategy Lab, Backtest Engine & EOD Probe)**: Pinned `代码`/`名称` columns (`PINNED_STOCK_COLS`) across wide tables in Tab 1/5/6; fixed CSRC industry lookup for ZT-pool trades and ETF diagnosis labels; built `src/strategy_engine.py` (DuckDB window-query panel loader + A-share T+1/limit-up-down/ZT-hold backtester + EOD probe), `src/strategies.py` (3 built-in relay/freeze/first-yin strategies), `src/notifier.py` (Feishu/WeCom/DingTalk Webhook), SQLite `strategy_runs`/`strategy_signals` persistence in `src/db.py`, Tab 6 (`🧪 策略回测与信号探测`) in `app.py`, and `tests/test_strategy.py`. | `app.py`, `src/db.py`, `src/trade_analytics.py`, `src/strategy_engine.py`, `src/strategies.py`, `src/notifier.py`, `tests/test_strategy.py`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.4.0` | 2026-12-08 | **Phase 3 (Concept Theme Wave Engine + Pruned 5m VWAP Dragon Initiative)**: Extended `src/history_store.py` with `concept_meta`, `stock_concepts`, `concept_daily`, `theme_waves`, `dragon_candidates`, `bars_5m`; built `src/concept_sync.py` + `sync_concepts.bat` (noise blacklist, size filter, `20cm+10cm` resonance); built `src/theme_engine.py` + `sync_5m_pruned.bat` (wave state machine, 3-day sustainability, Top-3 gain pruning, divergence-day detection, Baostock pruned 5m VWAP & first-mover scorer); added `DragonInitiativeStrategy` to `src/strategies.py` + `load_backtest_panel` join; added Tab 7 (`🐉 主线题材与龙头雷达`) in `app.py`, `docs/PHASE3_DRAGON_ENGINE.md`, and `tests/test_theme_dragon.py`. | `src/history_store.py`, `src/concept_sync.py`, `src/theme_engine.py`, `src/strategy_engine.py`, `src/strategies.py`, `app.py`, `sync_concepts.bat`, `sync_5m_pruned.bat`, `tests/test_theme_dragon.py`, `docs/PHASE3_DRAGON_ENGINE.md`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.4.1` | 2026-12-08 | **Incremental F10 Modern Concept Tagging + Curated Custom Themes**: Added zero-cost incremental per-stock concept tagging via `emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax` (`IS_PRECISE` filter + `stock_f10_checkpoint`, zero `push2` rate limit); added persistent `CUSTOM_*` curated theme manager (`save_custom_theme`, `resolve_stock_tokens`) + Tab 7 UI editor & 1-click incremental button for importing user-curated theme lists; added 20s socket timeout & auto-reconnect to Baostock 5m sync and single-query `bars_5m` preloading in `theme_engine.py`. | `src/history_store.py`, `src/concept_sync.py`, `src/theme_engine.py`, `app.py`, `sync_concepts.bat`, `tests/test_theme_dragon.py`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.5.0` | 2026-12-08 | **Multi-Label Overlapping Concept Display + Unified Frontend Sync Center**: Preserved single-copy underlying bar/trade storage while surfacing all overlapping concept tags (`load_stock_concept_tags_map`, `load_recent_concept_heat`, `load_f10_stats`) across Tab 1 (filter + tag column), Tab 3 (multi-label modern concept bar/heatmap/drilldown mode with live 15:35 EOD blend), Tab 5 (concept filter + tag column on round trips), Tab 6 (probe/backtest tag display + `dragon_all_concepts` in `DragonInitiativeStrategy`), and Tab 7 (all tags on dragon scorecard). Built `src/pipeline.py` (`PipelineOptions`, `collect_recent_active_codes`, `run_unified_sync_pipeline`), streamlined sidebar to a single 1-click post-close quick sync, consolidated all scattered sync controls into Tab 8 (`⚙️ 数据同步中心`) with 3 presets + custom 5-stage orchestrator + 4 local maintenance actions, and added unit tests in `tests/test_pipeline.py` & `tests/test_theme_dragon.py` (16/16 passing). | `src/history_store.py`, `src/strategy_engine.py`, `src/strategies.py`, `src/pipeline.py`, `app.py`, `tests/test_pipeline.py`, `tests/test_theme_dragon.py`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.6.0` | 2026-12-09 | **Multi-Theme Dragon Selection + Async Sync Engine + Stage 4 Decoupling & 30d Incremental Speedup + Lazy UI Refactor & Local Usage Telemetry**: Added thread-safe per-file DuckDB `RLock` + cached `init_history_db` and `load_dragon_candidates_for_waves()` in `src/history_store.py`; added WAL mode + `ui_usage_events` telemetry (`record_usage_event`, `load_usage_summary`, `clear_usage_events`) in `src/db.py`; optimized `rebuild_concept_daily` & `build_theme_waves_and_dragons` with fast dict-indexed slicing and 30-day incremental window merging (`0.48s` concept_daily + `~11s` waves vs ~60-120s full 3y); built `src/sync_jobs.py` (`SyncJobManager` single-queue daemon worker) and decoupled Stage 4 from daily fast sync in `src/pipeline.py`; refactored `app.py` (~2,200 -> ~200 lines) into lazy-rendered navigation + `ui/` package (`common.py`, `tab_market.py`, `tab_trades.py`, `tab_strategy.py`, `tab_dragon.py`, `tab_sync.py`) with `@st.fragment(run_every=3)` live async banner + non-disruptive `st.toast` & manual refresh button, multi-select / "All Themes" flat dragon table in Tab 7, and local usage analytics in Tab 8; added `docs/ROADMAP.md` and expanded test suite to 19 passing tests. | `app.py`, `ui/*.py`, `src/history_store.py`, `src/db.py`, `src/concept_sync.py`, `src/theme_engine.py`, `src/pipeline.py`, `src/sync_jobs.py`, `tests/test_pipeline.py`, `tests/test_theme_dragon.py`, `tests/test_db_sync.py`, `docs/ROADMAP.md`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md`, `README.md` |
| `v1.7.0` | 2026-12-09 | **Severe Abnormal Fluctuation (严重异动监管) Monitor + UI Clipping Fix + Dynamic Sidebar Page TOC**: Added `index_daily_bars` to `src/history_store.py`; built `src/anomaly_monitor.py` (`sync_benchmark_indices` for 4 official exchange indices `sh000002`/`sz399107`/`sz399102`/`sh000688`, dividend-adjusted rolling 10d-100% / 30d-200% deviation scanner excluding ST, live `market.db` same-day overlay, and `T+1..T+5` trigger price/ratio/headroom forecast); hooked automatic benchmark index update into Stage 1 of `src/pipeline.py`; integrated Tab 1 Section 4 (`4️⃣ 严重异动监管预警与未来 5 日压异动空间`) + `监管预警` column in Tab 1 relay ladder + 5-day release chart; fixed top heading clipping (`padding-top: 3.1rem`) and horizontal radio nav wrapping (`flex-wrap: wrap`) in `app.py`; added smooth zero-rerun left-sidebar dynamic section TOC (`PAGE_TOC_MAP`, `render_sidebar_toc`, `render_section_anchor`) across all 8 pages; added `tests/test_anomaly.py`. | `src/history_store.py`, `src/anomaly_monitor.py`, `src/pipeline.py`, `app.py`, `ui/*.py`, `tests/test_anomaly.py`, `tests/test_pipeline.py`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.7.1` | 2026-12-10 | **Local Config Decoupling & Open-Source Governance Hygiene**: Added stdlib-only `src/config.py` + `config.local.example.toml` template (gitignored `config.local.toml` & `STATUS.local.md`) wired into `src/db.py`, `src/history_store.py`, `app.py`, and `ui/tab_strategy.py` (`data_dir`, `bypass_proxy`, `webhook_url`, Git/Agent local overrides); added `tests/test_config.py`; published sanitized engineering governance docs (`AGENTS.md`, `STATUS.md`, `DECISIONS.md`, `docs/PITFALLS.md`) and `.agents/` rules & skills with zero hardcoded local paths or personal data. | `src/config.py`, `src/db.py`, `src/history_store.py`, `app.py`, `ui/tab_strategy.py`, `tests/test_config.py`, `config.local.example.toml`, `.gitignore`, `README.md`, `AGENTS.md`, `STATUS.md`, `DECISIONS.md`, `docs/PITFALLS.md`, `docs/DEVELOPER_CONTEXT.md`, `.agents/**` |
| `v1.7.2` | 2026-12-10 | **Active AI Rule/Config Contract Verification & GNU GPLv3 Licensing**: Fixed `.agents/rules/*.md` auto-loading by adding `trigger: always_on` frontmatter; added lightweight `GEMINI.md` bridge and explicit `config.local.toml`/`STATUS.local.md` consumption contracts across `AGENTS.md`, rules, and skills; added `config_loaded`/`config_file` diagnostics and masked `python -m src.config` CLI in `src/config.py`; wired `get_default_bypass_proxy()` into `src/concept_sync.py` CLI and live local-config status indicator into Tab 8 (`ui/tab_sync.py`); added official verbatim GNU GPLv3 `LICENSE` (`GPL-3.0-or-later`) with GPLv3 badge/notice in `README.md` and `docs/USER_GUIDE.md`; added guardrail tests in `tests/test_config.py` verifying `config.local.example.toml`, `.agents/rules/*.md` frontmatter, `.agents/skills/*/SKILL.md`, and `LICENSE`. | `LICENSE`, `GEMINI.md`, `AGENTS.md`, `STATUS.md`, `README.md`, `src/config.py`, `src/concept_sync.py`, `ui/tab_sync.py`, `tests/test_config.py`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md`, `.agents/rules/*.md`, `.agents/skills/calibrate-anomaly-and-data/SKILL.md`, `.agents/skills/release-and-push-github/SKILL.md` |
| `v1.8.0` | 2026-12-10 | **Four-Workspace Two-Level IA Refactoring & Navigation Guardrails**: Reorganized 8 flat wrapped top tabs into 4 left-sidebar workspaces (`📊 每日盘后复盘`, `🐉 题材与龙头`, `💼 实盘与策略`, `⚙️ 数据与系统`) × 11 lazy-rendered single-row sub-views with per-workspace sub-view memory and persistent top 6 daily KPI cards; unified theme rotation, dragon radar, and dedicated `📌 精选题材库` (`render_custom_themes_tab`) under `🐉 题材与龙头`; extracted `🚨 严重异动` (`render_anomaly_tab`, keeping `监管预警` badges linked in relay ladder) and `📊 使用频次与设置` (`render_usage_and_settings_tab`, with sanitized local config overview); upgraded `📋 简报与笔记` with directly accessible 1-click Markdown copy for Feishu review docs; collapsed sidebar proxy toggle & DB summary into `🔧 网络与本地库状态`; added `WORKSPACE_NAV` single source of truth in `ui/common.py` and offline anchor/dispatch guardrail tests in `tests/test_ui_navigation.py` (35/35 passing). | `app.py`, `ui/common.py`, `ui/tab_market.py`, `ui/tab_dragon.py`, `ui/tab_sync.py`, `ui/tab_trades.py`, `ui/tab_strategy.py`, `tests/test_ui_navigation.py`, `STATUS.md`, `DECISIONS.md`, `README.md`, `docs/ROADMAP.md`, `docs/PITFALLS.md`, `docs/USER_GUIDE.md`, `docs/DEVELOPER_CONTEXT.md`, `.agents/rules/ui-and-conventions.md`, `.agents/rules/iteration-discipline.md` |
| `v1.9.0` | 2026-12-10 | **Universal Forward-Adjusted Daily K-Line Viewer (MA3/5/7/20/30/250 + Multi-Layer Overlays)**: Added DuckDB read helpers (`load_stock_search_catalog`, `load_stock_meta_one`, `load_stock_dragon_waves`, `load_recent_market_trade_dates`) in `src/history_store.py`; built `src/kline_engine.py` reconstructing exact dividend/split QFQ OHLC via backward-chained `preclose/prev_close` (<= 1e-6 vs Baostock `adjustflag='2'`), pre-computing `MA3/5/7/20/30/250` on the full 3-year sequence before window slicing, auto-blending 1-day live `qt.gtimg.cn` OHLCV (with multi-day gap protection + 1-click single-stock Baostock `sync_single_stock_recent_bars`), computing single-stock severe-anomaly T+1 line, and projecting trade `B/S` points onto QFQ coordinates while preserving raw execution prices in hover; built `ui/stock_viewer.py` (dual-panel Plotly chart with `YY-MM-DD` category axis & `x unified` crosshair, debounced dataframe row-selection state machine, 1280px `@st.dialog` modal & reusable panel); wired global sidebar search (`app.py`), single-row click-to-open across 5 views (`relay`, `anomaly`, `theme_rotation`, `dragon_radar`, `strategy`), and embedded upgrade in `ui/tab_trades.py`; added `tests/test_kline.py` & modal mount guardrail (42/42 passing, 0 warnings). | `src/history_store.py`, `src/kline_engine.py`, `ui/stock_viewer.py`, `app.py`, `ui/tab_market.py`, `ui/tab_dragon.py`, `ui/tab_strategy.py`, `ui/tab_trades.py`, `tests/test_kline.py`, `tests/test_ui_navigation.py`, `STATUS.md`, `DECISIONS.md`, `docs/PITFALLS.md`, `docs/ROADMAP.md`, `docs/USER_GUIDE.md`, `README.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.10.0` | 2026-12-10 | **Sub-200ms K-Line & UI Performance Optimization + Dual-Persistence Job Logger + Data Contracts Governance**: Fixed 5–12s click latency by consolidating 6 K-line DuckDB queries into single-connection `load_stock_kline_duckdb_payload()` (273ms → 35ms) and batched `load_stocks_preclose_on_date()`, tightening `scan_market_severe_anomalies()` SQL pre-filter to current-state `arg_max/MIN` (4,560ms → 958ms cold, 100% alert parity), restricting `fetch_tx_live_bar()` strictly to `len(missing_days)==1` with `(1.5, 2.5)`s timeout (eliminating spurious 6s stalls when fresh), and introducing SQLite/DuckDB+WAL file-fingerprint `@st.cache_data` layer (`get_db_cache_fingerprint`) across sidebar, relay, anomaly, dragon, trades, strategy, and K-line viewer; built extensible `src/job_logger.py` (`JobLogRecord` `schema_version=1`, before/after `db_delta` audit, secret masking) with dual persistence to SQLite `sync_job_logs` + monthly `<log_dir>/sync_jobs_YYYYMM.jsonl`, startup hydration in `SyncJobManager`, step `metrics`/`elapsed_sec` in `src/pipeline.py`, single-stock K-line sync audit trail, and filterable diff/export viewer in `ui/tab_sync.py`; authored single-source-of-truth `docs/DATA_CONTRACTS.md` (12 SQLite + 14 DuckDB tables + 16 dataclasses + APIs + Contract Changelog), `.agents/rules/dev-standards-and-contracts.md` (`trigger: always_on`), and automated drift-guard tests (`tests/test_contracts.py` & `tests/test_job_logger.py`, 49/49 passing, 0 warnings); documented phased open-source UI roadmap (`ADR-014`). | `src/history_store.py`, `src/anomaly_monitor.py`, `src/kline_engine.py`, `src/config.py`, `src/db.py`, `src/job_logger.py`, `src/pipeline.py`, `src/sync_jobs.py`, `ui/common.py`, `ui/stock_viewer.py`, `ui/tab_market.py`, `ui/tab_dragon.py`, `ui/tab_trades.py`, `ui/tab_strategy.py`, `ui/tab_sync.py`, `app.py`, `config.local.example.toml`, `docs/DATA_CONTRACTS.md`, `.agents/rules/dev-standards-and-contracts.md`, `tests/test_contracts.py`, `tests/test_job_logger.py`, `tests/test_kline.py`, `AGENTS.md`, `GEMINI.md`, `STATUS.md`, `DECISIONS.md`, `docs/PITFALLS.md`, `docs/ROADMAP.md`, `docs/USER_GUIDE.md`, `README.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.11.0` | 2026-12-11 | **Phase 1 — Versioned Dual-DB Schema Migration Engine + 4-Layer Regression Safety Net + Strictly Read-Only Local Diagnostics**: Built `src/migrations.py` (`MigrationStep`, `SchemaStatus`, Class A/B/C compatibility tiers) adding `schema_migrations` to SQLite (synced with `PRAGMA user_version` + atomic WAL-safe pre-upgrade backup rotation under `<data_dir>/backups/`) and DuckDB (with `ensure_duckdb_columns` additive column evolution), integrated cleanly into `src/db.py::init_db()` and `src/history_store.py::init_history_db()`; built strictly read-only CLI `src/diagnostics.py` (`DiagnosticReport`, `collect_readonly_diagnostics`, `compare_diagnostic_fingerprints`, `--save-baseline` / `--compare`) for zero-write refactoring regression proof; fixed `SyncJobManager.submit_pipeline()` default-argument isolation bug (`PITFALL #20`) and 2 Pandas/NumPy `Timedelta` deprecation warnings (`src/history_sync.py`, `ui/tab_strategy.py`); added 4 comprehensive regression test suites (`tests/test_migrations.py` covering v1.0/v1.1/v1.5 legacy DB upgrades, `tests/test_ui_smoke.py` rendering all 11 sub-views + KPI + K-line across empty & populated DBs, `tests/test_e2e_pipeline.py` full dual-DB pipeline E2E, `tests/test_golden_regression.py` locking all 6 quantitative engines) bringing baseline to 59/59 passing with 0 warnings; published `docs/NEXT_STAGE_PLAN.md` (`v1.11`–`v1.14`) and `ADR-015`. | `src/migrations.py`, `src/diagnostics.py`, `src/db.py`, `src/history_store.py`, `src/sync_jobs.py`, `src/history_sync.py`, `ui/tab_strategy.py`, `tests/test_migrations.py`, `tests/test_ui_smoke.py`, `tests/test_e2e_pipeline.py`, `tests/test_golden_regression.py`, `tests/test_pipeline.py`, `tests/test_contracts.py`, `docs/NEXT_STAGE_PLAN.md`, `docs/DATA_CONTRACTS.md`, `docs/ROADMAP.md`, `docs/PITFALLS.md`, `docs/DEVELOPER_CONTEXT.md`, `STATUS.md`, `DECISIONS.md`, `.agents/rules/dev-standards-and-contracts.md` |
| `v1.12.0` | 2026-12-11 | **Phase 2 — Code Slimming, Shared `src/common/` Layer & Facade-Compatible Modular Split (Zero Behavior Drift)**: Extracted 4 shared low-level modules under `src/common/` (`stock_codes.py`, `http_client.py`, `tx_quotes.py` supporting suspended-stock & batched Keep-Alive OHLCV, `baostock_client.py` unifying socket timeout & logout), wiring them across `history_sync.py` (adding missing socket timeout protection), `kline_engine.py`, `anomaly_monitor.py`, `theme_engine.py`, `concept_sync.py` (fixing `ThreadPoolExecutor` env-mutation race via thread-safe `http_session`), `pipeline.py`, and `trade_analytics.py`; split `src/db.py` (1,074→63 lines) into `src/storage/sqlite_{core,market,trades,strategy,telemetry}.py`, split `src/history_store.py` (1,459→97 lines) into `src/storage/duckdb_{core,bars,concepts,dragon,kline}.py` (routing all submodule calls through `sqlite_core`/`duckdb_core` hooks), and split `ui/tab_market.py` (1,163→18 lines) into `ui/tab_{relay,anomaly,emotion,theme,journal}.py` + reusable `ui/components/{tables,sync_actions}.py` (also consolidating `ui/tab_dragon.py`, `ui/tab_strategy.py`, and `app.py`) while keeping 100% backward-compatible facades; archived low-frequency `.bat` scripts into `scripts/` (retaining root `run.bat`); expanded `tests/test_contracts.py` to recursive `src/**/*.py` scanning and added `tests/test_common.py` (64/64 passing, 0 warnings); codified plan-time workload assessment & session-splitting discipline (`PITFALL #22` & `.agents/rules/`); verified **0.000000 diff** against Phase 1 golden snapshot and real-DB read-only baseline via `python -m src.diagnostics --compare`. | `src/common/*.py`, `src/storage/*.py`, `src/db.py`, `src/history_store.py`, `src/history_sync.py`, `src/kline_engine.py`, `src/anomaly_monitor.py`, `src/theme_engine.py`, `src/concept_sync.py`, `src/pipeline.py`, `src/trade_analytics.py`, `ui/components/*.py`, `ui/tab_{relay,anomaly,emotion,theme,journal,market,dragon,strategy,sync}.py`, `app.py`, `scripts/*.bat`, `tests/test_common.py`, `tests/test_ui_smoke.py`, `tests/test_e2e_pipeline.py`, `tests/test_contracts.py`, `.agents/rules/*.md`, `AGENTS.md`, `STATUS.md`, `DECISIONS.md`, `docs/DATA_CONTRACTS.md`, `docs/DEVELOPER_CONTEXT.md`, `docs/PITFALLS.md`, `docs/NEXT_STAGE_PLAN.md` |
| `v1.13.0` | 2026-12-11 | **Phase 3 — Whole-Market Daily Incremental K-Line (`smart_gap`) + Flexible N-Day Lookback & Gap Repair**: Built `DailyBarsGapStatus`, `DailyTxSyncReport`, `SmartGapSyncReport`, `sync_stock_meta`, `collect_active_core_codes`, offline-first 50%-coverage `detect_daily_bars_gap`, batched `qt.gtimg.cn` `sync_daily_bars_today_tx` (dual 15:00 clock/quote-timestamp intraday guard, `volume<=0` suspended `tradestatus=0` zero-price protection, single-SQL `load_prev_lianban_map` lianban continuation, gap-aware checkpoint advancement), and layered minimum-API `sync_recent_gap_smart` (`gap=0` 0 calls / `gap=1` TX batch only / `2..7d` active-core Baostock + TX batch / `>7d` TX today + manual backfill flag) in `src/history_sync.py`; fixed `sync_baostock_history` pre-17:30 empty-return checkpoint bug (`PITFALL #23`) + `10002007` disconnect reconnect retry and extended with `lookback_days`, `start_date`, `scope` (`full_market`/`active_core`/`trades_only`), `repair_gaps`, and `<1s` 15-day-warmup atomic `rebuild_historical_emotion(incremental_days=...)`; added `src/storage/duckdb_bars.py` read helpers (`load_stock_meta_codes`, `load_prev_lianban_map`, `load_daily_bars_coverage_summary`, facade 40→43 symbols); wired 7 backward-compatible `history_mode` paths into `src/pipeline.py::PipelineOptions` & Stage 2, added WAL-cached `ui/common.py::cached_daily_bars_gap` (zero network, zero DB writes per `PITFALL #24`) and top `>7d` gap yellow banner `ui/components/sync_actions.py::render_daily_bars_gap_banner` in `app.py`, defaulted sidebar quick sync & Sync Center `daily_eod` preset to `smart_gap`, and upgraded `ui/tab_sync.py` Card ② to support whole-market today / flexible N-day lookback (`5/7/15/30/60/90`d) / active-core fast backfill / 1–3Y full base; evaluated `ak.stock_zh_a_spot_tx` (no OHLC/preclose/timestamp, reserved for future new-listing discovery only); expanded offline test suite to 88/88 passing (0 warnings) and calibrated against real local DB. | `src/common/tx_quotes.py`, `src/storage/duckdb_bars.py`, `src/history_store.py`, `src/history_sync.py`, `src/pipeline.py`, `ui/common.py`, `ui/components/sync_actions.py`, `app.py`, `ui/tab_sync.py`, `tests/test_history_sync.py`, `tests/test_pipeline.py`, `tests/test_ui_smoke.py`, `tests/test_e2e_pipeline.py`, `docs/DATA_CONTRACTS.md`, `docs/PITFALLS.md`, `DECISIONS.md`, `STATUS.md`, `docs/USER_GUIDE.md`, `README.md`, `docs/DEVELOPER_CONTEXT.md` |
| `v1.14.0` | 2026-12-15 | Added the three starter packs and page-specific guidance. Verified all 11 views with empty and ready sample stores. The shared job manager now emits one alert per live result and keeps audit history separate. Dismissing the banner leaves the rest of the page intact. | `app.py`, `src/data_readiness.py`, `src/sync_jobs.py`, `ui/`, `tests/test_data_readiness.py`, `tests/test_pipeline.py`, `tests/test_ui_smoke.py`, `docs/`, `README.md`, `STATUS.md` |
| `v1.15.0-dev` | 2026-12-15 | The emotion view shows daily breadth and sorted returns for the selected date. It distinguishes excluded records from missing detail and checks counts against the same day's rebuilt summary. SQLite initialization skips redundant writes to the schema version so unchanged pages reuse cached reads. | `app.py`, `src/market_breadth.py`, `src/migrations.py`, `ui/common.py`, `ui/tab_emotion.py`, `tests/`, `docs/`, `README.md`, `STATUS.md` |
| `v1.16.0-dev` | 2026-12-15 | The journal reads a local JSON report for the selected day and renders five plain-text sections. Report errors leave the system brief and personal notes usable. Unsaved edits survive date and view changes within the session. Project defaults bind Streamlit to loopback and disable usage reporting. | `src/review_report.py`, `ui/tab_journal.py`, `ui/common.py`, `.streamlit/config.toml`, `tests/`, `docs/` |
| `v1.16.0-dev` | 2026-12-15 | Added an offline-first minute review command. Explicit sync validates recent bars against local daily prices. Tests exercise the skill's command arguments and time cutoffs with temporary stores. | `src/review_intraday.py`, `tests/test_review_intraday.py`, `.agents/skills/relay-discussion/`, `docs/` |
| `v1.16.0-dev` | 2026-12-16 | Ledger reconciliation now uses verified account coverage and checks proposed execution hashes before writing. Intraday CLI tests distinguish batch errors from per-symbol results and log failures. | `src/tzzb_reconciliation.py`, `src/review_intraday.py`, `.agents/skills/`, `tests/`, `docs/` |
| `v1.16.0-dev` | 2026-12-16 | One local engineering session registers a scope. Other sessions hand off requests through a private inbox. Users can reassign the role after interruption. | `scripts/agent_coordination.py`, `tests/test_agent_coordination.py`, `AGENTS.md`, `.agents/`, `docs/AI_COLLABORATION.md` |
| `v1.16.0-dev` | 2026-12-16 | Local requests retain proposals, version targets and acceptance history across sessions. Per-request revisions protect concurrent updates independently of the engineering registration. | `scripts/request_flow.py`, `scripts/agent_coordination.py`, `tests/test_agent_coordination.py`, `docs/REQUESTS.md` |
| `v1.16.0-dev` | 2026-12-16 | Five project-scoped Codex subagents provide read-only advice. The parent retains write authority. The local roles command checks the profiles and limits ticket handoffs to structured metadata. | `.codex/agents/`, `scripts/agent_coordination.py`, `tests/test_native_agents.py`, `docs/NATIVE_AGENTS.md` |
| `v1.16.0-dev` | 2026-12-17 | The sidebar and one-shot quick-sync skill share a preset. Dated runs verify the requested session and retain market evidence if local attribution fails. Pool refreshes skip unverified dates and expired requests. Candidate selection respects the cutoff. Job managers acquire per-store locks across processes. | `src/quick_sync.py`, `src/sync_target.py`, `src/pipeline.py`, `src/sync_jobs.py`, `src/fetcher.py`, `src/anomaly_monitor.py`, `app.py`, `tests/`, `.agents/skills/quick-sync/` |
| `v1.16.0-dev` | 2026-12-17 | The review session saves ranked questions and minutes in a separate local file bound to a dated draft. The home view and journal refresh their discussion fragments independently of the note editor. Each user decision has its own record. | `src/review_report.py`, `src/review_discussion.py`, `scripts/review_discussion.py`, `scripts/agent_coordination.py`, `ui/tab_journal.py`, `ui/common.py`, `app.py`, `.agents/skills/relay-discussion/`, `.codex/agents/relay_journal.toml`, `tests/`, `docs/` |
| `v1.16.0-dev` | 2026-12-17 | A temporary inbox and a loopback CLI probe exercise event selection, coalescing and identity checks. Queue acceptance, resume failure and actual receipt require separate evidence. The production workflow still uses manual inbox checks. | `tests/test_inbox_notification.py`, `tests/inbox_cli_probe.py`, [research notes](INBOX_NOTIFICATION.md) |
| `v1.16.0-dev` | 2026-12-17 | An explicitly authorized product session can send one fixed read-only notice to the bound engineering session after confirming it is idle. The sender reserves the attempt before calling the CLI. The receiver only reports identity checks and inbox counts. | `scripts/inbox_trial.py`, `tests/test_inbox_trial.py`, [trial procedure](INBOX_NOTIFICATION.md) |
| `v1.16.0-dev` | 2026-12-17 | A PM decision on one explicitly bound pilot can notify its original engineering session after the receipt lock is released. Each phase reserves a single attempt. The existing receipt journal serializes claims and acceptance closure. | `scripts/agent_coordination.py`, `scripts/inbox_events.py`, `tests/test_inbox_events.py`, `tests/inbox_cli_probe.py`, [event workflow](INBOX_NOTIFICATION.md) |
| `v1.16.0-dev` | 2026-12-18 | Added a single-session engineering controller for ready → active → verify, with durable runtime identifiers, idempotent status reads and explicit user acceptance remaining outside the controller. | `scripts/harness_orchestrator.py`, `tests/test_harness_orchestrator.py`, `docs/DATA_CONTRACTS.md`, `docs/REQUESTS.md`, `docs/AI_COLLABORATION.md`, `STATUS.md` |
| `v1.16.0-dev` | 2026-12-19 | Extended guided review discussions with one durable current question, explicit temporary-question dispositions, derived omissions and stage-end checks so a later session can recover progress safely. | `src/review_discussion.py`, `scripts/review_discussion.py`, `ui/tab_journal.py`, `tests/test_review_discussion.py`, `tests/test_ui_smoke.py`, `docs/DATA_CONTRACTS.md` |

