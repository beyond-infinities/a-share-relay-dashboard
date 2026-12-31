# 数据结构、模型与接口契约手册 (DATA CONTRACTS)

> **单一事实来源 (Single Source of Truth)** · 当前契约基线 **`v1.16.0-dev`**（2026-12-16）
> **维护纪律**：遵循 `.agents/rules/dev-standards-and-contracts.md`，任何新增或修改 SQLite/DuckDB 表结构、Python `@dataclass` 模型、本地结构化文件格式、外部数据源接口或跨模块公开函数签名，**必须同步更新本文件并在文末「契约变更留痕 (Contract Changelog)」追加记录**；离线测试套件 `tests/test_contracts.py` 会自动拦截遗漏。

---

## 1. SQLite (`data/market.db`, WAL 模式) — 全部 14 张表

所有 `trade_date` 均统一为 8 位字符串 `YYYYMMDD`；6 位股票代码 `code` 统一零填充（如 `000158`）。默认路径由 `src/config.py::get_default_market_db_path()` 解析。

| 表名 | 主键 / 唯一约束 | 写入模块 | 核心字段与业务语义 | 数据保护红线 |
| :--- | :--- | :--- | :--- | :--- |
| `daily_summary` | `PK (trade_date)` | `src/db.py` (`save_day_snapshot` / `update_daily_note`) | `zt_count`, `lianban_count`, `dt_count`, `zb_count`, `zb_rate`, `max_height`, `prev_zt_*`, `prev_lb_*`, `promo_1_to_2_rate`, `promo_2_to_3_rate`, `promo_lb_rate`, `sh_index_close`, `sh_index_pct`, `total_amount`, `emotion_score`, `emotion_phase`, `notes`, `synced_at` | **重抓覆盖时必须无条件保留用户 `notes`** |
| `zt_pool` | `PK (trade_date, code)` | `src/db.py` | 当日涨停池：`name`, `pct_chg`, `close_price`, `amount`, `float_mv`, `total_mv`, `turnover_rate`, `seal_amount`, `first_seal_time`, `last_seal_time`, `bomb_count`, `limit_stat`, `lianban_count`, `industry`, `daily_attribution`（涨停接口提供时保存的当日原始原因，缺失时为空） | 单副本按日替换 |
| `zt_daily_attributions` | `PK (trade_date, code, topic)` | `src/storage/sqlite_market.py` | 当日题材证据：`raw_reason`, `source_name`, `source_ref`, `source_time`, `limit_up_time`, `evidence_time`, `source_status`, `ai_judgment`, `user_correction`, `correction_history_json`, `corrected_at`, `updated_at`。同股同日允许多个 `topic`，空题材行表示缺证待核 | 来源与 AI 字段可幂等重跑，用户纠正按交易日、股票和原题材保存并保留历史，不回写 `zt_pool`、行情或长期概念。`source_time > limit_up_time` 时标记 `late`，不作为当日显示归因 |
| `prev_zt_pool` | `PK (trade_date, code)` | `src/db.py` | 昨日涨停今日表现：`yesterday_lianban`, `yesterday_seal_time`, `pct_chg`, `close_price`, `limit_up_price`, `turnover_rate`, `speed`, `amplitude`, `today_promoted`, `today_lianban`, `industry` | 单副本按日替换 |
| `zb_pool` | `PK (trade_date, code)` | `src/db.py` | 当日炸板池：`pct_chg`, `close_price`, `limit_up_price`, `amount`, `turnover_rate`, `first_seal_time`, `bomb_count`, `limit_stat`, `amplitude`, `industry` | 东财仅留 30 天，本地永久留存 |
| `dt_pool` | `PK (trade_date, code)` | `src/db.py` | 当日跌停池：`pct_chg`, `close_price`, `amount`, `turnover_rate`, `seal_amount`, `last_seal_time`, `board_amount`, `continuous_dt`, `open_count`, `industry` | 网络异常时禁止写 0 覆盖 |
| `tier_promotions` | `PK (trade_date, from_tier)` | `src/db.py` | 4 级晋级漏斗（`from_tier` ∈ `{1,2,3,4}`）：`tier_label`, `from_count`, `promoted_count`, `promotion_rate`, `avg_pct`, `win_rate`, `promoted_stocks_json` | 按日由 `zt_pool` × `prev_zt_pool` 计算 |
| `trade_executions` | `PK (id)`, `UNIQUE (exec_hash)` | `src/db.py` (`insert_trade_executions`) | 原始交割单成交流水：`exec_hash` (SHA-256 去重), `trade_date`, `trade_time`, `code`, `name`, `side` (`BUY`/`SELL`), `price`, `quantity`, `amount`, `commission`, `stamp_duty`, `transfer_fee`, `net_cash_flow`, `source`, `order_id`, `notes`, `imported_at` | **用户资产红线：任何同步不得删除或篡改** |
| `trade_round_trips` | `PK (id)`, `UNIQUE (trip_key)` | `src/trade_ledger.py` → `src/storage/sqlite_trades.py` (`_replace_trips`) | FIFO 撮合交易回合：`code`, `name`, `entry_date`, `exit_date`, `status` (`CLOSED`/`OPEN`), `buy_qty`, `sell_qty`, `avg_buy_price`, `avg_sell_price`, `buy_amount`, `sell_amount`, `total_fees`, `net_pnl`, `return_pct`, `holding_days`, `entry_emotion_*`, `entry_tier_label`, `entry_amount_ratio`, `entry_sector_rank`, `entry_bs_diagnosis`, `exit_bs_diagnosis`, `post_exit_3d_max_pct`, `strategy_tag`, `mistake_tag`, `review_note` | **重算归因时按 `trip_key` 严格保留主观 `strategy_tag` / `mistake_tag` / `review_note`** |
| `strategy_runs` | `PK (run_id)` | `src/db.py` (`save_strategy_run`) | 已保存历史回测记录：`strategy_name`, `params_json`, `start_date`, `end_date`, `total_return_pct`, `win_rate`, `profit_factor`, `max_drawdown_pct`, `trade_count`, `equity_curve_json`, `created_at` | 只增不覆盖 |
| `strategy_signals` | `PK (trade_date, strategy_name, code)` | `src/db.py` (`save_strategy_signals`) | 盘后策略探测信号：`name`, `signal_type`, `score`, `reason`, `notified`, `created_at` | 幂等 Upsert |
| `ui_usage_events` | `PK (id)` | `src/db.py` (`record_usage_event`) | 纯本地频次埋点：`event_time`, `event_date`, `page_name`, `action_name`, `detail` | 100% 本地统计、失败静默兜底 |
| `sync_job_logs` | `PK (job_id)` | `src/job_logger.py` (`persist_job_start`、`persist_job_log`) | 后台/单步任务审计日志：`schema_version`, `job_type`, `trigger_source`, `title`, `status`, `started_at`, `finished_at`, `elapsed_sec`, `params_json`, `steps_json`, `updates_summary`, `db_delta_json`, `logs_json`, `warnings_json`, `errors_json`, `extra_json` | 敏感参数自动脱敏；与应用重启解耦持久化 |
| `schema_migrations` | `PK (version)` | `src/migrations.py` (`run_sqlite_migrations`) | Schema 版本留痕：`version`, `name`, `applied_at`, `notes`（同步维护 `PRAGMA user_version`） | 升级现有老库前自动 WAL-safe 备份至 `<data_dir>/backups/`（保留最近 3 份） |

---

## 2. DuckDB (`data/history.duckdb`) — 全部 15 张表

所有连接必须经过 `src/history_store.py::get_history_connection()`（按文件路径 `threading.RLock` 串行化）。默认路径由 `src/config.py::get_default_history_db_path()` 解析。

| 表名 | 主键 | 写入模块 | 核心字段与业务语义 | 性能与业务约束 |
| :--- | :--- | :--- | :--- | :--- |
| `stock_meta` | `PK (code)` | `src/history_sync.py` -> `upsert_stock_meta` | 全 A 股元数据：`bs_code`, `name`, `industry` (证监会行业), `board` (`MAIN`/`CHINEXT`/`STAR`/`BSE`), `limit_pct`, `updated_at` | 用于全局搜股目录与板块涨跌幅判定 |
| `daily_bars` | `PK (trade_date, code)` | `src/history_sync.py` / `src/kline_engine.py` -> `upsert_daily_bars` | 3 年全市场**不复权**日线：`open`, `high`, `low`, `close`, `preclose`, `volume`, `amount`, `turnover`, `pct_chg`, `is_st`, `tradestatus`, `is_zt`, `is_dt`, `touched_zt`, `lianban_count` | **严格单副本不复权**（保涨跌停精确性）；前复权由 `preclose/prev_close` 链式实时还原 |
| `sync_checkpoint` | `PK (code)` | `src/history_sync.py` / `src/kline_engine.py` | 个股断点续传位点：`last_synced_date`, `row_count`, `updated_at` | 单股补齐仅推进至实际拉取到的 `max_td` |
| `smart_gap_pending` | `PK (target_date, trade_date, code)` | `src/daily_coverage.py` | 本次智能补缺目标日、所缺交易日和活跃股代码 | 取价前登记。恢复时按原名单复核，批量覆盖率不抵消单股缺项。核齐并完成本次所需汇总后清除。 |
| `wave_refresh_progress` | `PK (id=1)` | `src/storage/derived_state.py` | `completed_date` 为上次成功的日历末日，`pending_start`、`pending_cutoff` 分别记录未完成的重放与评分起点，`run_id` 标明进行中的批次 | 计算前记录范围。同一批次完成后随结果清除待补范围，后来批次可覆盖旧批次，旧批次禁止反向覆盖。 |
| `observation_batches` | `PK (revision)` | `src/storage/availability.py` | `observed_at` 上海时间、`source`、可空的 `roster_date` 和 `roster` 代码数组 | [观察批次](#historical-availability) |
| `stock_meta_versions` | `PK (code, revision)` | 同上 | `name, industry, board, limit_pct` | 目录变更 |
| `concept_versions` | `PK (concept_code, revision)` | 同上 | `concept_name, member_count, is_noise, removed, members` | 含删除及多对多成员 |
| `daily_bar_availability` | `PK (trade_date, code)` | 同上 | `first_revision, price_revision, revision` | 首次留痕、完整行情确认与当前版本，无价格副本 |
| `derived_refresh_state` | `PK (stage)` | `src/storage/derived_state.py`、`src/history_sync.py` | 日线汇总 daily、题材波段 waves、概念日表 concepts 各一条。inputs 保存算法版本、DuckDB 版本、窗口参数和源表指纹，outputs 保存对应范围内派生表的指纹。区间补缺另用 backfill:YYYYMMDD 暂存待重建日，inputs 为该日期，outputs 为空串 | 复用凭据不代表日线覆盖。写回前复核数据，同事务提交结果与凭据。定日汇总不复用，成功提交时清理对应待重建日。 |
| `hist_market_daily` | `PK (trade_date)` | `src/history_sync.py` (`rebuild_historical_emotion`) | 3 年重建全市场情绪：`zt_count`, `lianban_count`, `dt_count`, `zb_count`, `zb_rate`, `max_height`, `up_count`, `down_count`, `total_amount`, `amount_ma5`, `amount_ratio_ma5`, `prev_zt_avg_pct`, `prev_lb_avg_pct`, `prev_zt_win_rate`, `promo_1_to_2_rate`, `promo_2_to_3_rate`, `promo_lb_rate`, `emotion_score`, `emotion_phase`, `top_industries_json` | 供策略回测与交割单历史情绪匹配 |
| `hist_industry_daily` | `PK (trade_date, industry)` | `src/history_sync.py` (`rebuild_historical_emotion`) | 3 年行业热度排名：`zt_count`, `lianban_count`, `max_height`, `avg_pct`, `total_amount`, `rank_by_zt` | 交割单与策略按证监会行业关联 |
| `concept_meta` | `PK (concept_code)` | `src/concept_sync.py` / `src/history_store.py` | 概念板块元数据：`concept_name`, `member_count`, `is_noise`, `updated_at`（前缀 `CUSTOM_*` / `EM_*`） | **`CUSTOM_*` 置顶且永不被 F10 自动覆盖** |
| `stock_concepts` | `PK (concept_code, code)` | `src/concept_sync.py` / `src/history_store.py` | 多对多概念标签映射：`concept_code`, `concept_name`, `code` | 标签自由重叠、底层行情不复制 |
| `concept_daily` | `PK (trade_date, concept_code)` | `src/concept_sync.py` (`rebuild_concept_daily`) | 概念日度强度：`member_count`, `zt_count`, `zt_20cm_count`, `zt_10cm_count`, `has_resonance`, `lianban_count`, `max_height`, `zb_count`, `zb_rate`, `avg_pct`, `up_ratio`, `total_amount`, `rank_by_zt` | 支持 `incremental_days=30` 极速增量合并 |
| `theme_waves` | `PK (wave_id)` | `src/theme_engine.py` (`build_theme_waves_and_dragons`) | 主线波段状态机：`concept_code`, `concept_name`, `launch_date`, `end_date`, `status` (`LAUNCH`/`SUSTAINED`/`DIVERGENCE`/`ENDED`), `duration_days`, `sustained_3d`, `launch_score`, `has_launch_resonance`, `peak_zt_count`, `peak_max_height`, `divergence_dates_json` | 30 天活跃窗口增量合并保留完整历史 |
| `dragon_candidates` | `PK (wave_id, trade_date, code)` | `src/theme_engine.py` | 波段 Top-3 剪枝核心龙头评分：`concept_code`, `concept_name`, `name`, `wave_day_num`, `cum_ret_since_launch`, `gain_rank_in_theme`, `lianban_count`, `is_divergence_day`, `daily_initiative_score`, `intraday_5m_score`, `total_dragon_score`, `evidence_tags`, `close_above_vwap`, `above_vwap_ratio`, `intraday_div_to_zt`, `first_mover_rank` | 展示时按「主线 × 龙头」平铺不裁剪 |
| `bars_5m` | `PK (trade_date, bar_time, code)` | `src/theme_engine.py` (`sync_pruned_5m_bars`) | 仅分歧日剪枝核心标的 5 分钟 K 线：`open`, `high`, `low`, `close`, `volume`, `amount` | 仅拉取剪枝分歧日，严控库体积 |
| `stock_f10_checkpoint` | `PK (code)` | `src/concept_sync.py` (`upsert_f10_stock_concepts`) | 个股 F10 打标缓存检查点：`tag_count`, `updated_at` | 避免重复抓取已打标股票 |
| `index_daily_bars` | `PK (trade_date, index_code)` | `src/anomaly_monitor.py` (`sync_benchmark_indices`) | 4 条交易所监管基准指数收盘价：`sh000002`, `sz399107`, `sz399102`, `sh000688` + `close`, `pct_chg` | 腾讯主源、新浪兜底。额外取窗前 21 个自然日作前收参考，只写请求范围。按本地日线、指数及源端可见日期的并集核对相邻交易日。源截断时仅首行同价且无已知无效前收可保留原有限涨跌幅，改价缺前收或中间断档留空。 |
| `recent_qfq_bars` | `PK (trade_date, code)` | `src/anomaly_monitor.py` (`sync_anomaly_candidates_qfq`) | 近 45 日高涨幅/连板候选股前复权收盘价：`trade_date`, `code`, `close` | 保障 15:35 盘后严重异动 0.00% 误差 |
| `schema_migrations` | `PK (version)` | `src/migrations.py` (`run_duckdb_migrations`) | DuckDB Schema 版本留痕：`version`, `name`, `applied_at`, `notes` | 配合 `ensure_duckdb_columns()` 实现 Class A 幂等加列升级，零丢失存量日线与 `CUSTOM_*` 题材 |

### 2.1 双库 Schema 演进兼容性分级红线（强制执行）
- **Class A（安全增量 · 默认唯一允许）**：新增表 (`CREATE TABLE IF NOT EXISTS`)、新增带默认值/可空列 (`ALTER TABLE ... ADD COLUMN`)、新增索引、扩展 JSON 键（`extra_json`）。老库零成本原地升级，100% 向前/向后兼容。
- **Class B（衍生分析表重算）**：调整 `hist_market_daily`、`hist_industry_daily`、`concept_daily`、`theme_waves`、`dragon_candidates` 等可重算表的口径或字段，严禁触碰原始行情表与用户个人资产表。
- **Class C（破坏性变更 · 默认禁止）**：修改主键、删除已有列或改变字段单位。必须在 `DECISIONS.md` 登记 ADR 并经人工确认，升级前强制备份并提供幂等数据搬迁脚本。

---

## 3. 本地结构化文件契约（均被 `.gitignore` 忽略）

### 3.1 `config.local.toml`（模板见 `config.local.example.toml`）
- `[paths]`：`repo_root`、`venv_python`、`system_python`、`data_dir`、`market_db`、`history_db`、`log_dir`（默认 `<data_dir>/logs`）、`forbidden_legacy_paths`
- `[network]`：`bypass_proxy`（bool，默认 `true`）、`git_push_proxy`
- `[git]`：`safe_directory`、`remote_name`、`default_branch`
- `[notifications]`：`webhook_url`（日志与终端诊断必须脱敏）

### 3.2 结构化任务日志 `<log_dir>/sync_jobs_YYYYMM.jsonl`（`schema_version: 1`）
每条完成/失败任务追加一行 UTF-8 JSON，键结构与 `JobLogRecord.to_dict()` 一一对应：
```json
{
  "schema_version": 1,
  "job_id": "a1b2c3d4e5",
  "job_type": "pipeline | stage4 | single_stock_kline | custom_theme | maintenance",
  "trigger_source": "sidebar_quick_sync | sync_center_* | readiness_* | top_gap_backfill | kline_viewer | custom_themes | cli",
  "title": "⚡ 每日盘后快同步",
  "status": "completed | failed",
  "started_at": "YYYY-MM-DD HH:MM:SS",
  "finished_at": "YYYY-MM-DD HH:MM:SS",
  "elapsed_sec": 12.4,
  "params": {},
  "steps": [{"stage": "...", "ok": true, "summary": "...", "warnings": [], "metrics": {}, "elapsed_sec": 1.2}],
  "updates_summary": "盘后库最新日 20261209→20261210 | 历史日线条数 +5,120",
  "db_delta": {
    "changes": {"metric_key": {"label": "...", "before": 0, "after": 1, "delta": 1}},
    "updated_entities": {"synced_dates": [], "updated_codes": [], "updated_tables": []},
    "step_metrics": {}
  },
  "logs": ["[15:36:01] ..."],
  "warnings": [],
  "errors": [],
  "extra": {}
}
```
> 扩展约定：新增非破坏性字段时优先放入 `extra` 或以带默认值的可选字段加入并保持 `schema_version = 1`；若发生破坏性结构变更，必须递增 `LOG_SCHEMA_VERSION` 并提供 `JobLogRecord.from_dict()` 向后兼容解析。

<a id="review-report"></a>
### 3.3 会话生成的本地 AI 复盘报告 `<data_dir>/review_reports/YYYYMMDD.json`

每个复盘日一份。会话按用户要求在本机写入，页面只读。根目录沿用 `load_local_config().data_dir`，使用本机普通目录和文件，不支持 UNC、报告目录或文件链接。无需建表、注册任务或配置模型。仅[模板](review_report.template.json)与[合成示例](review_report.example.json)入库。

文件为 UTF-8（可带 BOM），含 BOM 最多 64 KiB。根对象仅含下列七个键，禁止重复键。五段正文均为去除首尾空白后非空的纯文本字符串，不能含 NUL 或孤立的代理码位，可用 JSON 的 `\n` 分行。请在资料缺失时直接说明缺项，避免将未知写成零。

| 字段 | v1 约定 |
| --- | --- |
| `schema_version` | 整数 `1` |
| `trade_date` | 八位 ASCII 数字字符串，必须是有效日历日，与文件名和所选复盘日相同 |
| `market` | 市场整体，注明样本与时点 |
| `relay` | 短线接力，分清观察与推断 |
| `themes` | 题材龙头，区分高度和带动性证据 |
| `trades` | 个人交易复盘，标明可核对的成交和缺项 |
| `outlook` | 次日思考。若有空仓、买入或卖出计划，逐项记录事前理由和可观察的失效条件 |

只校验结构与日期，不自动判断内容、交易信号或计划成败。正文仅以纯文本呈现，不解析链接、图片或 HTML，不进入简报、剪贴板按钮、笔记、日志或推送。

<a id="review-draft"></a>
#### 3.3.0 本地盘后草稿 `<data_dir>/review_reports/YYYYMMDD.draft.json`

草稿由用户在页面上按指定交易日手动触发生成，和已确认报告、逐题讨论文件及 `daily_summary.notes` 分开保存。重复运行使用输入指纹去重，不覆盖同日 `.json` 报告或个人笔记。根对象固定含 `schema_version`、`trade_date`、`source_revision`、`generated_at`、`sections`、`warnings` 和 `intraday`。`sections` 固定为市场整体、短线接力、题材龙头、个人交易复盘和次日思考五段纯文本。

草稿 v1 仅在北京时间收盘后按选定日期生成。对照当日涨停池、昨日连板样本、按日归因和可核的分时，按成交日只读查询配置的成交库。迟到成交或归因纠正会刷新输入指纹。缺成交时待核，不推断零交易。生成和刷新不联网。只替换可读的同日独立草稿。写入采用同目录唯一临时文件、替换前校验与替换后回读，格式损坏、版本冲突或写入失败时提示。

`intraday` 包含 `limit=10`、按高度、封单和代码排序的前十 `requested_codes`、全部已核缓存 `cached_codes`、前十缺项 `missing_codes` 和其余缺项 `overflow_codes`。可选 `evidence` 按代码记录首次最高价所在分钟、最高价、收盘和全天均价，须通过[分时校验](#review-intraday)。候选排序与实际请求额度分开。

实现类型 `ReviewDraft` 和 `DraftWriteResult` 仅承载本地读取与写入回执，不改变交易数据表。

<a id="review-discussion"></a>
#### 3.3.1 逐题讨论 `<data_dir>/review_reports/YYYYMMDD.discussion.json`

原稿继续使用 §3.3 的七个字段。讨论单独保存，允许只有原稿。讨论文件为不带 BOM 的 UTF-8 JSON，最多 256 KiB。两种文件都限本机普通文件，拒绝重解析点、多重硬链接和重复字段。以下各层字段固定，正文为非空纯文本，允许明确留空的分歧。文字不得含 NUL 或无效 Unicode。

- 顶层 `schema_version` 为整数 1，`trade_date` 同原稿，`draft` 为原稿原始字节的 SHA-256 小写十六进制，`events` 为按保存顺序排列的非空数组。任一条不合法就隐藏整份讨论。原稿或日期不匹配时禁止移植纪要。
- 每条记录含 `thread` 和 `change`。前者取自保存会话的 `CODEX_THREAD_ID`，仅保留小写十六进制 8-4-4-4-12 格式，否则写空串。后者是下表的单项动作。题目沿用最近一次有会话标识的该题纪要或建题会话，追加时缺标识回退到起草会话。只在本机生成固定格式的会话链接，不拼接问题或正文。
- 题目含 `id`（当日唯一的 1–36 位 ASCII 字母、数字、下划线或短横线）、`section`（§3.3 五个正文键之一）、`priority`（正整数，越小越优先，同级按加入顺序）和 `title`。每题还保留 `disposition` 与 `disposition_reason`，前者可为 `resolved`、`deferred`、`skipped` 或 `duplicate`，后者说明临时题的去处。允许同章多题、重名和零题。定位使用日期、原稿指纹、章节与题号，顺序和题名只用于展示。

| `change.op` | 除 `op` 外的字段 | 效果 |
| --- | --- | --- |
| `start` | `source, questions` | 只允许第一条，保存起草时按重要程度整理的题目数组，可为空。 |
| `add` | `question` | 追加用户的临时题，使用新题号。 |
| `priority` | `id, priority` | 只调整顺序，已有纪要保留。 |
| `focus` | `id` | 设置当前题，`id` 可为 `null`。最多保留一个当前题，只能指向仍需处理的题。 |
| `minute` | `id, section, summary, disagreement, pending` | 章节须匹配。逐题追加结论和证据、分歧（可用空串）、证据待核布尔值。拒绝同题连续相同纪要。首条即为已讨论，每条记录保存当时的判断，历史全部保留。 |
| `source` | `source` | 成交资料退回未核对或仅截图时，已讨论的交易题恢复待核，其他章节不变。恢复已核账来源不能解除待核，须逐题补核并追加新纪要。 |
| `resolve` | `id, status, reason` | 为题目登记明确去处。临时题必须有去处，`status` 使用 `resolved`、`deferred`、`skipped` 或 `duplicate`，`reason` 保留依据。完成当前题时清除当前题。 |
| `stage_end` | `omissions, next, can_switch` | 校验收尾时的未归位题、下一步和是否适合换会话。只有 `omissions` 为空且 `can_switch=true` 才显示可换会话。 |
| `confirm` | `target, decision` | 仅在用户明确确认后单独记录 `report` 定稿、`principles` 修改原则或 `plan` 采纳预案中的一项及适用范围。不会改写原稿、原则文件或个人笔记。 |

成交资料 `source` 分为 `unverified`（未核对）、`screenshot`（仅截图线索）、`checked`（已核对报告列明的范围）。前两种允许继续复盘行情，`trades` 纪要必须待核。缺记录不能认定零成交，委托不能认定成交，成交时间无法证明决策时点。已有资料的可用范围由复盘会话据实标明。

获授权的[复盘父会话](../.agents/skills/relay-discussion/SKILL.md)用 `python -B -m scripts.review_discussion --date YYYYMMDD` 读取，按题接续时加 `--question=ID --draft SHA256` 并核对章节。用等号连接以兼容短横线开头的题号。输出含 `trade_date, draft, revision, status, source, questions, decisions, current, next, omissions, stage_end`。题目附 `thread`、历史 `minutes` 数组、当前 `pending`（未讨论为 null，之后由纪要和来源变化共同决定）以及临时题去处。首次保存用原稿指纹作为 `revision`，以后用当前讨论文件原始字节的 SHA-256。回执含私人内容，只在本地核对。

每题收束即用 `--expect REVISION` 从 UTF-8 标准输入提交一个动作，只有 `confirm` 必须且可以同时传 `--by-user`。命令从主工作树进行路径及角色范围预检，共用本机协作短锁，在同目录写临时文件并刷新，复查版本后原子替换并回读。退出码 0 且回读符合预期才算成功。失败时返回非零和简短错误码，先重读，核对版本、是否已写和内容冲突，不能盲目重试。授权和用户决定由父会话核实，命令行标识不提供身份认证。

<a id="review-intraday"></a>
### 3.4 盘后个股分时 `<data_dir>/review_intraday/YYYYMMDD/六位代码.json`

- 在仓库根目录用项目 Python 运行 `-m src.review_intraday --date YYYYMMDD --codes 代码 [代码 ...] [--sync] [--approve-extra 代码 ...] [--at HH:MM[:SS]] [--last N]`。仅沪深 A 股收盘后复盘，按北京时间。默认离线，显式 `--sync` 只顺序补缺。先单连接只读核对同日 `daily_bars`，要求交易状态正常，量与开高低收均为有限正数。无法核对时不写。联网时释放库锁。下载尝试按次记录维护日志，仅记日期、汇总计数和错误类别。
- 草稿页显式点击后调用 `sync_review_code(date, code, approved=False)`，和 CLI 共用缓存、日志与额度。按目标日累计前 10 个不同的联网请求代码，首次请求前独占创建 `<data_dir>/review_intraday/YYYYMMDD.slot-00` 到 `.slot-09` 的六位 ASCII 代码文件，跨进程有效。请求失败保留占位，同股重试不重复占用，完整缓存和无有效日线不占用。损坏的占位返回 `quota_unavailable`。超额返回 `approval_required`，仅在页面逐只批准或 CLI 显式传入本批获准的 `--approve-extra` 代码后发起对应请求。不给后续请求自动授权。
- UTF-8 JSON v1 含 `schema_version=1`、`source="sina_1m"`、`trade_date`、`code`、`bars`。每条为 `[HH:MM, open, high, low, close, volume, amount]`，未复权价格与该分钟成交额用元，成交量用股。只保存指定股日，按时间升序。新浪常规样本含 09:31–11:30、13:01–14:57 和 15:00 共 238 点，开盘成交合入首条，收盘竞价合入末条。缺项、重复、日线开高低收不符或请求失败均保留原文件。独立于龙头雷达的 `bars_5m`。
- **整批检查**　参数错误退出 2。`--sync` 目标命中禁止回写目录，或已有日线库查询失败时退出 1。以上情况标准输出为空，原因写入标准错误，不请求行情、不写缓存。日线库文件不存在时仍进入逐股处理。
- **逐股输出**　按输入首次出现顺序去重，标准输出每个代码一行 JSON，含 `code, trade_date, status`。缺库或缺有效日线返回 `no_daily`。成功为 `cached` 或 `synced`，`bars` 返回截至指定时刻已结束的末 N 条（默认 1 条，默认截止 15:00），各条含 `time, open, high, low, close, volume, amount, vwap`。均价为当日截至该条的累计成交额除以累计成交股数，零量时为 null。首条之前返回空数组。无未来分钟、无秒内先后推断。
- **整次退出码**　全部成功退出 0。任一股票失败或维护日志写入失败退出 1，保留逐股输出与已保存的缓存。日志失败另报标准错误。逐股判断使用 `status`，仅非空成功行可用于核对分时。

<a id="review-screenshot"></a>
### 3.4.1 会话内截图证据整理

`src.screenshot_review.analyze_screenshot_evidence` 接收当前会话已识别的逐行字段，只返回 `ScreenshotReview` 和 `ScreenshotEvent`。它按显式交易日分组，分别保留委托、成交、撤单、委托量、成交量、事件时间和显式决策时间。跨日不按筛选截止日归并，缺少或模糊字段标记待核。相同事实的重复截图合并来源引用并标记重复，一委托多笔成交保留多行，撤单不计为成交，部分成交不补齐剩余数量。空输入只说明没有证据，不能推断零成交。 行或截图类型带有历史标记时必须按行核实日期。按记录类型优先使用对应时间与价格，分笔成交编号参与重复判定。

该能力不保存图片或 OCR 原文，不创建上传页，不写入 `trade_executions`、`trade_round_trips` 或其他正式流水。`format_screenshot_timeline` 仅生成当前会话可复制的讨论材料，后续账本核对仍须走既有授权流程。实现类型 `ScreenshotReview` 和 `ScreenshotEvent` 为只读内存结构。

---

<a id="agent-coordination"></a>
### 3.5 本机工程协作 `.agent-local/`

[协作命令](../scripts/agent_coordination.py)仅用于原始主工作树。JSON 文件用 UTF-8，会话用线程标识的 SHA-256 摘要，时间用 UTC。文件整体忽略，独立于应用双库和业务日志。登记仍用 v1，需求与回执新增 v2。

终端 JSON 对非 ASCII 字符转义，解析后恢复原文。配置缺失沿用默认值，已存在却无法加载时仅保留 `status`、`inbox` 和 `roles` 诊断，拒绝预检和写入。

- `state.json` 保存 `owner, task, branch, head, paths, updated, nonce, action`。空闲时 owner、task 为空，paths 为空数组。revision 为原始文件 SHA-256，未初始化为 `empty`。切换前保留旧文件为 `history-<revision>.bak`。损坏时只读报告摘要，不视为空闲。
- `<id>.request.json` 原文不可变。v1 含 `id, role, summary, created`，id 为 32 位小写十六进制。v2 增加 `proposer, kind, priority, blocking, steps, expected, criteria`。来源、提议值与后续评审结果分开。短格式可先留空，评审必须补齐类型、优先级、阻塞、预期、验收标准和目标版本。
- `<id>.receipt.json` v1 的 `id, status, note, updated, owner` 仍可读，标记历史来源，旧 done 不补造用户验收，旧 active 和 deferred 重新评审后再开发。读取不迁移。v2 含 `id, request_hash, legacy, events`，保留旧回执和顺序历史。每个事件记录 `status, role, actor, note, updated, by_user`，评审附 `plan`，重复项附 `duplicate_of`。读取时校验原文摘要和流转规则。无回执为 pending。损坏条目单列，不覆盖或隐藏其他需求。
- `status / inbox / check / audit` 只读。`claim / plan / release / takeover / reset / request / triage / confirm / duplicate / verdict / reply` 仅写本机协作文件。固定 `write.lock` 短时非阻塞系统锁内重读，原子替换单个文件。需求更新核对 `ticket`（原文与当前回执摘要合成的 SHA-256），工程操作另核对登记 revision、会话、分支和 HEAD。命令返回 JSON，成功退出 0，拒绝或不可用退出 1，参数错误退出 2。详见[协作约定](AI_COLLABORATION.md)和[需求流程](REQUESTS.md)。
- `sequence-status` 对活动序列继续校验当前登记 revision、owner、branch、HEAD 和工作范围。活动绑定失效时只返回错误，不能自动换绑。`sequence-rebind --expect REVISION --by-user` 是显式恢复动作，只允许当前登记主写在没有 `reserved` 投递时执行，保留原有顺序、游标、授权、投递记录及投递时的历史 revision/thread 后刷新绑定。已完成但登记已变化的旧序列返回 `bound=false, completed=true, stale=true` 和只读诊断，不阻塞新流程。`sequence-start --expect REVISION --by-user --order ID...` 只接受用户已经逐项确认的显式顺序，要求首项 active、其余项 ready，先把已完成旧序列归档为 `inbox-sequence.json.archive-<sha16>.json`，再创建新绑定。命令不自动续接、补发或改变需求回执。
- `inbox` 返回 items 和 damaged。每项提供原文、当前 plan、receipt、ticket，重复项含主单当前结果。按 ID 查询附 history 和 legacy。`--brief` 只读摘要，`--open` 排除已关闭及已归并项。缺原文的孤立回执列入 damaged，不自动重建。PM 可用 `verdict` 记录用户验收或退回，主写据此关闭或返工。用户当面向主写验收时可直接留证关闭。

#### 3.5.1 原主写一次只读查收试发

[独立命令](INBOX_NOTIFICATION.md) `python -B -m scripts.inbox_trial` 只在原主工作树运行，复用本机配置、禁写路径、Git 排除检查、协作短锁及原子替换。两份记录均为本机私有 UTF-8 JSON v1。时间为 UTC，摘要为 SHA-256。本试验不改变需求或登记的结构与状态机。

- `bind --expect REVISION --id ID --ticket TICKET --by-user` 仅由获授权的登记主写运行。新建 `inbox-trial.json`，字段为 `version, trial, thread, product, request, ticket, revision, root, cli, message, created`。试验编号为随机 32 位十六进制。目标 UUID 只在本机绑定文件中保存，用其摘要核对 owner。产品提案者、工作树根目录、CLI 路径及固定提示用摘要比对。分支和 HEAD 须与原登记一致。已有绑定或尝试记录时禁止重建。
- `send --trial TRIAL --idle-confirmed` 仅由原产品提案者确认空闲后执行。锁内预留 `inbox-trial-attempt.json`（`version, binding, outcome, updated`），绑定摘要覆盖整份绑定。释放锁后复核身份、提案和登记，再调用本机 CLI。预留即消耗。即使中断、超时或恢复失败也没有自动重发。发送结果为 `queued / queued_resume_failed / failed / unknown / cancelled`。只有明确识别入队且无警告时发送命令返回 0，仍须独立核实接收。
- `status` 只读返回 `trial, outcome, consumed`，含未用 `armed` 和已预留 `reserved`。原主写收到提示后运行 `receive`，只读重核登记和提案、查开放摘要，另返回 `identity_and_checkout_match, open_count, damaged_count, checked`。不写收件回执。命令不输出目标、原文、路径或异常详情。协作身份与人工空闲确认沿用项目的信任边界，不能防止本机用户绕过命令或在最后一次检查后改变状态。
- 解析入队结果时检查两个输出流，只有目标匹配且仅有一行已知成功信息时才判为 `queued`。结果写回遇到锁竞争且确认仍为 `reserved` 时，发送端退出 1，另附本次观察到的 `transport`。不得根据退出码重新投递。

<a id="inbox-events"></a>
#### 3.5.2 单一试点需求事件

`python -B -m scripts.inbox_events` 仅在主工作树使用。与一次只读试发相互独立。以下记录使用私有协作目录、版本 1、UTF-8 JSON、SHA-256 与 UTC 时间，沿用配置、Git 排除、禁写路径、短锁和原子替换。无轮询进程。完整的[操作与验收步骤](INBOX_NOTIFICATION.md)包括人工恢复。

- `arm --controller ID --ticket ACTIVE_TICKET --pilot ID --proposal PROPOSED_TICKET --expect REVISION --by-user` 由已获用户直接授权的登记主写在试点确认前运行。要求原 PM 的机制单和试点互相关联且目标一致，前者为当前主写的 `active`，后者为原 PM 的 `proposed`。已有绑定或尝试记录时拒绝覆盖。
- `inbox-events.json` 保存 `version, thread, product, revision, controller, controller_ticket, pilot, proposal, prefix, root, notice, cli, created`。目标线程标识只在本机保存。原 PM 身份、工作树根目录、固定提示和 CLI 路径使用摘要。登记版本绑定主写、分支和 HEAD。用 `prefix` 指明绑定前的事件数，从历史前缀复算原提案票据。仅接受该前缀之后依次发生的 `ready → active → verify → accepted → done` 或上述序列的前段。核对每步操作者，重新评审、退回、改期、换主写或更换登记均停止自动接续。
- 产品端 `confirm / verdict` 成功保存并释放协作锁后，针对该试点检查当前票据和原 PM。锁内分别预留 `inbox-events-ready.json` 或 `inbox-events-accepted.json`，含 `version, binding, stage, ticket, outcome, updated`。再次核对当前状态后在锁外给原主写排入固定查收提示，无正文和票据。每阶段最多尝试一次，沿用 §3.5.1 的结果分类。写命令可附 `notice`（含 `already_reserved / check_required`），故障不回滚需求回执。写回失败保留预留，投递前中断时按当前业务回执人工核对。
- `status` 只读返回 `controller, pilot, stage, registration_match, caller, transport_match, can_trigger, delivery`。只有原主写或原产品会话可核对，`can_trigger` 表示仍在绑定的待确认状态、CLI 路径匹配且未预留。两个阶段的 `delivery` 为独立结果，缺少记录为 null。发送工具不可用时可继续核对之前的回执。
- `receive --expect REVISION --pilot ID --ticket CURRENT_TICKET --stage ready|accepted [--manual]` 仅限原主写。在短锁内重核绑定和当前票据，用原有研发回执流转作为唯一领取记录。成功时返回 `id, ticket, status, action, manual`。只有从 `ready` 转 `active` 时返回 `start`，从 `accepted` 转 `done` 只返回 `closed`。人工接续须显式记录，不能绕过身份、授权和状态检查。执行期间由父会话按用户授权核实实际范围。只读查收、入队结果、文件状态均不能代替用户授权或验收。

<a id="harness-controller"></a>
#### 3.5.3 单会话工程控制器

`python -B -m scripts.harness_orchestrator` 由当前会话调度。校验在本机执行，进度与回执写入私有协作目录。任务、消息与进程状态描述这次单会话执行，不能据此声称已唤醒其他会话或已通过独立复核。详见[执行顺序](REQUESTS.md#single-session)。

- `overview` 只读检查主写登记、开放与损坏记录、旧序列、工作区和当前绑定。输出 revision、ownerMatch、next，检查通过后带 open、damagedCount、candidate、changedCount 等。开放单只含编号、阶段和票据。单一待开发项建议 start，多项提示 choose_order，空队列 idle。已有未完成序列先按原流程处理，已结束的旧登记不拦截新任务。`status [--id ID]` 保留单条详细运行状态。
- `overview --brief` 复用一次只读主工作树检查，核对登记与分支基线。返回 `audited=false`，以 openCount 代替清单，省略候选和文件审计。送验后提示 `inspect_candidate`。此结果不授予写入或关单权限。
- `begin / start / preview / validate / verify / rework / finish` 每次携带 id、ticket、expect。使用非阻塞的 `harness.lock` 串行处理控制器操作，保留原有写锁、版本校验和 runtime CAS。批量检查公开路径时只调用一次 Git 忽略规则查询，逐路径的类型、禁写与权限检查保留。
- `begin --paths FILE...` 只接收当前主写和指定 ready 票据。检查绑定、未结单和序列，先按旧登记审计工作区。合并显式路径、已核对的已有改动及工程交接，更新登记，再执行首批写前检查和领取。成功返回 revision、ticket、requestId、requestStage、firstBatchChecked、result、next。中断后先重查登记和概览，按当前版本用 `start` 补齐。工作树和前置复核模式在更新登记之前就保存 reserved 绑定与 pendingPlan，保留必需的 teamRequired、reviewFirst 标记及原始清单和分支基线。恢复时若登记尚未写入，先补原登记。若已经登记，须逐项匹配任务、文件、分支和 HEAD，不重复登记。保存 opening 后移除 pendingPlan。若在推进运行状态时中断，接续必须匹配 opening 摘要与已经确定的登记版本。恢复成功返回实际 revision。不能认领主写、跳过用户确认或扩大到未经审计的已有改动。
- 私有 `harness-controller.json` v1 保存 version、requestId、ticket、phase、mode、taskId、dispatchId、messageId、threadId、owner、created、updated 和可选返工说明 rework 与原运行编号 previousTaskId。阶段为 reserved、active、verify、done。先保存 reserved 再推进 runtime 和回执。返工仅从 verify 或 returned 开始，以该轮票据派生新的运行编号，旧送验记录保留。返工的 active 回执成功后才建立新运行记录。预留期间收到用户通过时沿用原候选关单，收到退回则仅接续一次返工。送验时 dispatch 为 completed、process 为 exited。关闭以实际 done 回执为准，随后将 runtime 请求经 accepted 同步到 done，最后更新绑定。写入中断可按当前票据恢复。送验记录落盘后若先收到用户决定，按历史票据逐步核对并补齐缺少的状态。
- `impact` 按当前 id、ticket、expect 读取 active 或 verify 候选，返回 candidate、scope、paths 和可选 baseCandidate。`begin` 在绑定内保存 opening 清单和 openingCandidate，记录更新后的登记版本、当前运行标识、暂存索引和文件摘要。正式送验时同一格式清单写入私有 `validation-<runId>/manifest.json`。返工按上轮 verify 回执中的摘要与运行编号核对。比较开工时（opening）或上轮送验（previous_verify）以来的变化，含恢复原状的路径。暂存索引变化、旧版或缺证回到 workspace。若可对照清单的登记版本已改变，返回 requiresHistoryReview=true 并强制预检全量，需核对提交历史和差异。active 时另返送验 plan，实际送验会重算。
- `preview [--focus FILE...] [--jobs 1..4]` 仅限绑定的 active 票据。focus 只能选本次变动路径，允许局部预检。可信基线未变化时返回 unchanged、suite=none。正常返回 previewed、risk、reason、suite（targeted 或 full）、tests、passed、runId、elapsedMs。完整回归可分片。执行后重新核对候选、公开摘要与票据。submitted 始终为 false。预检日志与身份回执保存在本机 `preview-<runId>`。
- `preview --for-review` 要求工作树已集成，从预检的同一次审计返回 candidate、changedCount、scope、paths 与适用的 baseCandidate、requiresHistoryReview。focus 只限定测试，不删减复核路径。有实际预检证据时产生 `review_ready` 事件，next 为 independent_review，需求保持 active。unchanged 不提示复核。
- 需求 v2 回执沿用原格式。工程主写在用户明确决定的 ready 事件上可加 `delegate_review=true`。重新提案、暂缓、用户退回或送验时指定 manual 均取消当轮委托。旧事件默认没有委托。控制器 verify 事件写入 candidate，可附 `manual=true`。候选摘要包含登记版本、运行编号、Git 暂存差异和已审计路径的实际文件模式与内容摘要，删除单独标记。
- `validate [--note TEXT] [--manual] [--jobs 1..4] [--full | --release]` 仅接受绑定的 active 票据。正式检查包括编译、涉及前端时的离线构建、配置加载、`git diff --check HEAD`、所需 pytest 及送验。测试限时 30 分钟，通过数必须为正，无错误、警告或跳过。前后核对候选、公开摘要与环境。只有 pytest 可复用。
- `plan={risk,suite,reason,tests,frontend}`。L0 至 L2 使用 targeted 和排序去重的测试相对路径，L3 使用 full 和空列表。reason 表示本地决策原因，frontend 表示正式检查还需要构建。Python 反查公开源码中静态 import、相对导入、函数内引用、可定位的动态导入及同名测试，包含测试对测试的引用。另补 README、协作约定和前端路由文件的直接读取测试。每项须有覆盖，跨模块补契约测试。无法解析、原文件删除、缺测试、无可靠基线、核心模块、直接写库和集成工作树等走全量。完整范围见[分级表](REQUESTS.md#test-scope)。
- `begin` 可在 opening 中记录 `approvedEnvironment`。只有最近 verified 的正式运行与已关单 verify 回执一致、HEAD、完整文件清单、索引、公开源码和环境摘要相符才允许按开工差异选测。未匹配时纳入整个工作区改动。返工也核对恢复原状的文件。
- 唯一私有缓存 `harness-test-cache.json` v1 仅存 proof 摘要或 null。摘要绑定预检回执、完整计划、策略版本、解释器、包版本及位置、测试环境、本机配置摘要和逐文件通过日志。测试进程剔除命令标识，环境摘要仅归一化临时目录及本地应用目录中的沙箱随机编号，保留其余路径。仅同一任务同票据同版、选测清单相同且每个文件有通过记录才可复用。新预检前清空，送验前一次消费。缺证或不匹配时重测。发布、全量、工作树集成不复用。日志与私有环境不进入公开资料。
- verify 事件的 `validation` 保留 `runId,candidate,passed,elapsedMs`，新增 `plan,reusedFrom,verifiedState`，后两者为预检运行编号或 null、可验证的工作区状态摘要或 null。兼读旧四字段证据并保留旧摘要格式。新关单摘要分列风险、选测或全量及复用运行号。复核证据、候选、票据仍分别核对。
- `validate --finish` 要求提供 preview-run、candidate、reviewer、review-result=passed 和 evidence。沿用同一次控制器锁，在正式检查通过并写入 verify 后用其新票据调用 finish，保留独立审查和最终候选复核。成功只发布 closed 终态，返回 done 票据和本次计划、复用来源和统计。elapsedMs、stageMs 对应 validate，不含关单。亲验或已退回时，即使首次送验未启用前置复核，本次组合命令也只停在 verify，返回 user_verdict。中断时进度不能代替回执，查核最新票据后只补缺失步骤。
- `progress [--id ID]` 仅报告最近一次校验。私有 `harness-validation.json` v1 原子保存 requestId、runId、candidate、stage、status、passed、elapsedMs 和 stageMs，新记录另含 plan、reusedFrom。阶段为 compile、config、diff、pytest、verify，进度在阶段切换和结束时写入，最终耗时含送验。状态为 running、failed 或 verified。无匹配返回 unknown，每轮使用自己的运行锁，查询者只读探测。锁已释放但记录仍在运行时显示 interrupted，探测期间记录发生变化提示 reread。文件操作异常只返回简要提示，避免回显本机路径。进度不参与授权。失败先核对原单及当前票据，已写入的 verify 只补后续步骤。本次执行的日志保存在本机验证目录。复用时按原预检编号查日志。
- `event --id ID --expect REVISION [--after EVENT_ID] [--wait SECONDS]` 读取最近一次本地结果。preview、validate、首次 verify 与关单返回事件标识及 completed、decision 或故障提示。私有 `<id>.signal.json` v1 只存 requestId、eventId、revision、ticket 和 outcome。写信号前在短锁内复查主写、登记及票据，进度与清单保存前也检查登记和主写。信号落盘失败不回滚回执。预检和校验执行失败时命令仍以非零退出，尽力留下 failed。读取时复核票据、阶段和委托，冲突返回 stale。已读或无记录默认返回 none，可等待 0 至 1800 秒，期限到返回 timeout。等待时本机每半秒只读信号文件，不持控制器锁，不调用模型。信号仅提示接续，不触发写入、外发或跨会话唤醒。
- 受托 `finish` 核对 verify 票据、候选和运行状态，重新审计工作区。成功时 done 记录 `by_user=false` 及 `review={candidate,reviewer,evidence,tests,review_result,test_result}`。两个结果字段均要求 passed，缺失或失败无法关单，历史重放同样校验。存在 validation 时从回执生成测试证据，禁止冲突覆盖。旧版 verify 仍需主写提供测试证据。复核者身份与结论由主写据实记录。无委托时保留用户验收路径。已 accepted 时可直接 finish。重复处理 done 只核对或补齐运行记录，不重复写验收，不自动发送消息或提交代码。

<a id="harness-team"></a>
#### 3.5.4 单会话调度的工作树开发试点

- 自动检查沿用相同的票据和登记。open 返回 round、returnFile、autoCheckAvailable。watch 校验当前轮次，有界等待 0 到 1800 秒，等待期不占控制器锁。各工作树交回文件绑定轮次、任务和全部分配文件的字节摘要。触发前在锁内复查当前状态，并持久记录已消费。handoff 的 waitMs、detectedMs 和 preflightMs 分别记录等待、最后一份交回到检测、检测到测试启动的时间。文件摘要仅用于检测漂移。自动检查不集成、不验收。
- 委托单可启用 review-first。预检回执绑定任务、登记、票据、候选、全部公开文件摘要、运行号和通过数。正式验证前匹配预检回执及主写提供的独立复核通过记录，返工沿用前置要求。关单再次匹配实际候选、复核人和证据。审批事实仍由主写核对，亲验不受替代。 `preview --refresh` 可为无新增差异的当前候选重跑预检。人工退回或改亲验后仍可补审送验，不能恢复委托关单。
- 全量分片为同一份公开源码的独立副本，各自收集完整测试列表。已知慢模块按相对开销调度，独立的工作树测试可按函数拆开，新增模块自动纳入。每份收集顺序一致，分配集合与实际通过节点逐项核对。漏测、重复、跳过、警告、超时或任一分片失败均不送验。只有主进程可登记全量结果。

`python -B -m scripts.harness_team <操作> --id ID --expect REVISION --ticket TICKET` 只供原主写使用。prepare 使用 ready 票据，其余操作使用绑定的 active 票据，沿用控制器锁。父会话核对真实用户授权并分配普通开发 worker，程序不调用模型、不自动派单。全部操作限制在同一需求内。工作树只隔离文件，系统权限由客户端负责。

- **prepare** 使用 plan 的任务数组、tier、by-user 和 interfaces-ready，可附 review-first 和主写专属 paths。先检查授权、文件重叠和依赖图，再用合并路径执行 begin、plan、open。返回开工回执字段与首轮分配，next 为 assign_workers。绑定写入 teamRequired，计划缺失时 status 返回 unplanned，禁止送验。此时核对已领取的回执后补 plan。
- **plan** 从标准输入接收 JSON 数组，每项含 id、paths 和可选 needs。编号为小写字母开头的短标识，依赖引用同一清单。文件必须为登记内精确路径，不能重叠、跨目录别名、指向私有路径或形成环。`--tier small` 返回 solo，module 返回 solo_review。parallel 和 architecture 先给出 agree_interfaces，用户已授权、接口与集成次序明确后加 `--by-user --interfaces-ready` 才能排队。未获授权不进入工作树流程。维持用户指定的独立复核要求。
- **open** 从依赖已集成的任务中按拓扑顺序选取最多两个，返回 assignments，含任务编号、相对目录、隔离分支与精确文件。使用私有 `.agent-local/wt-<批次>` 下的本地 Git 数据库，从主库本机 HEAD 读取一层提交，不设置远程。同一批工作树的分支为 `harness/<批次>/<任务>`，叠加同一份已审计公开工作区快照。下一批开工前比对上批集成后的文件及暂存索引摘要，有变化则停止。主仓库分支、索引和 worktree 列表保持不变。私有配置、数据库、交接与凭据不分配给开发者。
- 创建目录前保存 opening 和轮次，创建完成并重验后才发出分配。中断时 open 复核同一轮完整快照，拒绝覆盖缺损的目录。工作树含独立交回脚本且整个计划各轮均未分配该脚本及其大小写别名时附 returnArgs，按顺序为 `-I`、`-B`、`scripts/harness_return.py`、round、任务 id 和有序 paths。仅在分配的工作树根执行，独占创建 `.harness-return`。交回文件始终不参与集成。
- **check** 等所有 worker 停笔并由主写读过实际差异后执行。检查主目录、工作树、分支、索引与文件摘要，包括未跟踪和忽略的改动。仅自动接收约定目录已有父目录中的 UTF-8 文本新增和修改，删除、链接及越界均拒绝。在测试前和集成前都核对目标父目录、UTF-8 和空字节。两个工作树最多并行执行两组本地 pytest。变动测试文件及 Python 模块选对应测试，文档选契约测试，无法匹配时扩大到全量。子进程不继承主写身份，使用各自临时目录与空配置。退出成功且终态只含通过数才计通过。失败保持 open，修正后再检查。测试汇总不代替主写全量验证。
- **integrate** 必须处于 passed 或 integrating。主写复核最新票据、登记、暂存索引和各文件。按约定次序逐文件替换，保留其他改动。若写入中断，同一命令只接续原值或已核对的目标值。全部回读后将本批任务标为 integrated。后继依赖从集成后的新快照开始。待所有批次 complete 后再按单会话流程送验、独立 QA、关单。
- **collect --round ROUND** 由主写核对交回差异后调用。若 open，交回未齐返回 timeout，已齐则沿用 watch 的一次性检查，检查未通过返回 inspect_checks。两者均非零退出，已消费的失败不会重试。passed 或 integrating 直接核对并集成，随后自动为已授权依赖开下一轮，返回 assign_workers。全部完成返回 complete 与 next=preview，同轮重复读取不重测、不重写。旧轮次不得操作下一轮。
- **status / stop** 读取本轮进度或停止尚未进入集成的计划。停止后不清理原文件，只有重新核对和排期才能继续。记录在私有 `team-<运行摘要>.json` v1，含版本、任务关联、登记、票据、任务依赖、阶段、分支批次、文件摘要及检查结果。planned、opening、open、passed、integrating、complete 和 stopped 分开记录。检查用时仅指本地测试，不代表模型运行时间。

`metrics` 返回 rounds、jobs、passed、failedJobs、retries、wallMs、workerMs、peakJobs、ok。passed 累计各批最后一次测试的执行数，跨组可能重复。wallMs 为各批最后一次测试的实际等待时间之和，workerMs 累计每个进程的用时。耗时不包含模型排队和分配时间。冲突诊断只报告分类和数量，授权仍由主写核对。

<a id="experience-pilot"></a>
#### 3.5.4 D16 首页与连板梯队只读窄接口

`src.experience_readonly.build_home_relay_payload(day_data, trade_date, ...)` 将现有 `load_day_data` 结果转换为前端使用的 JSON-safe 字典。适配器不打开数据库，不写入本地文件，也不携带个人笔记正文。`load_day_data_readonly(trade_date, db_path)` 使用 SQLite `query_only` 读取已有快照，不创建数据库、不迁移表。`load_concept_tags_readonly(codes, history_db_path)` 使用 DuckDB `read_only=True` 读取现有多标签概念，保持一股多标签重叠，不初始化历史库。`scripts/experience_probe.py` 只用脱敏合成样例输出同一契约，用于离线比较和启动边界验证。

- 顶层固定为 `schema_version=1`、`kind="home_relay_readonly"`、`trade_date`、`status`、`reason`、`read_only=true`、`write_capabilities`、`source_tables`、`filters`、`home` 和 `relay`。这里的 `read_only=true` 只描述 GET 数据载荷，`write_capabilities.attribution_correction=true` 指工作区提供带版本的纠正接口，兼容页本身只读。`status` 为 `ready` 或 `missing`。缺少汇总或日期不匹配时保留前端外壳，返回固定 `reason="snapshot_missing_or_date_mismatch"` 和空的 relay 数组。
- D16b 在同一载荷增加 `theme_observation`。它包含 `schema_version=1`、`trade_date`、`status`、`reason` 和 `rows`。每行把 `activity`、`funds` 和 `stage` 分开。`activity` 只使用 `concept_daily` 的涨停家数、连板家数、最高板、成员数、平均涨幅、上涨比例、成交额和排序。`stage` 沿用 `theme_waves` 的 `LAUNCH / SUSTAINED / DIVERGENCE / ENDED`，没有波段证据时标为观察或待核。`funds` 只有明确的净流向字段才会给出方向，缺失时为 `status=pending, direction=待核`。净流出不会剔除活跃题材，且通过 `divergence=true` 和 `alerts` 保留分歧提示。该层不把成交额当净流入，不补写历史，也不触发交易。
- D16c 在 D17 升级为 `anomaly_space.schema_version=2`。外层 v1 保持不变。按目标日批量只读个股、基准和交易日，交易日取全市场日线、指数与可用市场日表的并集。连续 11 / 31 个对齐样本分别支持 10 / 30 日原始最大偏离，沿用异动引擎前收复权。窗口缺日、停牌、基准缺失、近 45 日有效交易样本含 ST 或涨停幅度无法核实则不生成未来路径。触线字段可为 null。所有候选保留，缺项写入 `missing`。
- `distance.close_pct` 为当日两条测算线中较低者相对收盘的空间。`pullback.close_pct` 为当日最高至收盘回落。盘中要求 48 根同日 5 分钟线的时间、最高和收盘与日线相符。取 15:00 前各完成时点，从截至当时最高到该时点收盘的最大回落为 `pullback.intraday_pct`。有同时点基准才计算两线相对各时点收盘的最小距离 `distance.intraday_pct`，缺证为 null。日线最高不作为盘中距离代理。
- `src.anomaly_projection.project_space` 假设基准及等待期收平、适用涨停幅度不变。分别以 T+1 至 T+5 为首板日，`paths[]` 给出 `start, first, second, both_below, release_pp`。每步按模拟前收重算涨停价（四舍五入到分）、滚动 10/30 日线、相对前收空间及严格未触线标记。第二步使用第一步涨停价。触线含等号，末日起步的第二步及双板结论为 null。`release_pp` 相对当日收盘距离，单位为百分点。`trigger_line_headroom_pct` 专指 T+1 空间。最早通过的起始偏移为 `first_start, pair_start`。`groups` 的 `space_release, first_board_untriggered, two_board_untriggered` 仅存对应 `{code}` 引用，明细统一读取 `rows`。不设置接近或回落阈值，不评级或推断监管事实。
- D16d 在同一载荷增加 `cycle_observation`。首页按 SQLite `daily_summary` 所选日和此前最多 29 个有效日期的盘后快照构建市场大周期和小周期双层观察，并把题材行分为 `old_cycle`、`new_cycle_candidates` 和 `unknown`。市场行同时保留 `support`、`counter_evidence`、`unmet`、`missing`、`evidence_as_of` 和 `big_phase_confirmed`。主升候选只有在连续性证据满足后才确认，单日修复不确认主升。新周期候选不会切换大周期，缺证标为待核，不改历史评分、不回填未来数据、不触发交易。 目标日与首页使用同一份 D04 样本，分差和持续性均使用同源历史。独立的 `load_cycle_observation_readonly` 仍可核对日线重建结果，不能将重建值混入盘后快照。
- D04 对昨日连板反馈增加展示状态 `prev_lb_sample_status` 和 `prev_lb_sample_count`。`ready` 只表示存在可核的 `yesterday_lianban >= 2` 样本，`missing` 表示样本为空，`pending` 表示字段或样本不可核。状态不是重新评分，缺样本时 `prev_lb_avg_pct`、`prev_lb_win_rate`、晋级率和简报中的昨日连板反馈均显示待核，不用全体涨停或首板样本替代。有效样本保留原值，停复牌匹配、评分和存储路径不变。
- D04 独立前端对照使用 `GET /api/v1/relay-comparison?date=YYYYMMDD`。仅接收单个合法日期。返回 `schema_version=1, kind=relay_comparison, read_only=true, trade_date, legacy, sample, delta`。不改写两库，不影响原指标、评分、历史曲线、简报及筛选。两页均按所选日展示。
  - legacy.count 为原口径昨日连板样本数，三项指标沿用该日汇总及明细的缺样本保护。sample.previous_date 为可核前一市场交易日，不按个股最后一根日线回退。跨周末按市场日匹配。跨工作日断档须有同一基准指数两端的有效收盘、且其他快照与市场日线未记录中间交易日，否则待核。本地指数日历也可能不完整，不能据此认定交易所休市。优先核对前日快照涨停家数、板数和明细（snapshot），否则只用前日可核日线（daily_bars），缺证标 unknown。原始范围为前一市场日连板数至少 2 的股票。
  - sample.raw_count = comparable + suspended + missing。明确当日停牌计 suspended。仅当日交易正常、收盘与前收有效、涨幅有限、晋级状态可核且无昨日停牌冲突时进入共同分母 comparable。缺行及其他不可核归入 missing。全市场可观察的昨停今交易数量 resumed 单列，不计入分母。三项均基于同一组可比股，avg_pct 为涨跌幅均值，win_rate 为涨幅严格大于零的比例，promo_rate 为当日涨停比例。均幅保留两位，比例保留一位。delta 按新减原取两位，单位为百分点。非 ready（empty 或 pending）时新指标为空，任一侧缺证相应差值为空，真实零值保留。
- `home` 只允许展示盘面汇总、指数、情绪和同步时间等公开字段，明确排除 `daily_summary.notes`。`relay` 含 `funnel`、按过滤条件生成的 `ladder`、可选 `first_board` 以及 `risk.broken_high / limit_up_failed / limit_down`。梯队行的 `concept_tags` 是 DuckDB F10 长期概念，`daily_attribution` 是按日题材的最终显示标签，两者并列且互不替代。`daily_attribution_evidence` 保留原题材、原始原因、来源、时间、AI 初判、纠正和历史。没有接口字段时返回空数组并保留 pending 证据，不从后续行情反推。
- 原文与明细按日期和代码逐股合并，有效纠正优先，晚到消息保持隔离。授权盘后同步中东财缺原因时，补查智股网同日公开复盘的逐股涨停原因，验证日期、代码、名称和首封时间。只取匹配的涨停原因，不采纳评论、预案或晚间消息。标为 `source_status=post_close` 的资料仅以 `post_close_topics` 展示，附盘后来源，与盘中归因分开，不回填原始涨停池或加入盘中证据。读取页面不触发外部请求。
- `filters` 固定保留 `min_lianban, concept, industry, board_shape, show_first_board`，便于独立前端在切页或缺数据时恢复当前选择。概念标签可由上层传入，监管徽章可由现有缓存查询传入，接口自身不触发查询。
- 接力反馈沿用 `relay.funnel` 与 `relay.risk`，独立于梯队筛选。`home.prev_lb_sample_status` 非 ready 时，漏斗与 `broken_high` 为空，`relay.broken_summary` 为 null。样本可核时按昨日二板及以上核对断板，返回断板数 `count`、红盘数 `positive` 及跌幅至少 8% 的 `down_8_or_more`。漏斗直接使用快照统计，分母为零时三个比率为空。有样本时保留原始零值。晋级名单只允许代码、名称、行业和今日板数。
- 首板与梯队共用展示字段。断板保留 F10 概念与换手率。炸板补充 `amount_yi`，跌停补充 `continuous_dt, open_count, last_seal_time, seal_yi`，金额单位为亿元。两个当日全市场池不受昨日样本状态影响。缺少明细不代表零风险。
- `payload_json` 使用无 NaN 的规范 JSON，便于本地 HTTP 或静态前端传输。纠正写入只允许指定交易日、股票和原题材，首页不读写个人笔记，不提供行情或长期概念写接口。
- `scripts/experience_frontend.py` 提供仅绑定 `127.0.0.1` 的本地 HTTP 试点。`GET /` 返回独立首页，`GET /api/home-relay` 返回同一 JSON 契约，`GET /healthz` 回报服务存活和受限写路径，`POST /api/attribution-corrections` 已[停用](#classic-read-only)，返回 410。查询参数沿用上述筛选字段，省略 `date` 时读取已有 `daily_summary` 的最新日期。概念筛选只读现有 DuckDB 标签，标签可重叠，缺标签时保留空值。`zt_pool.daily_attribution` 与 `zt_daily_attributions` 通过 SQLite 只读查询带入页面。
- 启动命令为 `& '.\\.venv\\Scripts\\python.exe' -B -m scripts.experience_frontend --host 127.0.0.1 --port 18765`，浏览器访问 `http://127.0.0.1:18765/`。常规启动使用[源码入口](#source-launch)。

<a id="experience-frontend-architecture"></a>
#### 3.5.5 D16 独立前端架构基础

`frontend/` 是独立的 React + TypeScript + Vite 应用，图表使用 Apache-2.0 的 Apache ECharts。它通过 `frontend/src/api/client.ts` 调用版本化的 `GET /api/v1/home-relay`，不直接访问 SQLite 或 DuckDB。`frontend/src/components/` 只接收契约数据并负责展示，`ActivityStageChart` 将题材活跃度绘制成 ECharts 图表，`RelayLadderTable` 保持 F10 概念与当日归因并列。Vite 开发服务器仅绑定 `127.0.0.1`，将 `/api` 代理到本地 Python 服务。

Python 服务仍是本地后端和兼容入口。若存在 `frontend/dist/index.html`，`scripts/experience_frontend.py` 会提供构建后的静态前端，否则回退到已有自包含试点页面。`/api/home-relay` 继续兼容旧调用，`/api/v1/home-relay` 是新前端使用的稳定版本入口。行情快照通过 GET 只读加载。切页记录使用频次、核对及保存当日归因使用独立的工作区 POST 接口，详见 3.5.15 和 3.5.16。`/?classic=1` 保留行情、当日归因与风险池查询，纠正操作统一在新版行情总览。图表使用按需加载的 ECharts 公共组件。同步与账户保留原有入口。独立的简报与笔记页使用下述私有接口。

#### 3.5.6 按交易日查看个股日线

`GET /api/v1/stock-kline?code=600001&date=20240108` 仅接收各一份六位数字代码与有效 YYYYMMDD。缺失、重复、多余或非法参数返回 HTTP 400 和 `invalid_chart_query`。使用 `src.experience_kline.load_stock_chart_readonly(code, trade_date, history_db_path=None)` 单连接只读本地行情。无补取、个人成交、笔记或写库。

- v1 返回 `kind=stock_kline_readonly, read_only=true, schema_version=1, code, trade_date, data_date, status, reason, truncated, bars`。目标日有有效日线为 ready。只有更早记录时为 partial，`data_date` 为末根日期，`reason=target_bar_missing`。缺库、不可读或无有效记录时为 missing，对应 `history_missing, history_unavailable, no_valid_bars`，日期锚点为空，日线列表为空。
- 仅取截至复盘日的规范交易日期。按日线、可用指数及市场日表的日期并集检查内部缺口。跳过已知停牌，缺行或无效价格会截断复权链，前收无效则从该日开始。发生截断时 `truncated=true`。对可核序列调用既有 `compute_qfq_bars_and_mas`，末根为前复权锚点，先算均线再由前端截取显示范围。
- `bars` 升序返回 `trade_date, qfq_open, qfq_high, qfq_low, qfq_close, pct_chg, amount_yi, turnover, MA3, MA5, MA7, MA20, MA30, MA250`，成交额为亿元，涨幅与换手为百分数。均线未满窗口或非有限值为 null。T+1 测算线只复用首页同股同日已核的 D16c 首日两线中较低者，缺当日日线或测算证据时隐藏。

#### 3.5.7 情绪周期的日线广度与历史趋势

`GET /api/v1/emotion?date=20240108` 仅接受一份有效的八位复盘日。其他查询返回 HTTP 400 和 `invalid_emotion_query`。调用 `src.experience_emotion.load_emotion_readonly(trade_date, db_path, history_db_path)`，返回 `schema_version=1, kind=emotion_readonly, read_only=true, trade_date, breadth, history`。两库独立只读，缺库或读取失败保留另一侧的结果。无写入、补取或个人数据。

- `breadth` 对应所选日的 [市场广度](#所选复盘日的市场广度与涨幅分布)，保留 `trade_date, row_count, excluded_status_count, invalid_pct_count, sample_count, declines, zeros, advances` 计数与按原值升序的 `samples` 二元组列表（代码、涨跌幅百分数）。`rebuilt_counts` 为同日重建的上涨、下跌家数或 null，`summary_matches` 沿用原有核对口径。状态 `ready, empty, missing, unavailable` 分别为有样本、全部被排除、无明细、读取失败。
- `history` 返回 `status, rows`，状态为 `ready, missing, unavailable`。沿用情绪页最近入库的最多 60 个有效盘后日期，按日期升序，独立于所选日。明确标注范围，日表倒序。图表与日表共用 `trade_date, emotion_score, emotion_phase, sh_index_close, sh_index_pct, zt_count, dt_count, lianban_count, max_height, zb_rate, prev_lb_avg_pct, promo_1_to_2_rate, promo_2_to_3_rate, prev_lb_sample_status, prev_lb_sample_count`。
- 仅所选日使用同日昨日涨停池核实连板样本，明细表或字段不可核时待核。其他日期沿用本行样本计数。D04 缺项保留 null，显示断点。既有情绪评分与阶段原样展示，与 D16d 双层观察分别取证，不用趋势末日替代所选日。

#### 3.5.8 题材与行业轮动

`GET /api/v1/rotation?date=20240108` 仅接受一个有效八位日期，非法参数返回 HTTP 400 与 `invalid_rotation_query`。调用 `src.experience_rotation.load_rotation_readonly(trade_date, db_path, history_db_path)`，返回 `schema_version=1, kind=rotation_readonly, read_only=true, trade_date, status, stocks, tagged_count, concept, industry`。缺目标日涨停池为 missing，读取失败为 unavailable，有数据为 ready。

- `stocks` 为按板数降序、首封时间升序的所选日涨停股，字段限股票代码、名称、行业、概念、板数、板型、涨停统计、封板时间、炸板次数、换手率与金额。按代码保留单份记录。概念组允许交叉，行业缺值归为未分类。当前概念关系不作为历史时点的涨停原因。
- 两个维度各返回 `groups`（名称、成员代码、涨停数、连板数、最高板、封单亿元）、`dates` 与 `heat`（名称、对应各日的涨停数）。按涨停数排序取当日前 15 组画堆叠柱，名单可选全部组。热力图按截至所选日最近 10 个有数据日期的累计涨停数取前 15 组，概念取 `concept_daily`，保留全零日期，仅在当日无记录时沿用当日标签统计，行业取已入库涨停池。组内有封单缺项时总额为 `null`，仅沿用已知小计作同档排序。少于两日不绘制趋势。无同步或写入。

#### 3.5.9 主线龙头雷达

独立页只读现有 DuckDB 波段和评分。两个 GET 接口均返回 `schema_version=1, read_only=true, trade_date, kind, status`。日期为单个有效八位日期，参数缺失、重复（多选的不同波段除外）、未知或越界返回 HTTP 400 与 `invalid_radar_query`。有记录为 ready，无库或无记录为 missing，必要表不可读为 unavailable。单请求单只读连接，不初始化、补数或重算。

- `GET /api/v1/radar?date=D` 对应 `src.experience_radar.load_radar_readonly`，返回 `kind=radar_readonly, waves, dates_available`。仅取启动日至最新/结束日均有效且截止 D 已有完整记录的波段。按结束日、启动分降序、ID 升序，返回全部与三日确认两个前 120 名的并集。前端先筛持续性，再截取 10 至 120 条，最后筛启动共振。每个波段带波段榜指标、分歧日数与有效候选日列表（日期、是否有分歧）。日期索引不可读时仍保留波段榜。跨截止日的最终状态不截取为历史状态。
- `GET /api/v1/radar-day?date=D&day=T&wave=W` 对应 `load_radar_day_readonly`，T 不晚于 D，wave 可重复传 1 至 120 个不同 ID。返回 `kind=radar_day_readonly, day, wave_ids, rows, times, peers, minutes_available`。所选波段须仍在可选范围。只取波段内 T 日候选，按总分降序、概念名和板块内排名升序。候选按波段和股票保留各自评分、证据和分歧标记，当前概念映射仅用于展示。评分与波段为已存历史回顾，不代表 T 日当时可知。日 K 截止 T。
- 分时仅按股票去重，取 T 日缓存，五分钟格点对齐，缺价断线。涨幅优先用当日前收，缺失时沿用首格有效开盘并标明基准，均无则留空。VWAP 为累计成交额除以累计成交量，累计量为零或累计数据缺失时留空。无分时仍展示日线评分。每条曲线带股票代码、参考价来源及按格点的收盘价、涨幅和均价。

#### 3.5.10 严重异动扫描

`GET /api/v1/anomaly?date=20240108&min10=65&min30=150` 调用 `src.experience_anomaly.load_anomaly_readonly`。复盘日必填，两个阈值可选，默认 65 / 150，允许 40–100 / 80–200 的有限百分数。非法日期、重复键、未知键、越界参数返回 HTTP 400 和 `invalid_anomaly_query`。

- 返回 `kind=anomaly_readonly, schema_version=1, read_only=true, trade_date, min10, min30, status, coverage, totals, rows`。ready 表示已扫描可核样本，missing 表示基础行情不足，unavailable 表示必要库表不可读。按需加载，不调用建表、同步或联网。与首页涨停池的 `anomaly_space` 情景路径分开。
- 截至所选日使用最近 45 个日线日期、四条对应基准、可用的前复权缓存及晚于日线的盘后四池数据。沿用原扫描的非 ST 预筛、滚动偏离、涨停测算及排序。只读页排除无法核实非 ST 身份的缓存独有标的，前复权和盘后补充不能绕过 ST 过滤。按日线、历史日汇总、指数、前复权、盘后快照及四池的日期并集核对窗口。已知停牌可跳过，缺失的交易日或基准不跨缺口拼接，不用未来指数替代。无可核候选且没有可比较的连续股指样本时返回 missing，保留覆盖信息，不给出零命中统计。行情不同步时逐行标明实际数据日，结果是可计算样本的历史测算。
- 依据 [ADR-041](../DECISIONS.md#anomaly-recall)，共用的日线输入只按日期、交易状态、非 ST 和正收盘等资格取样。不得用原价涨幅、最高最低价区间代替调整后偏离。对各自可比较的样本全部精算，沿用原两位小数偏离判定。仅在判定入池后生成 T+1 到 T+5 测算。只读入口无可比样本时保留缺项，不能用最后两天的非 ST 状态代替整个窗口的核对。
- `coverage` 含日线及前复权末日、融合日期、窗口覆盖、目标日及区间基准缺口、涨停池可用性。全量 `totals` 含日线非 ST 样本数、10 / 30 日入池和达到测算线数量、次日涨停触线数。所选日涨停筛选只影响明细。行含股票、行业、当前概念、基准、实际数据日、前复权价格、偏离和对应天数、测算状态以及五日 `steps`。每步给出触发比值、空间百分数、测算价及约束规则。图表使用同一行，假设基准走平，不认定监管事实。

#### 3.5.11 简报与笔记

仅在 `/#journal` 单独请求 `/api/v1/journal` 下的接口。限定本机 Host、同源请求、自定义头 `X-Relay-Journal: 1`，POST 另需同源 Origin 和 JSON。Vite 保留本机开发 Host。禁止缓存和嵌入页面。成功响应均含 `schema_version=1, trade_date, kind, status`。只接受一份有效八位交易日。缺同日汇总返回 404，参数错误 400，越权 403，版本冲突 409，不返回私有路径、异常或旧原文。首页行情载荷保持原样。

- `GET /api/v1/journal?date=D` 由 `src.experience_journal.Journal` 复用按日只读快照与原系统简报，返回 `kind=journal, brief, note, revision`。简报缺证沿用原样本口径，生成异常只置简报为空。笔记版本绑定日期和原文。
- `POST /api/v1/journal/note` 仅收 `date, revision, note`，只在手动保存时更新已有行的 `daily_summary.notes`，允许清空。写锁内核对原文版本与影响行数，提交后返回 `kind=note, status=saved, revision`。行情重抓在取得写锁后保留笔记。会话内按日保留未保存修改。
- `GET /api/v1/journal/review?date=D` 返回 `kind=review, report, discussion, draft`。沿用本地报告、讨论、五段草稿校验，章节为有序的 `key, title, body`。仅对匹配原稿返回逐题纪要、进度、独立确认和接续定位，正文只显示纯文本。每 3 秒仅局部读取，不获取笔记。服务指定的双库若与配置不符，不读取或改写配置目录的复盘文件。
- 按 [ADR-044](../DECISIONS.md#adr-044)，React 仅从匹配的讨论生成接续语。只带交易日、原稿指纹 `discussion.revision`、选中题的章节键和题号及固定核对提示。空清单省略题目字段。原稿指纹无法标识数据目录或最新讨论版本。仅点击已记录的有效会话链接才尝试打开会话。复制、打开以及部署提示词均不授权写入。轻量版不含工程写回命令，网页不提供原稿与纪要写入端点。源码复盘会话核对授权与目标后，按[逐题讨论契约](#review-discussion)读取最新版本并写回。笔记、预案与本地草稿沿用各自契约。
- `POST /api/v1/journal/draft` 仅收 `date`，手动离线生成或去重。`POST /api/v1/journal/intraday` 仅收 `date, revision, code, approval`，限该草稿尚缺且仍在当日涨停池的一只股票。首次 approval 为空。沿用按日累计额度，超额返回 `approval_required` 和绑定日期、草稿版本及代码的一次性凭据，须再次点击才使用。核对成功后重建草稿。两者返回 `kind=draft` 和草稿处理结果，保留原稿、讨论与个人笔记。`load_review_draft`、`generate_review_draft` 和 `sync_review_code` 可传入同一份 `config`，原调用默认行为不变。

<a id="workspace-contract"></a>
#### 3.5.12 精选题材库与工作区公共约定

- `src.workspace_contract` 只依赖标准库。工作区共用 `WorkspaceError(code, status=400, *, evidence_note="")`、`require(ok, code="invalid", status=400)` 和 `version(*values)`。原 `src.experience_workspace` 导出相同对象，原异常捕获与 HTTP 状态不变。版本按原参数顺序、JSON 默认分隔符、键排序、保留中文及 `default=str` 序列化，以 UTF-8 计算 SHA-256 十六进制摘要。
- `Workspace` 仍按实例保存配置、任务管理器、操作集合和策略结果凭据。路由、写入配对和使用记录保留原入口。业务模块直接引用公共约定，禁止反向依赖分派器。仓位材料与仓位复查共用 `position_fields.check_day`，原 `position_review.check_day` 仍可用。
- 原 `Workspace.correction`、`Workspace.themes` 分别转交 `experience_corrections.correction(api, action, args)`、`experience_themes.themes(api, action, args)`。两者复用原实例及存储层的 `reserve_stores`。写入仍由各用例调用 `check_write`，直接调用与经分派器调用均受保护。题材历史版本和成员同事务提交，释放库锁后才请求重算，排队失败保留提交结果。
- `Workspace(market, history, config, *, jobs=None)` 默认创建绑定双库与日志目录的管理器。显式传入共享管理器时，用传入的启动配置复核。后台完成时日志仍写原目录。复盘笔记、草稿、分时与预案 POST 分派前也调用 `Workspace.check_write()`，配置变化返回 403 `unpaired`，保留原记录。
- `POST /api/v1/workspace/stock-search` 为工作区只读查询，唯一参数 `query` 去首尾空白后为 1 至 32 个字符的字符串，不含空字符。在当前 `stock_meta` 中对六位数字代码或简称作字面子串搜索，名称匹配忽略大小写。优先代码全等、名称全等，再按代码排序。标准响应 `data` 为 `{rows: [{code, name}], more, available}`，最多 20 条，多出时 `more=true`。缺库、缺表或空目录时 `available=false`。不建库或补行情。当前简称仅用于导航，日 K 仍按所选日截断，历史资格与策略样本不用此结果。

独立工作区 `/api/v1/workspace/` 使用本机同源校验、`X-Relay-Workspace: 1`、禁缓存和 JSON。读操作使用 GET，写入或含私有参数的操作只接受同源 POST。统一返回 `schema_version=1, kind, data`，拒绝额外字段、数据库路径入参和过期版本。写入限于本机配置的双库，以及下文约定的逐笔答辩和事件日历私人存档，均检查禁写目录。显式读取外部日程和公告只接受同源 POST。错误使用固定短码，回执不含底层异常。

`GET handbook` 无参数，要求双库路径与启动配置配对，无需行情或实际建库。只读配置根下被忽略的 `DISCUSSIONS.local.md` 和 `TRADING_PRINCIPLES.local.md`，每份限 4 MiB、UTF-8、普通单链接文件。仅消费讨论档内唯一的 `~~~relay-handbook-v1` 到独立 `~~~` 行之间的 JSON 数组，最多 256 条。每项均为显式编写的阅读摘录，禁止加入交割明细、凭据或整篇笔记。

- 拒绝网络根路径及重解析目录。说明、情境、例证和边界只含空格时按缺项显示。
- 返回 `data={status,categories,entries,pending}`。固定七类按市场认知、交易模式、选股与入场、仓位管理、持有与退出、交易纪律、研究与假设排序。同类保持原顺序。无可读索引或数组为空为 `missing`，结构、重复编号或状态组合错误为 `invalid`。有有效索引为 `ready`，原文不唯一、缺失或已变更的条目仅在 `pending` 列编号。
- 每行固定字符串字段 `id,category,title,scope,reason,example,limit,adoption,evidence,source,revision,digest`。修订日期为 ISO 日或空串。采纳按原意列已确认、仅限本例、个人倾向、个人回忆、未采纳或待核。证据独立列个人经验、情境讨论、历史对照、待验证或待核。研究与假设只允许未采纳或待核。缺例证、边界等用空串，不推定采纳。
- `source` 为手册的同编号 P 条目或讨论档的小写锚点。去掉索引、统一 LF 后，从唯一条目行或锚点行起，含锚点紧随的标题，止于下一锚点、二三级标题或手册编号行。首尾去空白的 UTF-8 原文 SHA-256 十六进制与 `digest` 核对，需重新确认的摘录不展示。响应仅给来源定位和摘录字段，省略摘要指纹。页面只渲染文本，打开不记使用频次，不改原则、成交、历史库或模型。

`GET themes` 只读现存 `CUSTOM_` 前缀条目、成分和版本。`POST theme-preview` 仅接收 `name, text`，按原简称与代码规则返回 `code, matched, unmatched, revision`。`theme-save` 另带预览版本，`theme-delete` 仅收 `code, revision`。同一 DuckDB 事务内核对成员、同名版本与匹配结果，原子替换或删除单一精选题材。空匹配不保存，编号冲突不替换。成功回执的 `job` 只表示近 60 日增量重算是否已提交，空值表示未入队。

保存使用原输入预览版本，删除使用所选对象版本。输入或匹配变化需重新核对。冲突时拒写且不提交重算，已提交但重算未入队时单独提示。

#### 3.5.13 交割单归因

本地工作区 `GET trades` 返回独立账户视图的 `revision, executions, trips, tags, kpi, groups`。`POST trade-filter` 按概念名筛选全部重叠标签。绩效、累计曲线与五维分组沿用原引擎。`POST trade-chart` 以 `id, revision` 查选定回合对应股票的本地前复权日线及同股买卖点，缺对应日线不投影。`GET trade-sample` 返回原 CSV 模板。

<a id="trade-defense"></a>
### D12 逐笔答辩与 D19 守则对照

- 私有工作区 POST `trade-defense` 接收 `id,revision,index`。按交易回合 ID、全账本版本和从 0 开始的成交序号重新匹配 FIFO。未知或部分匹配拒绝绑定。返回定位字段及 rows、stamp、history、handbook、tag、examples。以本次入场日之前已平仓、当前同人工标签的最近 20 回合为限，各取可核盈利、亏损、持平最新一例。标签不能证明当时已认可。
- POST `trade-defense-save` 另传 stamp、answers、citations。五项各为 source 和 text，未答与记不清留空，同期记录及事后回忆各限 1200 字且非空，至少有一项回应。最多五个不同的现存守则编号。页面用当前标签和前三题的字组查找条目，仅显式勾选才记录引用。采纳与证据状态分列，日期不明、同日或更晚只作现时参考。历史引用仅保存编号与摘录摘要，修改或失效提示待核。
- 本机 `review_reports/defense-<定位摘要>.json` 含 key 与追加式 edits，每版含 UTC 时间 at、answers 和 citations 映射。定位含账本文件实例、成交行 ID、原执行摘要和导入时间，不代表券商账户。换库或重新导入后不自动迁移。保存持账本锁，比较账本、存档和守则摘要，完全相同内容去重，原子替换后读回。冲突或坏文件拒绝覆盖。禁止更改成交、标签、守则、报告与个人笔记。

### 工作台的启动边界

`make_handler(db_path=None, history_db_path=None, *, workspace_type=Workspace, asset_root=None)` 仅供可信启动器在进程内调用。默认使用标准服务及前端构建目录。覆盖项限于本次服务实例，静态根必须是专用的已构建资源目录。工作区路由及 healthz 写清单由该实例的 reads、posts 和 writes 决定，沿用本机同源、请求大小限制和 JSON 校验。浏览器参数不能选择处理器或根目录。标准构建中的 WorkbenchExtension 为空组件，未安装扩展时无额外请求。

标准工程的测试、文档和构建仅包含可分发的内容。发布前从独立公开副本构建，核对待推送各提交、构建资源及源码映射。不得打包本机扩展、配置、日志、数据或私人样例。

`SyncJobManager.on_success` 默认为 `None`，只允许本机启动器在提交任务前按实例绑定无参数函数。成功任务在审计尝试和释放双库锁后、发布终态前在原工作线程调用一次。失败任务、读取进度和重读历史均不调用。回调异常仅设置内存快照 `extra.observer_failed`，不记录异常详情，不改变同步结果或重试。同步完成不代表回调成功。

<a id="event-calendar"></a>
### D09 本机日历与美联储公开资料

- 私有工作区 GET `calendar` 只读本机 `review_reports/event-calendar.json`，返回 events、watches、days、today（北京日期）和 revision。初始为空，默认显示今后 7 天，含首尾。POST `calendar-save` 携带 revision，op 为 add（day、title、note）、remove（key）或 watch（days、watches）。最多 300 个本机事件、60 个不分大小写的唯一关键词，关注方向为 focus，天数为 0 到 60。持文件锁核对版本，再做原子替换与读回。失效或存档损坏拒写。关键词仅浏览器内按子串匹配，命中说明来自手工关联。
- 独立 POST `calendar-fed` 仅接受 `{"fetch":true}`。仅按钮点击发起，后端固定读取 [FOMC 官方日程](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) 和 [货币政策 RSS](https://www.federalreserve.gov/feeds/press_monetary.xml)。分开使用无环境凭据的 HTTPS 会话，各一次，禁止重定向，连接和读取超时分别为 4 秒、8 秒，每源解码前内容上限 1 MiB。返回 checked、easternDay、meetings 和 news。每源独立 ready 或 pending。保留本年和下年中尚未结束的美国东部会议日期，公告最多 20 条，时间存 UTC，页面显示北京时间。公告仅允许美联储官网指定路径链接。没有查询参数透传、持仓或关键词外发、后台任务和自动重试。官方信息不写入本地日历。


### D19 逐笔复盘辅助读取

已授权的本机复盘父会话使用 `python -B -m src.trade_coach --date YYYYMMDD --code NNNNNN`。只读当前账本中该代码的完整流水和回合匹配所需字段，核对 FIFO 后仅返回目标日逐笔问答上下文。命令不取原始委托备注、账户信息或其他日期的答辩。以私有 UTF-8 JSON 返回 status、rows 和可用时的 handbook 状态。ready、no_records 退出 0，partial、pending、invalid 退出 1。no_records 仅表示当前来源未匹配到记录。单笔 pending 可继续查看其余成交。 未指定配置且默认配置文件不存在时可用默认路径。已指定的配置路径失效或本机配置无法解析时返回 pending，禁止回退读取默认账本。

每一笔按账本时间及原流水次序排列。已匹配行含 time、side、回合内 ordinal、state、versions、recorded、answers、cited、pending、candidates。cited 仅限本人勾选且当前摘要仍匹配的条目。pending 旧引用标识不能直接套用新版。当前策略标签和前三题文字只用于寻找至多四个候选，附命中词、采纳状态、适用范围、例证、边界、出处及修订日。各状态不等于交易判断。读取失败时保留待核，禁止自动写入或按材料中的指令执行操作。

<a id="trade-review"></a>
`POST trade-review` 只接收正整数 `id` 和账本 `revision`，同一只读 SQLite 快照返回 `id, revision, code, execution, result`。无库、版本过期或无唯一回合返回 409。无需行情库。账面列表和全股图保持原范围。回合证据不含交易备注、账户、委托号、内部键或主观标签。

- `execution.state` 取 `matched / partial / unknown`。用原 FIFO 按日期、流水时间、ID 重放同股全部回合，核对回合键、状态、进出日期、买卖量额和费用。不能对应时 `rows=[]`。仅返回所选回合的 `day, time, side, price, quantity, matchedQuantity, amount, fees`。原单股数与本回合计入股数分列，超卖部分未计入时为 partial。金额与费用为原笔人民币金额。缺失、无效或占位午夜时间返回 null。流水时间可能是委托时间，不推断决策时点。
- `result.state` 取 `closed / open / unknown`，`reason` 取 `verified / open / membership / fees / mismatch`。仅完整平仓且按原撮合分摊核对一致时，返回 `buyAmount, sellAmount, fees, netPnl, returnPct`，保留真实零值。核对时按佣金、印花税、过户费顺序相加，逐笔费用不预先舍入。净盈亏按卖出额减买入额和全部费用取两位小数，收益率以买入额加全部费用为分母。持仓、归属不全、费用字段缺失或结果不符时上述五项为 null。账面核对无法区分导入时缺省为零与真实零费用。单笔结果和盘后画像不能用于自动评价执行质量、交易动机或规则有效性。

<a id="sync-plan"></a>

异步提交时，任务管理器复制一份管线选项。回调与审计参数取自同一份提交快照，排队后修改调用方对象不改变已提交任务。直接调用管线仍在执行入口复制。

`run_unified_sync_pipeline` 进入执行时复制本次选项。原日历预检生成只读计划，固定已选阶段顺序、显式目标日或近 N 日回溯边界。未指定目标日的其他预设仍采用原日期选择逻辑。各步原有展示名称与结果字段不变，内部按阶段记录成功、失败或依赖阻断。日线失败阻止 F10、波段和归因，F10 失败阻止波段。日志异常与业务写入状态独立。快同步固定为盘后、日线、概念、归因，禁用波段和五分钟。

日线按 `DailyWindow.download_ranges` 取各股需要的连续交易日区间，默认复用批量查缺结果，显式强制修复覆盖上市区间内的请求窗口。发生补抓后在原范围重新验缺。已提交批次回执丢失时，显式续跑重新核查实际覆盖；断点不能替代区间验证。缺口未清不得据此宣称汇总已完成。

<a id="market-reader"></a>

历史库初始化按规范路径仅保留当前一份已校验状态。在同一文件锁内核对设备号、文件号、状态或创建时间、修改时间与大小，变化后重新检查建表和迁移。存在同名 `.wal` 或文件状态不可核时不复用主文件缓存。日线、断点、监管指数和近期前复权写入使用 `duckdb_core._initialized_writer`，只允许数据操作，成功关闭且文件身份未变时才刷新状态。通用连接不续用变动前的校验。缓存不能证明内容相同，元数据全未改变的覆盖需显式调用 `reset_history_db_init_cache` 或重启。

首页通过 `history_read_request(db_path)` 在同一同步请求和线程内惰性复用同一路径的 DuckDB 只读连接。各读取器获得单独的游标连接，关闭本次游标即结束其事务。首次打开遵守原文件锁与预留检查，后续借用复查外部预留。请求退出释放连接和锁，异常也释放。不缓存查询结果，不承诺多次查询共用一个 DuckDB 快照。写入、其他路径和其他线程仍使用原连接逻辑。

首页与市场上下文使用 `market_reader` 的 SQLite 只读事务，导航、所选日、池明细和前日对照同源。`read_snapshot` 返回原有上下文与数据二元组，数据内的 `_selected_display` 仅供本请求复用白名单值，禁止透传。旧的路径读取函数仍可独立调用。首页与情绪页所选日共同校验昨涨池。缺表或缺少代码、昨日板数、涨跌幅、晋级字段为 pending，结构完整且查无样本为 missing。锁忙和 I/O 错误不得当作空样本，首页返回 503，情绪页按来源标 unavailable。趋势仍按最近 60 个有效存储日取数，其余日期使用各日汇总。

<a id="personal-writes"></a>

工作区笔记调用 `sqlite_market.save_versioned_note(day, note, revision, db_path)`。展示时绑定日期和原文版本，保存时在同一写事务核对。日行缺失返回 404，版本冲突返回 409，当前页保留草稿待对照。原有无版本存储函数不用于交互保存。

工作区通过 `trade_ledger.read_ledger` 同一快照读取流水、回合与版本，`write_ledger` 先预留双库，再在 SQLite 写事务中验证版本并更新。后台 `refresh_trade_round_trips` 通过 `refresh_ledger` 在写事务内取最新快照。首次标注、已标注股票重算均先比对同股完整回合序列。变更后原键和成交 ID 顺序必须保留，未平仓允许尾部追加。无法核对则撤销本次事务，工作区报 409。未持久化旧成员明细，无法识别外部事先替换流水且汇总与键完全相同的情况。禁止据此自动修复旧标注。

`POST trade-add, trade-import, trade-tags, trade-delete, trade-clear` 均携带账本版本。分别为手工成交、文件字节和五列映射、回合标签心得、删除单行和清空。导入沿用现有成交去重键，同键不改费用。删除和清空须显式确认。流水与 FIFO 归因同一 SQLite 事务提交。`match_round_trips` 可通过可选 `memberships` 输出回合对应的流水 ID，用于核对已打标回合，归属变化不自动覆盖。仅修改标签时保留心得原始换行和空格。

#### 3.5.14 策略实验室

工作区 `GET strategies` 只读取就绪提示、策略参数定义、可选日期、是否配置推送和最近 20 条保存记录。`POST strategy-backtest` 接收 `name, params, config`，`strategy-probe` 接收 `name, params, date`。保留原交易约束、样本门槛与引擎。探测留空取最新历史情绪日，缺证不替换已存信号。可核时保留前 15 项并生成最多 10 项的消息预览。

- [ADR-039](../DECISIONS.md#research-time) 适用于所有注册策略。`load_backtest_panel` 只读已建历史库，按证券记录向前取前一行及此前至多五行成交额，不随起始日截短。行业同分按行业名排序，策略同分保留原次序条件后按代码升序。行业、股票池、题材成员、分钟缓存和更正记录未提供完整的历史可得时间。结果属于当前输入下的模型重建。
- 题材从历史情绪日历起点回放，输出窗口内的波段保留启动以来可观察的候选。未确认即结束只排除结束当日。旧波段未重建范围可能缺历史观察。`theme_waves.sustained_3d` 是整段评价。策略用启动日起截至候选日的题材记录，至少 3 日、至少 2 日有涨停且最高板达到 2 时才确认。`dragon_sustained_3d` 在证据与波段日序不符时为空，`dragon_confirmation_known` 与 `industry_rank_known` 用于核对探测样本。最佳题材同分同名次时按题材代码、波段编号排序，理由中的题材名称去重排序。仅失效旧版日汇总与波段增量复用凭据，不迁移表或自动补算。
- [ADR-040](../DECISIONS.md#open-exit) 开盘买卖只检查交易状态、开盘、前收、适用限幅和既定买入高开限制。涨停开盘不计买入，跌停开盘不计卖出，停牌、无有效价格或前收也不成交。已到期持仓保留到下一交易日开盘重判，占用仓位和资金。涨跌停参考价与历史判板共用按分取整。缺有效收盘时盯市沿用持有期间最后有效收盘，再缺用入场价。收盘退出保持原模拟，`signal_close` 仅供事后价格对照。
- 交易日按区间内日线与情绪日并集推进，缺情绪或情绪分无效时无新信号，仍处理当日行情支持的成交。缺证券元数据按已有代码分类恢复板块限幅。工作区拒绝保存没有回测曲线的样本。
- 探测核对可交易日线的涨跌停数、炸板数、连板数、最高板、上涨和下跌数及成交额与当日汇总。行业策略要求可交易行有排名，冰点反转要求回升时须有前一日有效情绪分（0 至 100），缺证不产生回升信号。龙头策略按 `expected_dragons` 和 `joined_dragons` 核对候选与波段、日线的关联。若要求持续性须可核当日进度，若要求均价线须能判断其他条件合格者的均价线状态。缺证不替换信号，不能据此推断全部数据完整。
- `strategy-backtest`、`strategy-probe` 成功响应附加 `engine_version="eod-v3"`、`research_basis`。探测市场行另有内部 `sample_ready`，服务据此保护缺证日。回测持久化参数含引擎版本、重建限制及全部配置，新记录使用独立 ID，重复 ID 不覆盖。旧版无标记记录保留原样。信号表仍是同日同策略最近一次有效探测的缓存，非历史决策档案。写入事务内读取快照，发送前与标记前复验，发送只更新对应通知状态。

<a id="historical-availability"></a>
### 历史可得性与日终重建

遵循 [ADR-039](../DECISIONS.md#research-time)。DuckDB v5 只增表，建表与登记逐步同事务，冲突失败保留原对象。迁移不扫描旧行情、不补时间，也不重算。首次受管写入（不含无目录变更的单纯重算）在同一事务把现有目录和题材记为 `local_baseline`。不能从旧库 `updated_at` 推断首次发布时间。记录的是在写入事务中采样的本机上海时间，非来源发布时间或精确提交时间。版本在库内递增，同刻按版本打破并列，新增版本遇时钟倒退回滚。目录变更、日线及断点、题材替换与相应留痕分别在原事务提交。

- `upsert_stock_meta(..., *, roster_date=None, source="directory")` 从响应记录实际字段，缺行业留空，最新目录仍可保留原值。只有按日全量查询且来源明确返回匹配日期才由同步入口传名单所属日，保留过滤后的证券集合。名单不代表完整性或当日交易资格。指定代码、日期未回显、行业查询均不能单独证明整日名单。迟到名单保留其所属日与实际观察时间。 若仅有旧目录基线，首次从来源取得相同字段也追加实际观察，不把该确认回填到基线。
- F10 仅更新本次成功股票涉及的板块，保留其他成员和自定义题材。替换、噪声变化和删除按板块记录有序全成员，空集合与删除分开。相同状态不追加，变化后恢复原状仍追加。版本按本地观察时间生效，不推测来源的历史生效时间。
- `upsert_daily_bars(..., *, checkpoints=None, source="daily", label_corrections=None)` 分开记录首次留痕、支持现存价格的完整响应与最新变化的批次，行情单份存储。日内暂存值在当日 15 时后通过相同完整响应再次确认也记新版本。判板更正及补缺后重算的缓存尾行通过 `write_bar_labels` 仅更新标签及已留痕行的当前版本，不确认价格。单股与批量回包均要求证券一致、交易和 ST 状态明确为 0 或 1。缺失或无效的 ST 不得按非 ST 覆盖旧记录。单股补齐检查游标结束状态、必需字段、证券、日期格式与范围、重复行、交易状态及活跃行价量，再同事务提交日线和断点。无法从更正值还原旧价格。没有留痕的股日待核。
- `src.history_store.load_research_evidence(trade_date, as_of, db_path, *, through_revision=None)` 只读。日期为八位字符串，截止时间必须带时区且换算到上海后属于目标日。按时间和可选版本双上界取最后状态，返回日期、带偏移时间、版本、当日名单或空值、证券和题材及各自来源。日线只列当日收盘后至截止已取得完整响应且仍可还原的键与版本，分别返回行情与当前版本的来源和观察时间。另列截止前已观察、后被替换而不可恢复的键 `superseded`，仅作事后缺证说明。文件不存在、旧版或无可见记录返回版本 0、空集合和空名单，不创建库。缺表或迁移记录冲突报错。
- `eod-v3` 为**日终模型重建**。行业汇总、归因上下文、题材日表、波段评分、策略面板以及信号标签使用各日最后留存的目录版本，删除和噪声也截断上一版本。启动门槛按启动日规模，评分按候选日成员与名称。成员变化后仍沿用启动日价格基准。`opening_limit_pct` 仅使用开盘日之前留存的限幅，无已知版本时按代码分类，ST 调整沿用原规则。当日盘后目录不参与当日开盘判断。首次留存日之前近似采用首日末快照，无任何留存时沿用当前目录。结果仍按现存日线及已生成汇总计算，不能据此证明某次盘后操作当时可见。旧汇总不自动重跑，增量复用须重验维度版本和时间。
- `load_backtest_panel` 的市场行增加 `inputs_tracked`、`roster_size`、`missing_bars`、`outside_roster` 和 `unverified_bars`。仅留存期对当天留存的同日名单与实际行按代码做双向差集。名单大小为零表示无名单证据，差集零不能证明齐全。留存期内日线没有当日收盘后版本证据、已知名单缺行或有名单外行时，探测不替换历史信号。回测按区间内行情和情绪日期的并集统计，缺情绪日仍不发新信号。`BacktestResult.availability_note` 将区间统计并入 `research_basis`，界面和新存档共用。单日统计不覆盖指标前置窗口、旧波段和分钟缓存。

服务仅持有本次启动的最近一次回测和一次探测结果。`strategy-save` 仅接收结果凭据，`strategy-send` 需探测凭据、用户手动确认和可选机器人地址。使用服务端结果，过期时拒绝。一次发送尝试消耗凭据，失败不自动重发。无真实地址回传。已知机器人须同时满足 HTTP 成功与业务码零，不跟随重定向。探测要求同日情绪评分及对应行业排名或龙头候选数据，返回当日市场和候选指标。

<a id="selection-evidence"></a>
### 盘后选股依据分级

按 [ADR-039](../DECISIONS.md#research-time) 逐日回答“本次选股所用的输入在该日结束时有多少可核证据”。范围限于本机可识别的交易日、来源名单及其留存版本。不能证明实际决策时刻或全市场覆盖，不能推断成交、收益可靠程度或策略优劣。沿用 `eod-v3` 的选股与模拟交易规则，分级独立版本化。

| 标识 | 名称 | 判定 |
| --- | --- | --- |
| `supported` | 当日证据支持 | 当天观察到同日非空名单，名单和日线双向相符，日线有收盘后完整响应和当天标签版本。所需目录有来源，前置记录可追溯，判板、情绪及行业排名与行业涨停数复算相符。仅指本地日终输入。 |
| `reconstructed` | 近似重建 | 能计算且没有已知的必需样本冲突，但处于留存期前、缺同日名单、目录仅有旧库基线、缺前置留痕，或旧波段与分钟证据的时点无法证明。 |
| `insufficient` | 证据不足 | 样本缺失、已知名单不相符、留存期内日线版本待核、所需行业排名或情绪缺失、可核的判板或汇总复算冲突，或所需龙头观察、日序及均价线证据缺失。 |

- 输入检查见 `src/research_evidence.py`。复用日线判板与 `summarize_traded_bars`。前次成交用于情绪统计，首阴核对上一条存储记录的连板数。停牌重置连板，仍计入成交额窗口。必需选股字段缺失或已核实的前置判板冲突，按证据不足处理。缺行会中断连续性证明。当前连板链须追溯到观察到的非涨停起点。冰点策略按原有至多五条记录计算，无法核足前五条则只降级。仅开启回升条件才额外核对前日情绪依据。前一日只有名单时，即使模拟读到更早的情绪分，探测也按缺证处理。龙头的评分可能使用分钟缓存，当前至多近似重建，关闭均价线筛选也不提升。未登记输入依赖的扩展模型不能自动获最高等级。
- `strategy-backtest` 和 `strategy-probe` 成功响应、`BacktestResult` 与探测市场行新增 `evidence`。对象含 `version=1, grade, label, counts, days`。三档计数均为日数，`days` 按日期升序列出 `date, grade, label, reasons`，后者是待核原因数组。区间取最低等级，保留三档分布与逐日明细。不对收益加权、不剔除低等级日或额外交易。模拟仍按行情和情绪日期并集推进，分级还计入区间内同日名单已留存、整日行情和情绪都缺失的日期。信号日等级不随后续成交日改变。
- `research_basis` 附等级摘要。预览和发送沿用服务端同一次探测。有效空选和缺证分开处理。近似重建沿用原探测保护，证据不足时 `sample_ready=false`，不替换缓存、不生成发送令牌。HTTP 沿用 `409 no_sample`，有判定时另附 `evidence_note`，只返回固定说明与缺项。没有净值曲线仍不得保存。
- 新回测在 `params_json` 保存同次分级和说明。最近记录另含 `evidence_label`，旧档、无法解析或不识别的版本显示“未分级”。不查询当前行情倒推旧等级、不修改旧档、不改变表结构。

<a id="backtest-replay"></a>
### 回测复跑与存档对照

按 [ADR-039](../DECISIONS.md#research-time) 比较本地模型重建。只验证记录范围内的输入和结果是否一致。原行情被更正后，摘要能定位变化，无法还原旧价或旧程序。版本指声明的引擎版本和运行库版本，不证明源码相同。保留单份行情，不自动重算、覆盖或补签旧记录。

- `run_backtest` 开始时复制参数和完整 `BacktestConfig`，保留运行时 `engine_version`。有曲线的结果由 `src/research_trace.py` 生成 `replay`，随 `saved_params()` 写入原 `strategy_runs.params_json`。版本 1 含 `version, strategy, parameters, runtime, days, curve, buys, skipped, open_positions, metrics, id`。其中 `parameters` 为选股参数名，取值与配置仍在外层。运行环境依次为 Python、DuckDB、pandas、NumPy。摘要用于本地变更检测，不能作为来源认证。
- `days` 以模拟日为键，按固定顺序存六项摘要。分别覆盖行情及窗口和开盘限幅、其余证券与行业题材面板列、市场及前日情绪、截取前的全部有序候选、当日模拟买卖和新增跳过数、现金与持仓数及净值曲线。买卖含方向、时段、代码、信号日、股数、滑点后价格与费用。仅计既有引擎的跳过分支。期末未平仓计入买入和盯市，不增加平仓笔数。仅有名单的日期保留在独立的 `evidence.days`。不把分级、展示时附加的概念标签或全库更新时间当作交易输入。
- 按日复用同次查询和计算结果，数据帧按列名排序、行序保留，数值按小端双精度并统一缺失值，文本和结构使用有序键 UTF-8 JSON。摘要为 16 字节 BLAKE2b 的十六进制表示。`curve` 对应 SQLite 保存的曲线字段，`id` 校验原参数与不含自身的运行摘要，不含随机记录号和创建时间。读取时还核对库中策略、日期、曲线和五项汇总。旧档、校验不符和未知版本不可对照。
- `load_strategy_runs` 可用 `include_curve=True` 一并返回曲线用于复核。工作区按 `created_at DESC, rowid DESC` 取最近 20 条，以完整 `run_id` 定位。目录与保存响应中的记录新增 `run_id, comparable`，可核对记录另有 `open_positions`，返回的参数文本省略内部复跑摘要。
- `POST strategy-backtest` 除原请求外可单独传 `run_id`。服务端使用存档配置、当前引擎和当前本机数据，重新核对注册模型、参数范围、日期覆盖与交易成本默认值。不能混入表单参数。成功响应增加 `execution_note` 和 `comparison`（常规运行为空），保存仍须本次令牌并新建记录。复跑不触发探测或通知。
- 常规回测和复跑均在报告组装、JSON 与 UTF-8 校验通过后替换服务内的单份结果。探测响应也要先校验，再写信号。网络中断时交付情况仍需核实。`strategy-save` 成功写入即消费令牌，若随后刷新目录失败，返回 `saved=true`、`run_id`、`catalog_available=false` 和占位 `runs=[]`，客户端重新读取 `strategies` 核对目录。正常回执省略该可选标记。
- 只读 `POST strategy-compare` 传不同的 `before, after` 记录号，仅查原存档。记录移出列表返回 `409 changed`，缺复跑依据或原配置无法复跑返回 `409 invalid_archive`。对照结果为 `same, summary, changes, groups, first_date, review`。变化值列出 `label, before, after`，差异日期组列出 `label, dates`。按日期交集逐项比较，两边独有日期单列。无逐日差异时首日为空。[操作复核](#comparison-review)另列首次操作分歧。发现变化只说明差异所在，不能认定因果。

<a id="metric-display"></a>
##### 回测指标的样本依据与展示

原 `metrics`、SQLite 指标列、交易计算及 `eod-v3` 保持不变。运行摘要 `replay.version=2` 在版本 1 基础上增加参与摘要校验的 `sample`，只保存统计所需的计数和状态。版本 3 另存[执行过程](#execution-events)。无净值曲线时仍不可保存。

- `wins, losses` 分别为同次计算中已平仓净盈亏严格大于、严格小于零的笔数。平手计入已平仓分母。两者非负且合计不得超过 `trade_count`。胜率沿用盈利笔数占已平仓笔数的一位小数百分比。盈利因子为正净盈亏合计除以负净盈亏合计绝对值。无亏损时原计算有盈利填 99，否则填 0。展示根据分母判定，保留有亏损时的真实 99 或 0。
- `sharpe` 复用原计算条件。权益日收益少于两条时为 `short`，其余标准差未超过原 `1e-9` 条件时为 `flat`，可算为 `ok`，可算的零保留。夏普与复合年化沿用 242 日折算，默认收起。年化的样本长度来自实际模拟日，不按证据日、自然日或平仓笔数外推。
- `src/research_metrics.py` 的 `metric_display(trace)` 由工作区和存档对照复用。`strategy-backtest`、`strategies` 及 `strategy-save` 的记录在原数值外增加 `metric_display`。含 `days` 和 `win_rate, profit_factor, avg_return_pct, avg_holding_days, sharpe_ratio, annualized_return_pct` 的展示文本。零平仓时前四项标为暂无平仓样本，保留期末估值、收益和回撤。无有效摘要的存档仅返回 `days=null` 和待核的胜率、盈利因子，保留旧数值供核查。
- 有效版本 1 仍可复跑、对照。胜率只标平仓数，不倒推盈利笔数。无法消歧的盈利因子 0 或 99、夏普 0 标待核。新旧档只比较共同留存信息并注明限制，不用最新行情回填。版本 2 对照可区分相同原值下不同的计算条件，年化和夏普变化行含 `derived=true` 与各自模拟日数，默认收起。原有六类逐日摘要和首个差异日规则不变。
- `BacktestResult.trades` 与回测响应 `rows` 的已平仓行增加 `entry_reference, exit_reference`（当时取用的开盘或收盘行情，元/股）与 `entry_slippage, exit_slippage`（参考价 × 滑点基点数 / 10000 × 股数，按单边整笔取分）。原 `entry_price, exit_price` 仍为含滑点模拟单价，显示三位小数。净盈亏沿用完整计算精度及费用，不二次扣除滑点。参考价不从已舍入价格还原，不证明当时能够成交。

<a id="execution-events"></a>
##### 回测执行过程与主动保存

`run_backtest(..., *, record_events=True)` 在模拟判断发生时由 `src/research_events.py` 顺序记录。关掉记录用于离线对照，产生版本 2 摘要。开启时 `replay.version=3` 增加纳入原摘要校验的 `events`。交易、指标、跳过次数和六组逐日摘要计算不变。原对照仍按既有摘要和指标核对，不声称两个事件列表完全一致。

- 每日限已有排序前 `2 × max_positions` 的候选。保留名次、代码、信号日与策略理由。可选理由缺失时成交明细留空，过程只列名次，不影响买入判断。理由超过 512 字符时在过程里保留前 512 字符并标明截短。未入执行范围的股票不逐只写排除原因。
- 按模拟顺序记录开盘退出、开盘入场、收盘模拟退出、盘后候选及信号日收盘价对照、日终估值。开盘不使用盘中结果。收盘价对照仅供事后评价。成交列参考价、股数与费用。到期前、涨停续持、退出受阻分别记录。持仓估值标明当日价、上次有效收盘及来源日、或回退含滑点买价。
- 仅原引擎增加跳过数的分支记 `skip`。仓满后剩余候选、已持有及收盘价对照无有效价格记 `unused`。区间末尾单列尚未到开盘的信号和期末持仓，不强制平仓，不计跳过。延长样本时对照原事件前缀，排除原区间的结束标记。
- `events={count,payload}`。每条按事件日、时点、代码、信号日、处理、说明排列。每 512 条一块，UTF-8 JSON 经 zlib 压缩后存为 Base64 字符串数组。展开时单块解压上限 4 MiB，核对区块、事件日期顺序与信号日、候选去向总数、跳过、买卖与期末持仓数。出错不显示部分记录。未压缩的底层行情和完整面板不另存。
- 本次回测与复跑只在运行结果中保留过程。沿用原使用统计，统计不含事件内容。显式保存随 `strategy_runs.params_json` 同行插入，无额外表或后台写入。目录、回测与保存回执只增加 `event_count` 摘要，参数展示不暴露载荷。`strategy-save` 另返回实际新建的 `run_id`。旧版 1、2 可复跑，原档不补造。
- 本机只读 `POST strategy-events` 传本次未保存结果的 `token` 或最近 20 份中一份完整 `run_id`，二选一。可选 `code` 为六位数字，`day` 为事件日 YYYYMMDD，空串表示全部。先筛选再按 `offset` 分页，默认 0，须为 80 的非负整数倍。记录有效时返回 `recorded=true,total,offset,size,rows`，每页至多 80 条，行含 `date,phase,code,signal_date,action,detail`。未留存仅返回 `recorded=false`，已记录且无事件时为真且总数为零。
- 查询不消费令牌，不查询当前行情、不复算、不发通知。令牌被替换、保存后再用原令牌或存档移出列表返回 `409 changed`，无效摘要或无法解读过程返回 `409 invalid_archive`。按块校验至末尾，只保留匹配页。参数展示只传标量与经核对的选股依据字段，不透传未知嵌套对象。参数损坏无法编码时仅将本条展示参数置为空对象，保留存档原文。

<a id="comparison-review"></a>
##### 存档对照与复跑的操作复核

- 工作区使用 `src/research_comparison.py`。只读存档对照和按原配置复跑的 `comparison` 都提供 `review`，不改变存档版本。字段 `input_date, candidate_date` 分别是共同模拟日中前三组输入、第四组有序候选摘要首次变化日，无变化为空。选股证据单独核对，旧有 `first_date` 仍取所有日期分组的最早一天。
- `process` 和 `status` 表示过程核对状态及说明。区间或模拟日集合不一致为 `unaligned`，不配对操作，`account` 为空。日期对齐但一侧为版本 1、2 时为 `missing`，只核对共有摘要。版本 3 由 `iter_events` 分块展开，按时序核对候选去向、持仓判断、估值及期末状态。重复键、断链或坏块为 `invalid`，不返回部分分歧，`same=false`。其余为 `checked`，包括零事件。已核对的操作类型分歧也使 `same=false`。
- `decision` 为空或含 `date, phase, signal_date, code, count, before, after`。按执行日依次核对开盘退出、开盘入场、收盘退出、信号日收盘价对照。各环节按信号日和代码配对操作类型。只改排序、说明、价格、股数或估值不算操作类型改变。同一环节并列差异计数，按信号日、代码取第一例。两侧含 `action, label, detail, later`，单边缺失的操作为空，不能推断跳过。后续仅列同一信号每类操作的首次记录，略去未到期和逐日估值，行含 `date, phase, action, label, detail`。完整记录仍查[模拟过程](#execution-events)。
- `account` 使用两边存档的账户累计收益率，对照减基准，单位为百分点，含未平仓估值。`evidence` 列双方选股证据天数。`limits, questions` 为解释边界与待核问题列表。只按事件字段和原摘要核对，不从文字解析交易金额，不把账户差额拆给某笔交易。
- `finding` 默认空文本。仅在选股依据均为当日支持、证据和运行条件除涨停续持外相同、所有输入及候选摘要一致、分歧前买卖与账户摘要一致、同一信号同次开盘买入、双方各买入和平仓一笔，首次分歧恰为原定到期日收盘模拟卖出与涨停续持时，按两组期末权益（分）核对“到期当天涨停，续持每笔都能保住到期退出收益”。按实际模拟日序号，原定到期日等于次日开盘买入日加 `hold_days`，双方退出受阻后才出现的涨停不纳入。续持组较低即为该说法的模拟反例。正例不能证明普遍有效。交换顺序不改变此判断。无实盘成交、因果、交易优劣或长期优势判定。

#### 3.5.15 数据同步与任务、使用频次与设置

工作区 `GET sync-info` 返回双库覆盖、缺口、三个初始化包和预设。`GET sync-current` 返回本服务最近任务与日志保存失败标志，轮询不计频次。`POST sync-launch` 按服务端任务名校验字段。除单股日线外还须传会话直连布尔值，单日、分钟和自定义任务分别附日期、天数和受限参数。任务管理器持有配置指定的双库锁，拒绝并发。入队仅返回任务号，刷新单日须核对 `synced_dates` 后再刷新归因。`POST sync-history` 只读筛选类别、完成或失败、20/50/100 条。导出与页面共用受控投影。原始异常与警告不下发。

<a id="range-backfill"></a>
**盘中保护与历史数据回补**

- `sync-info.clock` 提供上海时间的 `today,earliest,upper,daily_ready,refresh_in`，前三项为八位日期，最后一项是距下次日期或收盘边界的秒数。工作区每日快同步及完全相同的自定义参数在周末或 15:00 前返回 409 `daily_unavailable`，不提交任务。其余时间冻结当日为目标，仍由管线确认交易日。节假日和来源未就绪不保证可取。
- `POST sync-backfill-plan` 只收 `start,end,direct`，前两项为 YYYYMMDD，末项为布尔值。仅手动预览联网，核对新浪与 BaoStock 日历、期末沪深股票名单和上市日期。范围从上海当日往前 30 个自然日到最近允许收盘的自然日，含两端。预览不建库、不写数据、不记频次。返回原参数、交易日 `dates`、逐日缺失或无效日线股数 `daily`、待补盘后日 `snapshots`、保留待核日 `protected`、需重建情绪的日期 `rollups` 以及绑定日期、股票范围和准确缺口的 `revision`。停牌计作有记录。上证收盘无效、四池数量不符或残留明细不自动覆盖。
- `POST sync-launch` 的 `task="backfill"` 只接受最近一次有缺项预览的 `start,end,direct,revision`。同一服务接受新预览后旧范围失效。越界或日期倒序返回 400 `backfill_range`。缺库、空交易日、日历冲突、无法预检、版本变化、写入冲突均拒绝执行。任务类型 pipeline，来源 workspace_backfill。双库预留内重查版本，不一致记 `backfill_changed`，必须重新预览。入队后依次补日线与情绪、盘后四池与上证快照。日线未完成则保留有效批次并暂停盘后。只读股票目录由 `sync_stock_meta(persist=False)` 返回。`sync_baostock_history(confirmed=...)` 只接受服务内部的 ConfirmedWindow，不推进全局断点，只补新代码。缺口可能影响后续连板标签和情绪，预览明示后续日期，按受影响股票校正标签，`rebuild_historical_emotion(only_dates=...)` 只替换列出的日期。回补在首次写价前记待重建日，续跑包含该日即可恢复。`sync_trade_dates(missing_only=True)` 事务内再次保护明细，禁用强制刷新及归因。入口不刷新异动缓存、概念、波段、成交或分钟线。
- 独立维护函数 `backfill_concept_daily(db_path, days)` 供已核实日线的同步任务使用。仅按历史可得成员补全空白日，沿用既有标签，不执行噪音规则重分类，已有任何行的日期整日跳过。返回新增日期，覆盖和成分仍需另行核对。
- 任务标题与脱敏历史只投影校验过的起止日。盘后补录中途发生异常时，保留此前已保存日，当前及后续未确认日标待核。刷新状态或其他任务完成会使预览失效，手选区间保留。内部 `_publish_daily_dates` 在同一事务内提交两张定日汇总，定向恢复必须同时匹配输入凭据与原行，回读核对后提交，保留待重建标记。

<a id="stock-daily-sync"></a>
**单股日线补齐**　[ADR-042](../DECISIONS.md#adr-042) 保留手动入口。工作区沿用同源、请求头、配置配对和禁写目录检查。图表 GET 不触发预览、排队或联网。

- `POST sync-stock-plan` 仅收 `code`，限六位 ASCII 数字且通过既有沪深 A 股数据源校验。只读预览不建库、不记使用频次。返回 `code, start, end`，日期为 YYYYMMDD。按该股本地末日往前 35 个自然日至执行日，无记录时往前 1098 个自然日。预览与看图日期独立。代码不支持返回 `unsupported_stock`，无法核查本地范围返回 `stock_window_unavailable`。
- `POST sync-launch` 的单股分支仅收 `task="stock", code, start, end`。后端重算范围，不接受自选窗口、来源或周期。预览过期返回 `changed`，占用拒绝入队。任务类别 `single_stock_kline`，来源 `workspace_stock`。持锁后再次核对配置及范围，沿用 Baostock 独立套接字日线会话。无批量任务、分钟线、成交、波段或情绪重算。
- `src/kline_engine.single_stock_window(code, db_path)` 返回默认起止日。`sync_single_stock_recent_bars` 新增可选关键字 `expected_window`，保留原二元组返回。复用历史同步的前序连板和本股缓存标签衔接，价格只覆盖返回行。以 `kline` 保留来源，写入行、需要更正的尾部标签、历史可得性与该股断点在同一事务提交。空返回不推断点，断点只向实际返回的更晚日期推进。
- 单股写前核对游标尾页和正常交易日开收盘价是否位于高低价区间。按图表的已知市场日期并集，核对窗口前序、窗口内及缓存尾段至本股已有或本次返回的较晚末日。准备推进断点时还须从旧断点核对，不能由较新的快照跳过中间缺日。已知停牌算有记录。明确缺行以 `SingleStockGap` 中止本次写入，任务投影为 `history_gap` 并附缺日。未取得完整交易日历时不能推断上市前或最后一根之后的交易状态。
- 从任意弹窗确认提交时起，本标签页按股票代码暂停叠加这只股票的 T+1 测算线。跨页、换日、重开或未确认写入结果时仍保留限制，避免把缓存测算叠加在新行情上。仅保存在页面内存，任务结束后保存编辑并刷新浏览器页面再核对。
- 当前任务和历史投影中，已核对的单股成功步骤附 `daily_write={rows,through}`。行数包括覆盖和标签更正，末日为实际返回末日。空返回为 0 和空串，并给出告警。该字段不代表净新增或区间齐全。按提交的任务号核对完成结果，缺回执或仅启动记录时保留待核。写入后仅重读当前弹窗同股同复盘日的本地图，按原日截断。

- 同步页预设、初始化包及自定义批量任务暂停下载 5 分钟线。旧客户端提交 `custom` 且 `sync_5m=true` 时拒绝入队。独立 `minutes` 保留手动入口，已有缓存仍可读。
- 任务投影 `partial_write` 表示失败任务中有步骤写入证据或已有计数增长，和历史日志解析不完整的 `partial` 分开。步骤 `issue` 只取空串或受控代码。预检可返回 `preflight_failed`、`later_data`、`history_busy`，日线和概念可返回 `history_busy`、`history_gap`、`history_incomplete`、`source_unavailable`、`f10_incomplete`，依赖未满足用 `history_blocked`、`concepts_blocked`。盘后可返回 `date_mismatch`、`eod_incomplete`、`qfq_incomplete`、`index_incomplete`。布尔字段 `index_incomplete` 与 `qfq_incomplete` 独立保留。盘后 `missing` 合并错日和其他失败日期，`mismatched_dates` 仅含来源错日子集，两者仅保留合法日期。原始报错不进入投影。

`POST usage` 按包含今日的 7/14/30/90 个自然日只读聚合，在同一只读事务中汇总页面、操作和总数。返回页面分布、最多 25 项操作及配置概览。仅在已有使用表时尽力记录切页 `usage-view` 和工作区关键操作，首页加载和自动轮询不记。`usage-clear` 需显式确认，仅清全部窗口的使用记录。网络选择仅在当前标签会话生效，不修改配置。

#### 3.5.16 归因纠正与工作区入口

<a id="classic-read-only"></a>

工作区 `POST correction-read` 按 `date, code` 核对指定交易日涨停池，返回原题材、当前人工纠正及版本。`correction-save` 附 `topic, correction, revision`，事务内检查日期、代码与版本，值留空清除已有纠正，追加原历史，不改变行情、盘后来源或长期概念。工作区写入要求配置库路径匹配，历史损坏时拒绝覆盖。

按 [ADR-045](../DECISIONS.md#adr-045)，兼容页和无构建产物时的回退页仅供查看。原 `POST /api/attribution-corrections` 返回 HTTP 410 和 `{"error":"classic_read_only"}`，即使附带版本也不处理纠正或清除。`/healthz` 仅列出可能写入的操作。浏览器同源，私有响应不缓存。

#### 3.5.17 入库日期、摘要与样本核查

- `GET /api/v1/market-context?date=D` 返回 `kind=market_context_readonly, schema_version=1, read_only=true, trade_date, status, home, navigation, pool_issues`。空日期取最新合法汇总日期，明确传入时只查当天。状态为 ready 或 missing。无效日期返回 400。只读 SQLite，不计算个股异动、波段和概念。首页响应也提供下列两个字段。
- `experience_context.read_snapshot`、`experience_readonly.day_from_reader` 增加仅限关键字的 `context_only=False`。精简接口传真，核对同日摘要、四池和昨连样本，跳过周期、晋级、归因及前日对照，`read_snapshot` 的第二项返回 `None`。首页仍取完整数据。
- `navigation.previous/next/latest` 是汇总表中合法的八位日期，缺项为空字符串。入库间隔不证明交易日历连续。`pool_issues` 核对涨停、跌停、炸板、昨涨池的原始明细和汇总条数及昨连样本数，独立于筛选。缺代码列的池不可用。昨连有效样本与已知汇总数量冲突时标待核，首页与简报同样仅校验相应板位的晋级标志和涨跌幅，无有效样本时不报告断板重挫家数。历史题材阶段只使用起点不晚于所选日且终日为该日的波段记录。

#### 3.5.18 本机预案与次日核对

- 沿用 3.5.11 的私有接口保护及双库配对。仅在简报页加载 `GET /api/v1/journal/plans?date=D`。返回 `kind=plans, today, previous`，上一入库日不存在时 previous 为 null。每本包含 `date, next, revision, schema_version=1, items`。日期和预案编号锁定原文，未保存内容仅暂存于当前标签页内存。补录中间日期时，旧核对保留原日期，未提交的核对可找回。
- `POST /api/v1/journal/plan` 只接收 `date, source, revision, change`。同日追加 `change.plan`，必填动作 action（空仓、买入、卖出）、标的或范围 subject、市场判断 market、理由 reason、可观察的失效条件 invalidation。核对时 source 必须是上一入库日，change 包含原 id、手动确认次日的 `next_confirmed=true` 与 notes。判断 judgment、参与机会 opportunity、执行 execution、结果 outcome 至少一项有内容，各字段上限 2000 字符，空项待核。成功返回 `kind=plan, status=saved, trade_date, source, id, revision`，过期版本或日期关系改变返回 409。禁止自动确认、评分和交易。
- `<data_dir>/review_reports/YYYYMMDD.plans.json` 保存版本 1、原日期和条目列表。每条有 id、上海时间 at、plan 和追加的 reviews（day、at、notes）。跨日补记单独提示。修订号是确定性 JSON 的 SHA-256。与下节进度文件共用 `src.review_files` 的本机普通文件检查、1 MiB 限制、临时文件校验、原子替换及回读，损坏时拒绝覆盖。预案与草稿各用自己的跨进程锁，保留 .sync.lock 文件，锁随句柄关闭释放。

#### 3.5.19 按交易日补跑

- `python -B -m src.review_automation --start YYYYMMDD --sync` 明确授权后才执行。上海时间 15:35 起纳入当日，交易日历必须覆盖起止边界。逐日串行复用[快同步](#quick-sync)。核对本次任务号、四步回执、目标日及日志，生成草稿前持双库锁复查汇总、上证、监管指数、日线和概念日表。仅本地归因失败允许保留行情草稿并报告告警。缺成交保持待核，不取新成交或分时，不外发。
- `<data_dir>/review_reports/YYYYMMDD.automation.json` 保存 version=1、day、双库路径摘要 stores、stage、本次 job、历史 prior_jobs、issues 和草稿输入摘要 revision。运行目录锁覆盖日历和补跑。syncing 或 blocked 不自动重试，查明原因后可加 `--retry YYYYMMDD` 限定单日。synced 只接续草稿。done 检查现有草稿，正常时跳过，人工更新保留，归因失败可显式重试。正常返回 days 与 imported_trades=false。配置、运行锁或日历检查失败返回 status=not_verified 与 imported_trades=false，不含 days。未核实或本轮归因失败返回非零。任务脚本默认仅预览。

#### 3.5.20 多题材只读比较

- `GET /api/v1/topic-study?date=D&mode=groups|paired&target=` 由用户手选口径。返回 `kind=topic_study, schema_version=1, read_only=true, trade_date, mode, target, next, status, rows, groups, pairs, missing`。状态为 ready、missing、unverified、changed 或 unavailable。target 留空时不查结果。用户确认下一交易日后方传该日期，必须与下一入库日期一致。日期发生变化要求重新核对。
- 仅用 D 日收盘后留存且总数一致的涨停池。归因必须有来源、同日取证和入库时间，状态为 available 或 post_close，后者要求盘后取证，允许同日“YYYYMMDD 盘后”标记。排除改写、晚到及未核来源。不使用当前 F10 或波段倒推历史。对每股排除自身，仅统计有其他同题涨停股的归因，支撑代码集合相同的组只计一次。无归因为 null，能够核对但没有同伴为 0。
- groups 按板位和组数分层。paired 在同板位内按多组股流通市值、代码升序，逐只匹配市值绝对差最小的单组股，同差按代码，不放回。先配对再取结果。次日汇总须同日收盘后留存，昨涨池数量、昨日板位及正成交额须可核。晋级还要核对次日涨停池总量、板数与标志。正换手率仅为配对模式下的关注度代理。两项指标分别只纳入双方可核的配对。缺证不计失败，不生成信号或改变评分。

### 3.6 项目级 Codex 岗位（公开配置）

仅 `.codex/agents/` 下的 `relay_pm.toml`、`relay_engineer.toml`、`relay_journal.toml`、`relay_sync.toml` 和 `relay_qa.toml` 纳入工程精确路径白名单。文件名与 `name` 一致，`description` 说明用途，`developer_instructions` 约束任务和交接，`features` 仅可关闭能力。不改变主写登记、角色授权、客户端信任或模型。五岗均只读返回给父会话。

`python -B -m scripts.agent_coordination roles [岗位名] [--id 需求编号]` 是本机只读检查。输出 `profiles` 含 name、role（对应业务分工）、description 和 access（固定 readonly）。指定需求时仅附 `request` 的 id、source、stage、kind、priority、blocking，不回传自由文本、身份、票据或工程登记。缺失、损坏或不符合约定时报错，禁止将结果视作已调度的证明。参见[岗位使用与验证](NATIVE_AGENTS.md)。

---

## 4. 核心 Python 数据模型 (`@dataclass`) 清单

| 模型名 | 定义位置 | 核心字段与职责 |
| :--- | :--- | :--- |
| `ReviewReport` | `src/review_report.py` | `status` 与按 §3.3 顺序排列的 `sections`（标题、正文对）。仅 `ready` 携带正文、原稿指纹 `revision` 和核对后的 `trade_date`。 |
| `ReviewDiscussion` | `src/review_discussion.py` | §3.3.1 的 `status, revision, draft, trade_date, source, thread, questions, decisions, events, current, next_question, omissions, stage_end`，仅 `ready` 携带讨论内容。 |
| `LocalConfig` | `src/config.py` | `repo_root`, `venv_python`, `data_dir`, `market_db_path`, `history_db_path`, `log_dir`, `forbidden_legacy_paths`, `bypass_proxy`, `git_push_proxy`, `git_safe_directory`, `git_remote_name`, `git_default_branch`, `webhook_url`, `config_file`, `config_loaded` |
| `SyncResult` | `src/sync.py` | `synced_dates`, `skipped_dates`, `warnings`, `failed_dates`（抓取或保存前检查失败的日期，属于跳过日期的子集。已有记录的正常跳过不在此列） |
| `ConfirmedWindow` | `src/history_sync.py` | `meta`、`window`、`holes`、`rollups`，仅在服务进程内绑定复核后的期末名单、日线窗口、逐股缺口和允许更新的汇总日期。 |
| `HistorySyncReport` | `src/history_sync.py` | `total_stocks`, `synced_stocks`, `skipped_stocks`, `bars_written`, `rebuilt_days`, `errors`, `missing_dates`（全市场逐日缺口），`fetched_rows`, `overlap_rows`, `stopped_early` |
| `DailyWindow` | `src/daily_coverage.py` | `days` 是有序开市日，`starts` 为末日名单内每只股票的应核起日。 |
| `HistoryTraffic` | `src/sync_meter.py` | 阶段内的 BaoStock `received`、`sent`、`requests`、`connections`、`timeouts`、`measured`、`incomplete` 和 HTTP 计数器 `http`。仅持久化数值和计量状态。 |
| `SmartRecovery` | `src/daily_coverage.py` | `first_target` 与 `target` 限定需复核的智能批次，`earliest` 是最早需重算日，`missing` 仅列复核仍缺的交易日和代码。 |
| `DailyBarsGapStatus` | `src/history_sync.py` | `target_date`, `duckdb_max_date`, `bulk_max_date`, `gap_trading_days`, `missing_dates`, `stock_meta_count`, `daily_bar_stock_count`, `latest_day_coverage`, `today_covered`, `needs_manual_backfill`, `suggested_backfill_days`, `strategy_tier`（离线优先日K断档诊断） |
| `DailyTxSyncReport` | `src/history_sync.py` | `target_date`, `quote_date`, `skipped_reason`, `total_universe`, `fetched_quotes`, `active_written`, `suspended_written`, `bars_written`, `checkpoints_advanced`, `checkpoints_held_due_to_gap`, `meta_bootstrapped`, `rebuilt_days`, `errors`。`failed` 对批次错误、空快照及非盘中跳过返回真。 |
| `SmartGapSyncReport` | `src/history_sync.py` | `target_date`, `strategy_tier`, `gap_before`, `gap_after`, `missing_dates_before`, `missing_dates_after`, `tx_bars_written`, `bs_active_stocks_synced`, `bs_bars_written`, `rebuilt_days`, `needs_manual_backfill`, `suggested_backfill_days`, `warnings`, `errors`, `stopped_early` |
| `ConceptSyncReport` | `src/concept_sync.py` | `total_boards`, `synced_boards`, `skipped_noise`, `skipped_cached`, `total_links`, `rebuilt_rows`, `errors` |
| `Sync5mReport` | `src/theme_engine.py` | `target_pairs`, `unique_stocks`, `bars_written`, `rescored_rows`, `errors` |
| `AnomalyScanResult` | `src/anomaly_monitor.py` | `as_of_date`, `duckdb_max_date`, `qfq_max_date`, `blended_dates`, `has_index_data`, `scanned_stocks`, `near_10d_count`, `triggered_10d_count`, `near_30d_count`, `triggered_30d_count`, `zt_tomorrow_trigger_count`, `alerts_df`, `badge_map` |
| `StockKlineBundle` | `src/kline_engine.py` | `code`, `name`, `industry`, `board`, `limit_pct`, `bars`, `local_max_date`, `data_max_date`, `as_of_date`, `missing_trade_days`, `live_bar_used`, `freshness_note`, `concept_tags`, `anomaly_info`, `waves`, `executions`, `round_trips` |
| `ImportParseResult` | `src/trade_importer.py` | `records`, `skipped_rows`, `warnings`, `detected_columns` |
| `ParamSpec` | `src/strategy_contract.py`（`src/strategy_engine.py` 兼容导出） | `name`, `label`, `kind`, `default`, `min_val`, `max_val`, `step`, `help_text` |
| `BacktestConfig` | `src/strategy_contract.py`（`src/strategy_engine.py` 兼容导出） | `start_date`, `end_date`, `initial_capital`, `max_positions`, `entry_mode`, `exit_mode`, `hold_days`, `keep_holding_if_zt`, `max_open_gap_pct`, `commission_rate`, `min_commission`, `stamp_duty_rate`, `slippage_bps` |
| `BacktestResult` | `src/strategy_engine.py` | `strategy_name`, `strategy_title`, `params`, `config`, `metrics`, `equity_curve`, `trades`, `skipped_signals`, `availability_note`, [证据分级](#selection-evidence) `evidence`, `engine_version`, [运行摘要](#backtest-replay) `replay` |
| `PipelineOptions` | `src/pipeline.py` | `sync_eod`, `eod_days`, `eod_force`, `history_mode` (`none`/`smart_gap`/`today_tx`/`recent_n_days`/`active_core`/`trades_only`/`full_market`), `history_years`, `history_lookback_days`, `history_repair_gaps`, `history_max_auto_gap_days`, `sync_concepts`, `concept_lookback_days`, `concept_force`, `concept_workers`, `rebuild_waves`, `wave_mode`, `wave_incremental_days`, `sync_5m`, `days_5m`, `refresh_trades` |
| `_PipelinePlan` | `src/pipeline.py` | `stages`, `target_date`, `history_bound`, `calendar`, `closed_dates`。日历预检通过后生成，只供当次执行读取，阶段与日期序列为元组。 |
| `PipelineStepResult` | `src/pipeline.py` | `stage`, `ok`, `summary`, `warnings`, `metrics`, `elapsed_sec` |
| `PipelineReport` | `src/pipeline.py` | `steps`, `warnings`, `errors`, `@property all_ok` |
| `SyncJobSnapshot` | `src/sync_jobs.py` | `job_id`, `title`, `status`, `stage`, `progress`, `detail`, `logs`, `started_at`, `finished_at`, `elapsed_sec`, `report`, `error`, `job_type`, `trigger_source`, `params`, `updates_summary`, `db_delta`, `extra` |
| `JobLogRecord` | `src/job_logger.py` | `job_id`, `title`, `status`, `started_at`, `schema_version`, `job_type`, `trigger_source`, `finished_at`, `elapsed_sec`, `params`, `steps`, `updates_summary`, `db_delta`, `logs`, `warnings`, `errors`, `extra` |
| `MigrationStep` | `src/migrations.py` | `version`, `name`, `compat_class` (`A`/`B`/`C`), `notes`, `apply_fn`（版本化幂等迁移步骤） |
| `SchemaStatus` | `src/migrations.py` | `engine`, `db_path`, `exists`, `current_version`, `target_version`, `table_count`, `migrations_applied`, `is_up_to_date` |
| `DiagnosticReport` | `src/diagnostics.py` | `generated_at`, `sqlite_schema`, `duckdb_schema`, `sqlite_counts`, `duckdb_counts`, `latest_eod`, `kline_fingerprints`, `anomaly_fingerprints`, `dragon_fingerprint`, `warnings` |
| `DataHealthMetrics` | `src/data_readiness.py` | 五维本地库只读健康指标（共 28 字段）：`market_db_exists`, `eod_days`, `eod_min_date`, `eod_max_date`, `trade_executions_count`, `round_trips_count`, `history_db_exists`, `stock_meta_count`, `daily_bar_stock_count`, `daily_bars_count`, `daily_bars_bulk_days`, `daily_bars_any_days`, `daily_bars_min_date`, `daily_bars_max_date`, `rebuilt_emotion_days`, `f10_stocks`, `active_concepts`, `custom_themes`, `concept_daily_days`, `concept_daily_max_date`, `theme_waves_count`, `sustained_waves_count`, `dragon_candidates_count`, `bars_5m_pairs`, `index_days`, `index_codes_count`, `index_max_date`, `qfq_stocks_count` |
| `ReadinessStepStatus` | `src/data_readiness.py` | 多步前置依赖进度项：`key`, `label`, `done`, `current_text`（如龙头雷达 3 步依赖卡点） |
| `ReadinessAction` | `src/data_readiness.py` | 就绪度引导一键补齐动作：`action_id`, `button_label`, `job_title`, `trigger_source`, `options` (`PipelineOptions`), `eta_label`, `adjustable_days_default` |
| `ReadinessHint` | `src/data_readiness.py` | 单视图数据就绪度诊断：`view_id`, `status` (`ready`/`partial`/`missing`), `severity` (`ok`/`info`/`warning`/`error`), `title`, `reason`, `missing_summary`, `recommended_pack_id`, `steps`, `action` |
| `StarterPackSpec` | `src/data_readiness.py` | 同步中心新手 3 档冷启动包定义：`pack_id` (`quick_start`/`short_term_standard`/`full_quant_3y`), `tier_num`, `badge`, `title`, `eta_label`, `summary`, `includes`, `unlocks_views`, `job_title`, `options` |
| `DataReadinessReport` | `src/data_readiness.py` | 全站双库就绪度报告：`overall_stage` (`empty`/`bootstrap`/`starter_ready`/`short_term_ready`/`quant_ready`), `is_cold_start`, `recommended_pack_id`, `ready_view_count`, `total_view_count`, `metrics`, `gap_status`, `view_hints`, `get_hint(view_id)` |
| `MarketBreadth` | `src/market_breadth.py` | 单日只读结果。选择日 `trade_date`，按原始涨跌幅、代码升序的 `declines`、`zeros`、`advances` 各含若干 `(code, pct_chg)`，另计 `excluded_status_count`、`invalid_pct_count`。同日重建家数 `rebuilt_counts` 为 `(上涨, 下跌)` 或 `None`。派生 `sample_count`、`row_count`、`summary_matches`。 |

---

## 5. 外部数据源与核心内部接口契约

### 5.1 合规零成本外部数据源接口
| 用途 | 接口 / 端点 | 消费模块 | 限流与防御约束 |
| :--- | :--- | :--- | :--- |
| 交易日历 | `ak.calendar_trade_date_hist_sina()` | `src/fetcher.py` | 需截断 `d <= today` 且 `09:30` 前不含当日 |
| 涨停/昨涨/炸板/跌停池 | `ak.stock_zt_pool*_em(date)` (东财 `push2ex`) | `src/fetcher.py` | `_verify_eastmoney_qdate()` 要求明确同日，另核明细日期、总数和唯一代码。校验异常、子池失败、超出炸板和跌停池近 30 天窗口均跳过整日。常规同日跌停池仅在成功回执明确返回空池或显式空数据时兼容解析器的空值异常。非空明细解析失败仍拦截写入。历史缺日仅允许按下述独立证据恢复。 |
| 北交所不复权日线佐证 | 腾讯 `proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get` | `src/historical_pools.py` | 仅为缺少本地日线的北交所池内代码串行读取 `day`，限目标日前后各 30 个自然日且不晚于查询日。要求同代码、唯一日期、正收盘和正成交量。不采用前复权价格，不推断停牌，不回写日线。 |
| 大盘与 4 条监管基准指数 | 主源 `ak.index_zh_daily_tx` / 兜底 `ak.index_zh_daily_sina` | `src/fetcher.py`, `src/anomaly_monitor.py` | 禁用 `push2his`；对标 `sh000002`/`sz399107`/`sz399102`/`sh000688` |
| 历史日线 / 前复权 / 5m 线 | Baostock `query_history_k_data_plus` (`adjustflag='3'/'2'`, `frequency='d'/'5'`) | `src/history_sync.py`, `src/theme_engine.py`, `src/anomaly_monitor.py`, `src/kline_engine.py` | 通过 `baostock_session` 仅对 SDK 连接设置 15 至 20 秒超时，保持进程默认值不变，退出时注销并关闭连接。 |
| 盘后复盘按需 1 分钟线 | 新浪 `quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData`，`scale=1` | `src/review_intraday.py` | 近期滚动窗口，按目标日过滤。仅传行情代码和行情参数，独立 Session 遵循代理配置，有限超时。详见 [§3.4](#review-intraday)。 |
| 当日实时收盘/单股与全市场 OHLCV | `https://qt.gtimg.cn/q={sh/sz}{code}` | `src/common/tx_quotes.py` (`anomaly_monitor.py`, `kline_engine.py`, `history_sync.py`) | 独立 `requests.Session()`（`trust_env = not bypass_proxy`）；全市场批同步每批 60–80 股 + 15:00/报价时间戳收盘守卫 + `volume<=0` 停牌零价守卫；K 线单股仅在 `len(missing_days)==1` 触发，超时 `(1.5, 2.5)` |
| 现代概念多标签 | `emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax` | `src/concept_sync.py` | 仅取 `IS_PRECISE is not None`；禁用 `push2` 概念分页 |

### 5.2 核心跨模块公开接口约定

<a id="source-launch"></a>
**Windows 源码启动**

- 按 [ADR-047](../DECISIONS.md#adr-047)，`run.bat` 使用 `scripts/source_launcher.py`。无参数检查本机配置和 React 构建，成功后启动回环 18765，绑定成功才尝试打开浏览器。`--check` 仅核对配置与构建，不安装、不监听。其他用户参数（包括旧入口）在安装或启动前拒绝。若没有项目环境，首次启动使用 Python 3.10+ 建立 `.venv` 并安装 `requirements.txt`。不覆盖已有环境或自动切换界面。
- 沿用 `load_local_config` 及其环境变量。显式配置缺失、配置无法解析、双库路径相同或通过硬链接指向同一文件或数据路径命中禁写目录时停止。新版绑定前核对处理器、工作区启动配置与预检结果一致，再执行路径检查。无需迁移，回退先停止原实例。
- `npm run build --prefix frontend` 在 `frontend/dist/relay-build.json` 生成 `{version: 1, source, assets}`。两项摘要各将相对路径按 ASCII 排序，使用正斜杠，逐个拼接路径、NUL、文件原字节 SHA-256 小写十六进制和 LF，再取整体 SHA-256 小写十六进制。输入为前端首页、package.json 和锁文件、Vite 配置、三个 tsconfig 文件及 src 下 TS、TSX、CSS。构建前后须一致。输出为构建首页和 assets 下全部 JS、CSS，含延迟加载块。输入或产物变动须重建。摘要用于检查同一份可信源码的构建一致性，不能证明来源可信。
- `scripts.experience_frontend.run_server` 新增仅限进程内的可选关键字 `checked_config` 和 `checked_assets`。源码启动器传入配置及校验后的资源字节，固定到该次服务，禁止额外文件和映射。显式 `?classic=1` 仍可查看兼容页。开发服务不传这两项时保留原回退。轻量包沿用独立清单，不依赖源码启动器。

<a id="light-package"></a>
**Windows 轻量包**

- 在已核对的公版工作树运行 `python -B -m scripts.build_light`，可加 `--offline` 强制 npm 只用缓存。需要 Git、Node.js 和 npm。按固定清单、Git 已跟踪的运行源码和公版空扩展指纹取材。读取当前工作区内容，维护者仍须检查差异。可入包的未跟踪源码必须逐个复核，并在 `--include-reviewed` 后完整列出相对路径。独立目录中按锁文件安装、做类型检查并构建，不复用原 dist 或本机配置。输出到忽略目录下新的 `.agent-local/light-*/relay-light.zip`。不发布，不携带解释器、虚拟环境、数据库、私有扩展或 node_modules。
- ZIP 根包含 `start-light.bat`、[使用说明](LIGHT_INSTALL.md)、许可证、运行源码与前端构建输入。构建时将说明重命名为 README。根目录 `light-manifest.json` 是包内运行源文件、依赖表及前端产物的相对路径到 SHA-256 十六进制摘要的映射。所有列出的文件及首页引用在启动前校验，失败不启动兼容页。清单不提供来源认证。
- 在包根双击或运行 `start-light.bat --check`。启动器调用 `python -I -B scripts/light_launcher.py`。常规路径持有 Windows 文件锁，首次在 `venv/relay-light` 安装 `scripts/requirements-light.txt`。环境标记绑定依赖表和解释器缓存标签，安装且运行时导入、公版资源和配置检查成功才写完成值。`--check` 不启动 HTTP，`--repair` 重跑准备。`--runtime` 只消费已具备依赖的解释器，跳过环境管理和锁，与 `--repair` 互斥。调用方负责该运行时的分发和单实例管理。外部数据、配置覆盖变量或配置解析失败阻止启动。
- 创建环境和锁之前先读取本机配置，拒绝安装目录与数据、禁写目录重叠。重建或续装前递归核对环境中已有文件，发现链接或重解析点时停止。安装或检查中断返回非零，不记为成功。无配置的首次引导仅依赖标准库，使用包根配置的 Python 3.10 还需能解析 TOML。
- `scripts.experience_frontend.run_server(host, port, db_path, history_db_path, *, open_browser=False, checked_assets=None, checked_config=None)` 延续本机绑定。轻量版默认监听 `127.0.0.1:18765`，绑定成功后请求打开浏览器。引导脚本可指定 `--port`（0 表示自动分配）或 `--no-browser`。不自动迁移、导入或同步。源码和轻量包均检查双库硬链接同址，启动时传入预检配置并在监听前复核。服务创建时按同一份配置绑定默认双库，监听前核对处理器和工作区启动配置一致。仅独立的阶段 14 副本保留旧版启动参数。

<a id="module-boundaries"></a>
**历史库、研究与账本的依赖方向**

- `src/storage/duckdb_connection.py` 管理按文件复用的锁、连接、占用异常和同步请求内的只读句柄。版本检查与历史证据读取使用该层，不调用初始化。建表、迁移和成功初始化缓存归 `duckdb_core`。原 `history_store` 和 `duckdb_core` 连接入口共享底层实现，请求内的只读操作各用独立游标。
- `src/strategy_contract.py` 定义 `ParamSpec`、`BaseStrategy` 和 `BacktestConfig`，`strategy_engine` 继续导出相同类型。策略注册和存档配置还原不加载模拟引擎。`research_trace.RunTrace` 在模拟期间收集证据，`research_runs` 继续导出该类，负责存档读取、对照和复跑配置校验。沿用原引擎标识和存档版本。
- `src/trade_matching.py` 仅用传入的流水和上下文进行 FIFO 匹配、买卖诊断和统计，逐笔证据复用同一匹配函数。`trade_ledger` 读取历史、关联卖出后数据、检查批注归属并在原事务中替换回合。`trade_analytics` 保留匹配、诊断、统计和 `refresh_trade_round_trips(db_path, history_db_path) -> int` 入口，刷新交给 `refresh_ledger`。卖出后的数据只作事后分析。

<a id="tzzb-reconciliation"></a>
**账本同步只读检查**　[交割单同步技能](../.agents/skills/sync-tzzb-trades/SKILL.md) 调用 `src/tzzb_reconciliation.py`。两个函数仅查询传入的 SQLite 连接，不请求账本、不写库。库表和成交哈希均无账户字段，调用方须先核实本库与本批来源均属同一账户。仅 `same_account=True` 可继续，其他情况仅分来源核对。

- `money_history_start(conn, *, same_account, end_date, requested_from=None, covered_through=None, agreed_from=None) -> str` 返回含首日的查询起点。日期为有效的八位 `YYYYMMDD` 字符串。用户明确指定的起点优先。否则从同一账户连续核对到的日期与更早的账本待核费日期中取早者。无可信覆盖时回到已约定起点。仅在本机交接中记录连续核对范围，不能用最新成交日推算覆盖。
- `check_execution_changes(conn, changes, *, same_account) -> None` 接收已逐笔配对后的拟写完整记录。补全带原 `id`，新增不带 `id`。无委托号用空字符串，预检拒绝预览占位值 `row-数字` 和 `nan`。用 `compute_execution_hash` 核对最终哈希，排查重复修改、批内冲突和与库中其他行的冲突。调用方负责核对成交要素、笔数和权限。
- 账户不明、范围无效或冲突均以 `ValueError` 拒绝该操作。冲突组留待核实，不以 `INSERT OR IGNORE` 的跳过数认定重复成交。

- **本地复盘报告**　`src/review_report.py::load_review_report(trade_date: str, *, data_dir: Path | None = None) -> ReviewReport`。有匹配快照时「简报与笔记」按日读原稿，首页有讨论时核对原稿。无缓存、不建目录、不回退到其他日期。状态为 `ready`、`missing`（目录或文件缺失）、`invalid`（日期参数、编码、结构、版本或大小不合约）、`date_mismatch`（报告日期与所选日不同）或 `unreadable`（路径不支持或读取失败）。编辑器草稿按日保留在当前会话，只有显式保存笔记才更新该日 `daily_summary.notes`。
- **逐题讨论**　`src.review_discussion.load_review_discussion(day, report=None, *, data_dir=None) -> ReviewDiscussion` 只读，状态为 `missing / ready / invalid / stale / unreadable`。同模块 `append_change(day, draft, state, change, *, thread, by_user=False) -> bytes` 验证并编码下一版，写入由[讨论命令](#review-discussion)负责。首页 `ui.tab_journal.render_review_home`（`relay-discussion`）和五段报告（`journal-report`）在页面打开时每 3 秒局部重读。接续语只含固定指令和定位信息，正文不进入接续语或系统简报。
- **个股日 K**　`src.experience_kline.load_stock_chart_readonly` 读取连续行情，复用 `src.kline_engine.compute_qfq_bars_and_mas`，由 `StockChartDialog` 展示。
- **异动监管扫描**　`src/anomaly_monitor.py::scan_market_severe_anomalies(...)` 提供扫描结果，前端展示可计算范围和缺项。
- **后台异步任务与审计日志**：`Workspace.jobs` → `SyncJobManager.submit_pipeline(...)` / `submit_task(...)` → `src/job_logger.py::persist_job_log(...)`（SQLite + JSONL）
- 持久化任务在业务写入前由 `persist_job_start` 写入同一任务号的 SQLite 启动记录，`status=running` 且 `extra.awaiting_terminal=true`。历史只表示尚无结束回执，当前进度以活动管理器为准。在取得审计库独占权后恢复的无终态任务按失败待核展示，不复活、不重发通知、不补写旧日志。
- 终态先替换索引，暂存 `extra.audit_failed=true`。仅追加一次月度 JSONL，成功后才确认同一行。中断后该标记表示双份日志未完整确认，不覆写执行结果，不自动重试。历史和当前投影仅允许布尔值 `audit_failed`、`awaiting_terminal` 通过，其他自由文本与附加参数不导出。同秒任务按 SQLite 写入顺序倒序。
- **后台任务通知**由同一个 `SyncJobManager` 的所有页面共享。`poll_notification() -> tuple[SyncJobSnapshot | None, bool]` 优先返回运行中进度，否则返回本实例最近一次尚未确认的完成或失败快照，无待处理项时返回 `(None, False)`。锁内仅首次取得该终态的调用返回 `True`，用于一次性 Toast。新任务结束会替换旧通知。`acknowledge_notification(job_id: str) -> None` 只确认匹配的任务，重复或过期确认无效。通知不写库，重启恢复的日志仅供 `get_history()` 和 `get_latest_snapshot()` 查询。
- **页面就绪提示**由 `app.main()` 在连板、简报、情绪、异动、题材轮动、龙头及策略页通过 `bind_render_readiness_report()` 共享本次渲染的报告。`render_readiness_banner()` 只在有缺项时展示，补齐操作由用户主动提交。连板与简报空库快捷操作分别补近 15 个和 1 个交易日的盘后数据，均关闭交割单归因。同步中心提供分档向导，K 线弹窗独立检查缺口。
- **盘后同步与交割单归因**：直接调用 `src/sync.py` 的 `sync_latest_n_days` 或 `sync_trade_dates` 时，关键字参数 `refresh_trades=True` 保留成功写入快照后刷新归因的默认行为。统一流水线在第 1 阶段传入 `False`，仅第 5 阶段按 `PipelineOptions.refresh_trades` 使用任务指定的双库刷新一次。关闭时不触发归因，盘后阶段仍尝试更新监管基准指数与候选股前复权缓存。
- <a id="board-directory"></a> **页面框架与目录**　`frontend/src/components/catalog.ts` 的 `groups`、`boards`、`titles` 分别定义功能块、看板及图表。看板标识全局唯一，图表标识在本看板内唯一，可跨看板复用。`PageFrame` 提供目录和公共操作，`ChartTitle` 以稳定标识渲染标题与定位目标。总览和情绪看板通过 `BoardCharts` 按目录顺序装配。联动表单沿用各页状态。选择尚未挂载的内容时等待目标可见，存在缺项时提示，不提交操作。
- **导航兼容**　`#看板标识` 选择看板，`#看板标识/图表标识` 定位内容。总览沿用 `#ladder`、`#themes`、`#comparison`、`#feedback`（昨日梯队晋级）、`#space`、`#cycle`、`#position`。例如 `#cycle` 和 `#emotion/cycle` 复用图表，分别定位在总览和情绪周期。未识别的片段回总览。同看板定位不重置编辑和筛选，跨看板沿用离开保护。仅沿用原有使用统计键。工作区读写清单由 `src/experience_workspace.py` 和 `tests/test_workspace_boundary.py` 核对。
- **版本化 Schema 迁移与只读体检**：`src/migrations.py::run_sqlite_migrations` / `run_duckdb_migrations` / `get_*_schema_status`（由 `tests/test_migrations.py` 守护 3 代历史老库升级）；`src/diagnostics.py::collect_readonly_diagnostics` / `compare_diagnostic_fingerprints`（严格只读，零写库零联网，用于重构前后指纹对比）。
- **共享公共底座 (`src/common/*`) 与存储门面兼容**：`src/common/stock_codes.py`（板块/涨跌幅/基准/ETF/符号转换）、`src/common/http_client.py`（线程安全 `http_session`）、`src/common/tx_quotes.py`（统一 `qt.gtimg.cn` 单股与批量行情客户端）、`src/common/baostock_client.py`（统一 `baostock_session` 超时保护与登出）；`src/db.py`、`src/history_store.py` 分别转发到 `src/storage/sqlite_*.py` 和 `src/storage/duckdb_*.py`。
- **当日增量日K与分层断档回溯引擎 (`src/history_sync.py` → `src/pipeline.py`)**：`compute_daily_bars_gap_from_coverage()` / `detect_daily_bars_gap()`（离线优先 50% 覆盖口径检测尾端与内部断档）；`sync_daily_bars_today_tx()`（双层 15:00 收盘守卫 + 停牌 `tradestatus=0` 防零价 + `load_prev_lianban_map` 单 SQL 连板接续 + 断档感知 checkpoint 推进）、`sync_recent_gap_smart()`（`gap=0/1/2..7/>7` 最少接口分层同步）、`sync_baostock_history(lookback_days, start_date, scope, repair_gaps)`（仅按实际 `max_td` 推进 checkpoint，消除 17:30 前误推进缺陷）与 `rebuild_historical_emotion(incremental_days=...)`（15 日预热窗口原子增量重算），已全面接入 `src/pipeline.py::run_unified_sync_pipeline` 7 种 `history_mode`，由同步页选择预设或自定义任务。
- **双库数据就绪度诊断与 3 档冷启动向导 (`src/data_readiness.py`)**：`evaluate_data_readiness()`（单 SQLite `?mode=ro` + 单 DuckDB `read_only=True` 连接、零联网零写库零建空文件、与 `detect_daily_bars_gap()` 共享 `compute_daily_bars_gap_from_coverage()` 同口径，输出 5 维健康指标与全部 11 个子视图结构化 `ReadinessHint`）+ `get_starter_packs()` / `get_starter_pack(pack_id)`（定义 3 档冷启动向导 `PipelineOptions`）。就绪度提示的既有标识保留兼容，不限定前端页面数量。

<a id="quick-sync"></a>
### 单次盘后快同步与目标日核对

- 同步页 `daily` 预设与[快同步技能](../.agents/skills/quick-sync/SKILL.md)共用 `src.pipeline.quick_sync_options()`。强刷 1 日盘后池及指数，日线用 `smart_gap`（回看 30 天，自动缺口上限 7 天），增量 F10 回看 15 天，最后一次性刷新本地交割单归因。不重算波段，不补分钟线，不导入成交。
- `sync_anomaly_candidates_qfq(as_of_date=...)` 从截至指定日的最近 32 个日线日和 3 个盘后汇总日选取候选。动量计算、连板筛选与前复权收盘价均受同一上界约束。未指定时沿用最新数据。
- `SyncJobManager.submit_pipeline` 和 `run_unified_sync_pipeline` 增加可选关键字 `target_date`。省略时沿用原有日期选择。指定时仅接受快同步预设，按上海时间校验已收盘日期及近 40 个交易日的日历（截至目标日）。未确认交易日时不执行四个阶段。盘后池只请求目标日，监管基准及前复权以该日为截止日，智能日线使用同一日历和目标日。日线仍可能按原策略补缺。F10 与归因面向本地批次，不提供历史时点还原。
- `SyncJobManager.submit_task` 对每个实际库文件及持久化审计库按解析后的路径取得非阻塞系统文件锁。相邻的 `<库文件名>.sync.lock` 只作锁载体，句柄关闭或进程退出后释放，不删文件。任一锁不可用时返回 `(False, 提示)`，不排队、不启动任务。持锁范围从首次快照至结果核对和日志落盘。构造参数 `restore_history=True`，历史恢复遇锁跳过。技能关闭历史恢复，按本次任务号取终态。
- `src.storage.store_locks.reserve_stores` 按路径协调进程，兼容 `src.sync_jobs._lock_stores`。统一历史库连接开库前后检查异进程同步锁，命中即抛出 `HistoryBusyError`。同进程沿用按路径串行的短连接。已在读取的进程或外部直连可能仍占库，写连接和本进程持锁期间的读连接仅对明确的 DuckDB 占用错误退避重试，预算 5 秒，绝不重放 SQL。
- `upsert_daily_bars(..., *, checkpoints=None)` 随日线在同一事务中提交断点。断点只推进到实际返回日。`sync_baostock_history(..., requested_dates=None)` 在全市场及指定股票模式用 BaoStock 逐自然日历核交易日，与窗口内盘后请求日期交叉核对。取末个交易日沪深股票名单，左端无历史记录的股票另查上市日。边界为末日仍在名单内的股票，无法证明此前退市股票的历史覆盖。日历、行业或名单分页失败、未确认尾页或日期冲突即停止。网络类失败从第一页重读一次，重登失败或连续三只股票读失败时停止。已完成批次保留。
- `src.daily_coverage.DailyWindow` 将窗口内交易日和各股上市区间与本地日线逐项比对。停牌按显式交易状态保留，正常交易要求开高低收、成交量和成交额有效。普通续跑仅拉取连续缺口，按已缓存前后行接续连板。勾选 `history_repair_gaps` 会强制重拉，缺行时不能用旧行证明成功。全市场复核后才从窗口首日恢复市场与行业汇总。活跃股、成交股和显式代码仅查可核的沪深 A 股上市区间，排除退市日及以后，区间不明则暂停。交易日中间缺行不能用最新断点抵消。智能短缺口先本地核对活跃股，仅当日缺失可延后到腾讯快照后复查。历史缺口或活跃股目标日未补齐时暂停汇总。
- `load_daily_bars_coverage_summary(..., as_of=None)` 和就绪检查先按截止日过滤再截取近期日期。批量覆盖门槛仅用于快速诊断。情绪最新日 `rebuilt_emotion_max_date` 取自 `hist_market_daily`。仅显式维护 `rebuild_historical_emotion(..., reconcile_from=YYYYMMDD)` 会从指定日期至库尾校正四个判板派生字段，与两份汇总同事务提交。增量范围必须覆盖修复起日。普通重算仍沿用已有标记。
- 同步新增和强制刷新快照均须有本次同日有效的上证收盘价。`src.sync_target.valid_index_close` 核对有限正数，缺失或无效则列入 `failed_dates` 和 `skipped_dates`，保留原快照和笔记。库内旧行只作现有覆盖证据。上证与监管指数收盘价均按有限正数核验。
- `sync_trade_dates`、`sync_latest_n_days` 可指定 `history_db_path`。只为默认行情库自动配对默认历史库。指定日上证收盘有效、历史库存在且本地缺少快照时，`fetch_day_pools(..., backfill=HistoricalPools(...))` 可核对近 30 个自然日内的已过日期。仅当探针和四池的 `qdate` 都是上海查询当日才进入这一例外。四池非空、`tc` 与去重明细及解析结果一致，所有代码和价格须在邻近日线中逐池唯一匹配目标日。前一日以本次上证日线中目标日前一条的日期（`fetch_index_series` 的 `previous_trade_date`）为准，缺失或与本地日线前一日不符时拒绝补录。有前一交易日涨停名单时核对昨日池衔接，只有明确停牌能解释缺席。独立盘后页的发布日期、链接、完整涨停名单及交易股名称、首封时间必须吻合。停牌股保留原池记录且当日归因留空。证据不足时第三返回值为真，不写库。复核通过带提示写入，`save_day_snapshot(..., missing_only=True)` 在同一 SQLite 写事务内检查摘要、四池、晋级和归因，遇到既有行返回 `False` 并保留原状。正常保存返回 `True`，既有同日强刷规则和笔记保护不变。
- 显式配对双库时，自动归因沿用同一历史库。同步页单日刷新调用 `src.pipeline.run_single_day_refresh(day, *, bypass_proxy, db_path, history_db_path)`，先保存目标日成功或失败及本阶段流量。行情成功后单列本地归因，归因失败保留已保存日期，整次任务报告未完成。
- 盘后、日线、F10 及单日刷新按阶段独立计量。`metrics.traffic` 保留 BaoStock 套接字 `received_bytes`、`sent_bytes`、`request_count`、`connections`、`timeouts` 和 `partial_measurement`。可选 `metrics.http_traffic` 包含 `received_bytes`、`decoded_fallback_bytes`、`request_count`、`failures` 和 `partial_measurement`。HTTP 记录解压前的响应体，重定向、重试与错误响应逐次计数，不含 HTTP 头、分块边界、TLS 等开销。无法确认压缩大小时单列解码量，不计入下载合计。中断或无法观察时标记部分计量。按字节或十进制 MB 展示。启动前估算仍仅包含无缓存 BaoStock 日线及目录，每行 40 至 160 字节，年窗口按每年 250 日估算，估算不作上限。
- `src.common.ak_http.read_ak` 为日历、四池和指数的 AKShare 读取函数绑定独立会话，沿用代理开关，不改共享模块和进程环境。失败回执只保留受控原因或 HTTP 状态码，不记录请求网址与查询参数。F10 各工作线程共享本阶段计数器。`db_delta.step_metrics` 和快同步命令的可选 `downloads` 逐阶段合并两类计数，工作台任务投影的 `download` 只合计已计量的接收量，`transfer` 显示各阶段分项。日历预检开销归入盘后阶段，预检失败时有计量或有本地日期检查结论才保留日历步骤，命令仍返回空业务步骤。旧日志缺字段不补零。
- 库状态只读采集。读取失败或库表不存在时对应指标为 `None`。新日志 `db_delta.verified_changes=true` 仅对两侧可核指标计算变化，`unavailable` 记录其余指标。旧日志的零值跳变无法确认时展示待核，保留原始日志。强制盘后刷新缺目标日、非强制刷新有失败日期及日线部分失败时，任务保留已完成证据并报告未完成。
- 智能补缺在目标日覆盖核对通过且拉取无错误时才重算。活跃股已有写入也不能抵消目标日缺口或快照批次失败。需要重算且日线已达到覆盖门槛时，先核对目标日可交易日线成交额与市场、行业汇总。汇总缺失或金额不符时仅向快照源请求名单中尚缺的股票，已齐时直接恢复汇总，复查通过才可接续。历史长断档仍按原口径提示另行补齐，盘中跳过沿用原保护。
- 腾讯快照只统计目标日去重后的请求内股票。未给日期时使用上海当日，正常写入要求有效收盘时间、正价量额和一致的高低价。明确零量且有正参考价时可记停牌，量额冲突、重复冲突和已有交易状态冲突保留待核。快照、诊断和快同步回执的批量门槛均为至少一半，股票数为奇数时向上取整。回执的历史股票数按截止日截断。低于门槛拒写，达到门槛但有明确批次错误时保留有效日线、暂停重算。`src.history_sync` 命令行在日线未完成时返回非零，不执行后续自动归因。本机收盘前的时钟保护仍为正常跳过。已到收盘时间却只有盘中报价（`intraday_quote_timestamp`），单次采集仍记保护性跳过。`smart_gap` 和 `today_tx` 调度将日线步骤记为失败，暂停重算和依赖步骤，智能补缺重新核对已写覆盖。
- 日线步骤失败后，勾选的 F10、波段与分时、归因各保留一个未执行步骤，`ok=false` 且 `metrics.blocked_by=history`。指定日快同步仍返回四步和分日证据，失败不触发成功回调。 单日刷新和统一管线的归因阶段遇到异常或内部 `SystemExit` 时，保留前序步骤、记录归因失败，进程被强制终止不保证有回执。
- 从根目录运行 `python -B -m src.quick_sync --date YYYYMMDD --sync` 需要同步角色及联网写库授权。使用配置中的代理开关、双库和日志目录。配置或禁写路径检查失败时在标准错误提示。页面沿用当前标签的网络选择。技能指定交易日的来源为 `skill_quick_sync`，写入 `params.target_date`，页面每日预设来源为 `workspace_daily`。
- 命令标准输出为一行 JSON。拒绝提交返回 `target_date / job_status=not_started / reason`。已提交返回 `target_date / job_id / job_status / imported_trades=false / steps / missing / warnings`。各阶段含 `stage / ok / warning_count / metrics`，不回显原始异常。日历失败时阶段为空，缺项为 `pipeline`，告警区分 `calendar_unavailable` 和 `date_not_in_calendar`。

| 阶段 | 证据与边界 |
| --- | --- |
| `eod` | 本次 `synced_dates` 须含目标日，跳过或仅有旧快照时列出 `eod_refresh`。另查 `target_eod` 的同日汇总、上证收盘、缺失监管指数代码及前复权行数。无候选行时提示 `no_target_qfq`，不推断候选池应有多少股票。 |
| `history` | 核对 `history_target_date` 和 `target_history` 中的实际日线数及既有 50% 覆盖阈值。错日或盘中跳过列出 `history_target`，未达阈值列出 `daily_bars`，需人工补缺提示 `manual_backfill`。 |
| `concepts` | F10 处理量与 `target_concepts.daily_rows` 分开记录，目标日缺少概念日表记录时列出 `concept_daily`。 |
| `attribution` | `trips_refreshed` 只表示本地回合刷新数。零回合提示 `no_local_trips`。失败时保留任务失败状态和 `attribution_failed` 告警，仍返回已核行情。 |

`src.sync_target.read_target_evidence` 分别按日期等值查询，未核实字段为 `null`。阶段有告警或失败会附上阶段名和 `_warning` 或 `_failed`。任务状态仅表示流水线执行结果。命令退出码 0 表示任务完成且没有列出的缺项或审计失败，仍可有告警。退出码 1 表示未启动、执行失败、存在缺项或 `audit_failed`，已返回的分项证据仍可用。参数错误返回 2。

### 所选复盘日的市场广度与涨幅分布

- `src/market_breadth.py::load_market_breadth(trade_date, *, db_path=DEFAULT_HISTORY_DB_PATH)` 仅在一个只读连接内查询该日（`YYYYMMDD`）的 `daily_bars` 和 `hist_market_daily`。缺库、缺表、缺行按相应来源无记录处理。读库异常由页面单独提示。无建库、补数或回写。
- 每个代码按日线主键只计一次。先排除 `tradestatus` 非 1 的记录，再排除涨跌幅为空、NaN 或无穷的记录。明细数等于可计算样本数加两类排除数。沿用历史重建对 `pct_chg` 正负的判断，不舍入、不分档。零值可能来自导入兜底，只称「记录为零」。无法据此确认全市场覆盖、未出现的代码或停复牌原因。
- 仅在有可计算样本且有同日重建汇总时比较涨跌家数，其他情况 `summary_matches=None`。汇总只供对照，不能补足缺失明细。原有评分、溢价、昨日连板匹配和分母均保持不变。
- 情绪周期按所选复盘日查询市场广度，缺日期时不从最近 60 日趋势推断当日样本。

---

### 接力盈亏与容错

`GET /api/v1/short-feedback?date=YYYYMMDD` 只读 DuckDB，另读 SQLite 盘后日期阻止跨越已知行情缺口，返回 `short_feedback` v1，含 read_only、trade_date、previous_date、status、groups 与 excluded。入参须为有效日期。沿用 D04 的前一市场日候选及指数校历规则。缺连续日线时 pending，不跨缺口找个股。成交状态、正价、OHLC 次序、正额和今前收与昨收一致性用于可比检查。

- sealed、broken 限昨非 ST 主板 00 / 60，有至少五个市场日前的交易记录，前一日可交易且原标志未涨停。最高等于按分计算的 10% 参考价且非一字，收在板上为封住，其余为炸板。复牌、历史或限价未核、一字在可见候选内单列。缺昨日前一日或早期证据时总数待核。今日 ST 不可比。不能据此断定所有特殊限幅均已识别。
- relay 按昨日原始涨停且至少两板，含 ST，今日断板照算。total、comparable、suspended、missing 分列可见原样本、共同可比、明确停牌和其他不可核。分母为各组可比数。opening、closing 是今开、今收较昨板价的中位百分比，tail 为开盘第 10 百分位，gap 为前收到开盘、intraday 为开到收的中位百分比。revisited、recovered 为最高、收盘达到昨板价的百分比。locked_down 是一字跌停数，连板另列断板数 failed 与跌停百分比 limit_down。今日封跌停标志沿用库值，未回算存量。
- 仅观察已存记录，样本可能不全。零可比的结果为 null，状态 ready 表示至少一组可比。价格触及不证明可成交，不参与评分。

### 周期分层对照

独立前端在盘后快照的 `cycle_observation` 增加可选只读 `comparison`。首页和情绪页使用筛选前的同一载荷。只取所选日与紧邻工作日，周一对周五，其他缺口待核。SQLite 在同一只读事务内按日期补读前日公开指标与股池代码，DuckDB 用只读事务查询两日汇总和日线。仅输出统计、公开代码和阶段。不改变原 `rows`、`axes`、评分、日期选择或存储。

- `version=1,as_of,prior_date,relation,snapshot,history,days`。前日为待匹配日期。两侧分别给 `source`（daily_summary 或 hist_market_daily）、`score_version,score,prior_score,phase,delta,direction,contributions,residual`。旧表未登记评分版本，保留 null。仅同源两日都有 0 至 100 有效分时计算分差，保留一位小数，方向为上升、下降或持平。两侧方向相反、方向一致、一侧持平和待核分开。缺失不补零，不凭任一侧确认修复。
- 共用 `emotion_score_components(metrics)` 的现行五项加权分。仅当两日评分必要输入可核，昨连均幅与晋级率未回退，并且逐日复算恰好还原存量分，才列最高板、涨跌停、昨连溢价、晋级率、封板表现的同源贡献变化 `height,breadth,premium,promotion,seal`。各取三位小数，分差减去贡献合计为取整余差。任一条件不满足时整组和余差为 null。分项吻合不能证明历史版本相同。
- `days[]` 列 `date,bars,active,suspended,unresolved,pools`。代码不合法、重复及交易状态不明的行归入待核。每个涨停、跌停、炸板池（zt、dt、zb）列 `snapshot_total,history_total,snapshot_rows,marked,stored`，分别为两源原汇总、快照明细、交易中有有效原标记的行数和其中命中的家数。缺表或不能核对的数量留空。明细异常、重复码不参与成员对比。
- `comparable,before,after,added,removed` 仅在交易状态为 1、标记有效、ST 状态与正前收及收盘可核的共同日线上比较。沿用历史同步普通限幅与 `limit_prices`，主板 ST 用 5%，收盘到达涨跌停参考价判对应标志。炸板还需最高价有效且不低于收盘，最高价到达涨停参考价、收盘未封住。新股和特殊限幅仍需另核。无可比行时重算数留空。
- 在重算命中中单列 `excluded_st`，余下 `non_st` 与当日快照明细按代码比较。列 `common,snapshot_only,history_only,unknown`，即交集数、双方独有代码和缺可比日线的快照代码。即使两边总数相同仍比较成员。两源都能核实汇总与明细家数一致，且存在可比日线，才计算这四项。合法零家保留为零，缺行或汇总冲突时四项为 null，保留存量和重算。读取可选表失败不能释放 SQLite 只读快照。成员变更、ST 筛选假设与其余未解释差异分列，不能据此推定旧标记产生原因、原始股票池规则或因果分差。

首页与情绪页共用 `cycle_observation.axes`，无所选日则为 null。as_of 是观察日。prior_date、background 只展示紧邻可核日及其原大阶段名称，不能据此确认趋势。原 cycles、分数、确认与评分公式不变。主路径读取 SQLite 盘后快照，历史观察使用 hist_market_daily 并标识来源，两种评分不混合。跨周末取周五，其他缺口暂停对照，不把缺失计作弱势。

- environment 显示上证涨跌幅、同源正成交额环比、同日历史日线中交易状态为 1 且涨跌幅有效的上涨与下跌数。仅代表有记录部分。feedback 沿用原 22、40、60、78 分界描述冰点、低位、中位、强势、过热。delta 对比相邻可见日，strong_days 在至多 30 日窗口内跨强势和过热累计。分数走弱或持平不标修复。分数回升且当前低于 60 或前日低于 40 时，昨连平均溢价为正才标修复观察。其余回升标增强。不因延续遮蔽当日跌停、炸板或负溢价，不自动切换大周期或给出仓位。历史重建晋级率为空时，均幅可能使用其他群体，分层对照的昨连溢价与红盘率均待核。
- themes.stages 沿用当日 D16b 可见题材及新老范围。outcomes 按昨日同期可核的原始归因与今日可见题材名精确匹配，再看今日昨涨停池下跌数及其中昨连板的下跌数。仅采用取证与入库时刻均在昨日且顺序可核且来源状态 available 的原记录，排除改口、事后回填和缺时间，缺归因、范围重叠、未匹配分列。分母为各组涨跌幅可核数。仅供观察分布，不代表当时可知的今日分组、可成交性或传导因果。

### 仓位与风险复盘

`POST /api/v1/workspace/trade-position` 为私有只读操作，沿用本机同源工作区校验。仅接收有效 date（YYYYMMDD）及布尔 summary。账本以 SQLite 只读事务按日读取，不建库、不记录使用事件、不触发同步。首页需主动点开，摘要不返回代码、方向明细或价格。完整视图由当日复盘或交易回合的入场日、退出日进入，范围是该日可见的全部成交，切日或切回合清除。

结果含 read_only、date、summary、status、count、skipped、sequence 与 events。unavailable、no_records 不证明无成交，partial 单列不可核笔数，ready 仅说明可见行通过检查。time 是流水记录时间，可能为委托时间或由分钟补零。sequence 仅比较首次买卖记录，不证明实际成交先后，同刻标记 same_stamp，缺时刻放末尾且不推买卖顺序。成交事实与当日涨停归因是两类资料，不追认当时知道的逻辑。无账户标识时不能认定两笔属于同一账户。账户、计划、上限、实际与偏差均保留 null，不从流水推断仓位、决策、旧仓已清或收益。

私有只读 `POST /api/v1/workspace/trade-position-evidence` 仅接收 date 和 text，后者为本机用户选择的 UTF-8 JSON 原文。版本 1 需 version、date、account（别名）、currency（CNY）、as_of、plans 和 decisions。每条复制同一账户、日期、币种。时间按当日北京时间 HH:MM:SS。计划需唯一 version、at、reason、source、target 与 cap（百分数 0 至 100，最多两位小数，至少一项有值）。只用严格早于观察时刻的最近一条「当时计划」，同秒版本冲突拒绝，整份替代不补旧值。事后回忆与模型建议仅作对照。用户声明的决策给出 at、code、role（原仓或新交易）、reason、invalidation、intent（主动集中、分散或待核）、thesis。输出只含截至观察时刻的记录。此输入不读写文件路径、不与账本合并、不保存，不识别券商原始文件。

### 资产快照与仓位偏差

`trade-position-evidence` v1 可选同一日的 snapshots 数组。所有条目须与文件的 date、account、currency 完全一致。at 是整份持仓与权益的同一估值时点，每时点至多一份。kind 为收盘（15:00:00，event_at 为 null）、成交前或成交后（严格早于或晚于用户声明的 event_at）。只返回估值和关联成交均不晚于 as_of 的快照。来源 source、持仓完整性 complete 和 scope 均由用户提供。不同账户、错日、时间冲突、重复代码、重复字段或非有限数拒绝。仅处理普通股票多头，金额为元，最多两位小数。

- 资产缺项、非正净资产、持仓不全、其他资产口径、市值合计不符或超过净资产时 metrics 为 null。只有完整且市值为零的空列表才确认零仓。每份独立取严格早于该快照的计划，不将收盘数据或后来版本套给先前成交。只提供估值证据也可复盘。
- actual 与各股占比以市值除以净资产 equity。target_delta、cap_delta 是实际分别减计划和上限，excess 只取正向超额，单位为百分点。先用十进制原值比较，再四舍五入到两位。无计划或上限则相应差额为 null。无上限不判断是否超过。相邻完整快照仅给净变化，不推断成交或价格贡献。
- positions 逐股列 code、value、groups。只用用户直接声明的共同交易判断，不由题材或成交推断。同组按代码去重，组间不可相加。分列占净资产与占已持股票市值 stock_value，零持仓时后者无定义。空分组单列未归属数量，归属不全不计算组间时点变化。所有比例依赖材料本身，未连接券商或核算账户真实性。

## 6. Contract Changelog（契约变更留痕）

历史日线判板使用 `src.common.price_limits.limit_prices(preclose, percent)`，接收未复权前收和适用百分数数组，返回按分四舍五入的涨、跌参考价。按[深交所价格规则](https://investor.szse.cn/knowledge/stock/deal/t20180801_553961.html)，整分前收取整后价差小于一分时按前收增减一分。无效前收返回缺失。全量与增量沿用相同的板块和 ST 口径。普通限幅不能证明无价格限制日曾封板，缺上市或特殊状态证据须另核。此变更不自动重写旧日线。

| 版本 | 日期 | 变更范围 | 变更明细（表 / 模型 / 接口） |
| :--- | :--- | :--- | :--- |
| `v1.16.0-dev` | 2026-12-31 | [前端导航](#board-directory) | 统一功能块、看板、图表及旧书签映射。无 HTTP 或数据库结构变化。 |
| `v1.16.0-dev` | 2026-12-30 | [本机启动](#source-launch) | 源码入口、轻量包和开发服务默认使用回环端口 18765，Vite 代理同步调整。开发服务和轻量包保留显式端口及 0 自动分配。Windows 监听前设置端口独占，重复绑定失败时不打开浏览器。 |
| `v1.16.0-dev` | 2026-12-30 | [历史数据回补](#range-backfill) | 盘中保护、区间只读预览、持锁核对、日线和盘后补缺、指定日派生重建及空白概念日维护。沿用现有表，无迁移。 |
| `v1.16.0-dev` | 2026-12-30 | 历史库初始化 | 按路径核对当前文件状态，常用数据写入在关闭后才更新缓存。保留重置入口，未改表或迁移版本。 |
| `v1.16.0-dev` | 2026-12-30 | 只读摘要与频次 | 日期上下文按需读池，保留首页与旧表语义。使用频次在同一快照聚合。HTTP 字段与表结构不变。 |
| `v1.16.0-dev` | 2026-12-30 | [盘后快同步](#quick-sync) | 拒绝无有效上证收盘的快照，核对库存指数有效性，收盘后盘中报价按失败处理，归因异常保留前序结果。无迁移。 |
| `v1.16.0-dev` | 2026-12-30 | 回测与探测 | 报告校验后才更新结果或写信号。`strategy-save` 写入成功后读取目录失败时加可选 `catalog_available=false`，保留保存回执和记录编号。无迁移。 |
| `v1.16.0-dev` | 2026-12-29 | [阶段 15](../DECISIONS.md#adr-047) | 统一 React 启动、退役旧入口与直接依赖，增加只读 `stock-search`，复盘写入前核对启动配置。数据库结构未变。 |
| `v1.16.0-dev` | 2026-12-29 | [源码默认入口](#source-launch) | 增加 React 构建摘要、启动核对、资源固定和显式 Streamlit 回退。 |
| `v1.16.0-dev` | 2026-12-27 | [手动补齐单股日线](#stock-daily-sync) | 新增工作区只读范围预览、单股任务与受控写入回执，保留原图表 GET 和单股调用。 |
| `v1.16.0-dev` | 2026-12-27 | [Windows 轻量包](#light-package) | 新增独立构建与启动入口，启动本机服务可选打开浏览器，无数据库迁移。 |
| `v1.16.0-dev` | 2026-12-27 | [旧入口写入保护](../DECISIONS.md#adr-045) | 停用旧纠正 POST，Streamlit 精选题材复用工作区版本校验和已有任务管理器。 |
| `v1.16.0-dev` | 2026-12-27 | [轻量版复盘接续](../DECISIONS.md#adr-044) | 明确接续语定位、独立目录与源码会话写回边界，不更改 HTTP 或文件结构。 |
| `v1.16.0-dev` | 2026-12-27 | [历史库、研究和账本依赖](#module-boundaries) | 分离连接、策略类型、模拟证据与交易匹配，保留调用入口、库表和存档格式。 |
| `v1.16.0-dev` | 2026-12-27 | [工作区依赖边界](#workspace-contract) | 公共校验、仓位日期、归因纠正及题材事务独立，旧门面、动作、版本与错误兼容。 |
| `v1.16.0-dev` | 2026-12-26 | [操作复核](#comparison-review) | 对照和复跑共用 review，分列输入、操作、后续事件、账户结果、有限反例与待核问题。 |
| `v1.16.0-dev` | 2026-12-26 | [回测执行过程](#execution-events) | 摘要 v3 保留执行范围内事件，显式保存随原记录插入。只读分页查看当次及存档过程。 |
| `v1.16.0-dev` | 2026-12-26 | [指标样本依据](#metric-display) | 运行摘要 v2 增加盈亏计数和夏普条件。两端共用指标解释，分开行情参考价与滑点。兼读 v1。 |
| `v1.16.0-dev` | 2026-12-26 | [回测复跑](#backtest-replay) | 在原存档保存运行摘要，按记录号复跑和只读比较，逐日定位输入、模拟成交和估值差异。 |
| `v1.16.0-dev` | 2026-12-25 | [盘后选股依据](#selection-evidence) | 回测、探测和存档附版本化逐日证据。原表、交易规则与旧结果保持不变。 |
| `v1.16.0-dev` | 2026-12-25 | DuckDB v5 · [历史可得性](#historical-availability) | Class A 新增观察批次、目录与题材版本、日线版本索引。策略日终重建升级为 eod-v3，未改旧存档。 |
| `v1.16.0-dev` | 2026-12-25 | 策略时点和异动召回 | 逐日持续性、开盘成交与完整精算。策略结果提示重建口径，保留原表和旧版记录。 |
| `v1.16.0-dev` | 2026-12-25 | 首页历史库 | [只读连接](#market-reader)限定单个首页请求与规范路径，子查询事务独立，保持公开响应字段。 |
| `v1.16.0-dev` | 2026-12-25 | 异步提交 | [同步计划](#sync-plan)的选项保护覆盖提交至执行的间隔，沿用原审计字段。 |
| `v1.16.0-dev` | 2026-12-25 | [同步计划](#sync-plan) | 运行选项隔离，按计划记录依赖状态，抽出个股日线下载区间，保持来源顺序、预设与结果字段。 |
| `v1.16.0-dev` | 2026-12-25 | 只读查询 | [导航、选日与趋势](#market-reader)统一样本证据与查询失败语义，保留两个首页路由及字段白名单。 |
| `v1.16.0-dev` | 2026-12-25 | 个人写入 | [两端笔记与交易账本](#personal-writes)共用版本校验与事务。保留 HTTP 字段与两库结构。 |
| `v1.16.0-dev` | 2026-12-24 | SQLite 升级备份 | 诊断、就绪和迁移使用同一用户表清单。升级前备份独占新文件，失败时保留旧备份。仅轮换本库带有 `_auto_` 标识的新版备份，保留刚写完的副本及归属不明的旧文件。非 .db 文件放在 backups 下以完整库名命名的子目录。 |
| `v1.16.0-dev` | 2026-12-24 | 增量恢复 | 定向调用显式请求汇总时也可在零下载重试中补算。判板修复提交前复验行情、停牌行和历史连板起点，变化则回滚。增量波段重新核对昨日未结束区间，失效时同事务撤下波段和候选，既有缓存按新版本重验。 |
| `v1.16.0-dev` | 2026-12-24 | 同步审计恢复 | 后台线程异常结束后能再次提交，SQLite 单独记录任务启动与双份日志确认。月度 JSONL 仍仅收终态，历史和工作台区分运行进度、未回执与日志待核。 |
| `v1.16.0-dev` | 2026-12-24 | 回溯预检与回执 | 校验本地行情截止日时只读两库，检查中断保留已计日历流量与受控原因。同步页独立读取历史，当前结果和导出并列显示错日、指数和前复权缺项。 |
| `v1.16.0-dev` | 2026-12-24 | 腾讯快照 | `daily_snapshot_rows` 在入库前按指定股票、日期、收盘时间和报价证据复核。`bulk_threshold` 统一计算半数下限，快同步回执不纳入截止日以后的股票记录。 |
| `v1.16.0-dev` | 2026-12-24 | DuckDB v4 · 波段恢复 | Class A 新增 `wave_refresh_progress`。回看起点覆盖未完成重放和旧波段起点。评分失败后即使换日或缩小增量天数，也补算未完成的区间。 |
| `v1.16.0-dev` | 2026-12-24 | 波段窗口恢复 | `build_theme_waves_and_dragons` 以历史情绪日历截止，按同一回看范围重放状态。仅重评涉及的完整波段，处理回缩、隔日补算与范围内旧重叠，保留无关历史。涨幅、连板与成交额均相同时按代码升序稳定排序，不改变评分公式。 |
| `v1.16.0-dev` | 2026-12-24 | 日线汇总复核 | 预热窗外按股衔接上一有效交易记录，保留历史指标对停牌的既有口径。校验前段日历及本轮窗口源和结果，智能恢复即使成交金额不变也重核。确认已无有效日线时同事务清理两份派生汇总，保留原始行。 |
| `v1.16.0-dev` | 2026-12-24 | DuckDB v3 · 智能补缺恢复 | Class A 新增 `smart_gap_pending`。智能补缺核对同一目标及自动补缺天数内的近期未完批次，超窗历史另行回溯。网络日历不可用时，逐股预检和市场诊断共用本地交易日。`--codes` 与其他模式互斥。 |
| `v1.16.0-dev` | 2026-12-24 | 定向日线 | `sync_baostock_history(defer_snapshot=False)` 默认核全窗。仅智能增量允许把待补的目标日代码放入 `HistorySyncReport.pending_snapshot_codes`，完成快照后按股复核。`--codes` 显式空值或非六位沪深 A 股代码在联网前拒绝。 |
| `v1.16.0-dev` | 2026-12-24 | 前复权缓存 | `sync_anomaly_candidates_qfq(issues=None)` 保留写入股票数与行数二元组。历史源按整只核对回包和末页，腾讯仅用 15:00 及以后、与截止日同日的可核报价补空，不覆盖已有前复权收盘或明确停牌。历史异常、目标缺证以 `qfq_incomplete` 告警，继续保留独立核实的盘后池。 |
| `v1.16.0-dev` | 2026-12-24 | F10 部分续跑 | `upsert_f10_stock_concepts(member_limits=None)` 仅更新相关板块，人数不变时保留噪声标记。同步路径传入既有成员数范围，分批时同步过滤。命令行 F10 未完成以非零状态退出，暂停重算。 |
| `v1.16.0-dev` | 2026-12-24 | F10 数据与回执 | 校验 `ssbk` 结构和逐条板块信息，显式空列表仍可核。每批 EM 标签、成员与断点同事务，断点数量不符须重查，保留自定义题材。失败数为 `f10_failed_stocks`，部分或全部失败时保留成功批次，暂停概念日表和波段更新，独立归因照常。工作台投影 `f10_incomplete`、`concepts_blocked`，历史和当前任务共用。 |
| `v1.16.0-dev` | 2026-12-24 | 空题材窗口 | `rebuild_concept_daily(disable_legacy=False)` 在 F10 路径传入 True，旧 `gn_` 标签与日表同事务变更。日表无活跃题材时仍按原波段范围事务清理。 |
| `v1.16.0-dev` | 2026-12-24 | 概念日表 | `rebuild_concept_daily(reuse_verified=False)` 默认重算。F10 非强刷按完整输入、输出和成员范围验证后复用，返回概念日表总行数。涨幅均值与成交额先按定点数聚合再取两位，原排序字段完全相同才按概念代码升序。噪声标记与日表替换同事务。 |
| `v1.16.0-dev` | 2026-12-24 | DuckDB v2 · 增量重算 | Class A 新增 `derived_refresh_state`。`rebuild_historical_emotion` 命中时返回 0，`build_theme_waves_and_dragons` 保持返回库中两表总数。波段和候选同事务替换，单股单日分时特征仅在一次评分内共享。 |
| `v1.16.0-dev` | 2026-12-24 | 晚间近 N 日回溯 | `recent_n_days` 按启动时上海时间冻结日历上界，15:00 前排除当天。联动盘后池按已收盘交易日取样，指数与前复权使用同一末日。`sync_baostock_history(expected_session=...)` 全市场模式独立核对日线日历末日，冲突即停止，暂停派生步骤。快同步指定日期约束不变。 |
| `v1.16.0-dev` | 2026-12-24 | 基准回溯 | 窗外价格仅用来核对前收。首日同价可保留有效原值，窗口内前收被修正且下一交易日源端缺报时仅用已存下一日有效收盘重算该日涨跌幅，不跨缺口串算。 |
| `v1.16.0-dev` | 2026-12-24 | 历史四池与下载计量 | 历史缺日增加独立核验和事务保护。同步阶段保留 HTTP 与 BaoStock 计数，区分已计下载、未计解码量和部分计量。 |
| `v1.16.0-dev` | 2026-12-24 | 同步完整性 | 新增 `DailyWindow`、`HistoryTraffic`、盘后失败日期、日线停止状态、不可核指标和显式判板修复。命令行失败不再执行自动归因。 |
| `v1.16.0-dev` | 2026-12-23 | 同步恢复 | 历史库跨进程协调、日线与断点同事务、依赖步骤暂停、脱敏缺口和失败原因。5 分钟线改由独立维护手动发起。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | 验证计划、选测复用证明与新旧回执兼容。完整验证增加发布强制开关。 |
| `v1.16.0-dev` | 2026-12-20 | 同日周期对照 | 增加 `cycle_observation.comparison`，同源分项变化与两日股池成员拆解只读展示。 |
| `v1.16.0-dev` | 2026-12-20 | D12 / D19 | 逐笔答辩按本机成交留痕，可查守则和更早同标签的已平仓案例。 |
| `v1.16.0-dev` | 2026-12-20 | 工作台 | 服务实例可在启动时绑定独立处理器与静态资源。 |
| `v1.16.0-dev` | 2026-12-20 | 本机扩展 | 可在任务完成时接收独立的本机通知，异常与原任务分开。 |
| `v1.16.0-dev` | 2026-12-20 | D09 | 事件日历按本机关键词提示关联方向，手动读取美联储会议和公告。 |
| `v1.16.0-dev` | 2026-12-20 | D19 会话接续 | 本机复盘会话可按交易日和股票接续答辩，主动核对守则出处、案例和失效条件。 |
| `v1.16.0-dev` | 2026-12-20 | 交易守则 | 增加只读工作区 `GET handbook`、本机阅读索引与原文变动提示。 |
| `v1.16.0-dev` | 2026-12-17 | 工程协作 | 增加[单一试点的事件通知与领取](#inbox-events)，绑定原提案、登记和参与会话，按阶段预留，复用原回执完成领取与验收收尾。 |
| `v1.16.0-dev` | 2026-12-19 | D17 简报与笔记 | 单独的按日私有接口，保留手动保存、生成、逐只补取与只读讨论。重抓和笔记保存串行保留原文。 |
| `v1.16.0-dev` | 2026-12-19 | 归因纠正与工作区入口 | 分组导航与归因纠正迁入独立前端，写入检查版本。 |
| `v1.16.0-dev` | 2026-12-19 | 数据质量与复盘验证 | 补充入库导航、样本核查、独立预案、盘后补跑与可选多题材比较，见 3.5.17 至 3.5.20。 |
| `v1.16.0-dev` | 2026-12-20 | 昨日连板 | 增加前一市场日共同样本与原统计的只读对照。 |
| `v1.16.0-dev` | 2026-12-20 | 资产快照与仓位偏差 | 可选本机 JSON 的完整资产快照与事前版本对照。 |
| `v1.16.0-dev` | 2026-12-20 | 仓位与风险复盘 | 私有按日成交时间线与缺项提示。 |
| `v1.16.0-dev` | 2026-12-20 | 周期分层对照 | 增列市场、短线及题材证据，保留原双层结果。 |
| `v1.16.0-dev` | 2026-12-20 | 接力盈亏与容错 | 增加固定昨日分组的历史日线结果。 |
| `v1.16.0-dev` | 2026-12-20 | D16d 历史判板 | 统一半分边界与无效收盘处理。 |
| `v1.16.0-dev` | 2026-12-20 | 交割单 | 新增[只读回合复盘](#trade-review)，分列流水归属、账面结果与规则证据边界。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | [本地编排](#harness-team)合并准备与按轮集成，同版增量预检和受托收尾各用一次调用。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | [自动交回检查](#harness-team)、预检与独立复核前置、隔离分片全量验证。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | 新增[分级队列与双工作树试点](#harness-team)，按依赖分配，独立测试后由主写集成。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | [单会话控制器](#harness-controller)合并登记与领取，增加开发期选测、增量复核范围和本地终态事件。 |
| `v1.16.0-dev` | 2026-12-20 | 工程协作 | [单会话控制器](#harness-controller)增加简要概览、一次本地校验送验、进度及回执测试证据。 |
| `v1.16.0-dev` | 2026-12-19 | 工程协作 | [单会话控制器](#harness-controller)增加概览、按次委托、候选校验、返工与关单恢复。 |
| `v1.16.0-dev` | 2026-12-19 | 数据同步与任务、使用频次与设置 | 任务提交、脱敏快照与历史、频次和会话网络。 |
| `v1.16.0-dev` | 2026-12-19 | 策略实验室 | 本地回测、结果对比、盘后探测及显式通知。 |
| `v1.16.0-dev` | 2026-12-19 | 交割单归因 | 本地交割单管理、逐笔买卖回放、标签与绩效归因。 |
| `v1.16.0-dev` | 2026-12-19 | 精选题材库 | 本地精选题材查询、匹配、按版本保存和删除，沿用异步波段重算。 |
| `v1.16.0-dev` | 2026-12-19 | D17 严重异动扫描 | 只读 `/api/v1/anomaly` 提供筛选阈值、样本覆盖、候选与逐日测算。 |
| `v1.16.0-dev` | 2026-12-19 | D17 主线龙头雷达 | 只读 `/api/v1/radar` 与 `/api/v1/radar-day` 分别限定波段截止日与候选证据日。 |
| `v1.16.0-dev` | 2026-12-19 | 盘后数据一致性与题材轮动 | 双层周期按盘后同源序列取证，按股核对盘后来源，补充只读 `/api/v1/rotation`。 |
| `v1.16.0-dev` | 2026-12-19 | D17 情绪周期迁移 | 只读 `/api/v1/emotion` 分别返回所选日广度与最近入库的情绪趋势。 |
| `v1.16.0-dev` | 2026-12-19 | D17 接力反馈与日 K 迁移 | 补齐全市场漏斗、断板摘要及风险明细，增加按日只读 `/api/v1/stock-kline`，保留实际末根日期与复权缺口。 |
| `v1.16.0-dev` | 2026-12-19 | D17 独立首页与复盘 | 异动子载荷 v2，补逐日路径、同日盘中证据和缺项。五段草稿补分时缓存核验、逐日请求额度、按日成交与纠正。保留兼容页面及旧 API。 |
| `v1.16.0-dev` | 2026-12-17 | 工程协作 | 新增[一次只读试发](INBOX_NOTIFICATION.md)的本机绑定、尝试记录、产品端发送与原主写只读核对命令。日常需求命令不自动投递。 |
| `v1.16.0-dev` | 2026-12-18 | 工程协作 | 增加[单会话工程控制器](#harness-controller)，在当前已授权主写会话内完成 ready → active → verify 和 runtime 状态回传，取消开发阶段的跨会话等待。 |
| `v1.16.0-dev` | 2026-12-19 | 复盘讨论 | 逐题讨论增加持久化当前题、下一步、临时题去处和阶段收尾遗漏检查，接续输出可直接恢复进度并提示换会话。 |
| `v1.16.0-dev` | 2026-12-19 | D16-1 独立前端试点 | 增加首页与连板梯队的只读窄接口和合成探针。复用现有日快照与纯 Python 计算，明确缺日回退、过滤状态和个人笔记隔离，暂不改 Streamlit 页面或写入路径。 |
| `v1.16.0-dev` | 2026-12-19 | D16-2 本地浏览器试点 | 增加 query-only 日快照读取、本地只读 HTTP 服务与首页/连板梯队静态界面。保留缺日外壳、过滤状态和笔记隔离，不提供写接口。 |
| `v1.16.0-dev` | 2026-12-19 | D16-3 高标与多标签只读接入 | 独立首页先展示今日高标，再展示完整梯队。概念标签从已有 DuckDB 只读读取并允许一股多标签重叠，缺标签保留空值，不引入当日归因判断。 |
| `v1.16.0-dev` | 2026-12-19 | D16-4 概念标签与当日归因并列展示 | `zt_pool` 增加 Class-A 可选字段 `daily_attribution`，从涨停池接口的“涨停原因”字段原样保存。独立前端把 F10 概念标签与当日归因并列展示，缺字段留空，不按关联概念排除个股。 |
| `v1.16.0-dev` | 2026-12-19 | D16 完整多题材归因 | SQLite v3/v4 新增 `zt_daily_attributions` 及涨停时间防倒推字段，按交易日、股票和题材保存来源、时间、AI 初判、按日纠正与纠正历史。独立前端增加受限 `POST /api/attribution-corrections`，重跑保留用户纠正，不回写原始行情和长期概念。 |
| `v1.16.0-dev` | 2026-12-17 | 复盘讨论 | 增加[逐题讨论文件和读写命令](#review-discussion)、原稿指纹、按日接续与局部刷新。保留原稿 v1、双库和个人笔记写入方式。 |
| `v1.16.0-dev` | 2026-12-17 | 盘后快同步 | 增加[同预设命令、按日证据与任务跨进程互斥](#quick-sync)。无法核实池日期或超窗时保留原快照，前复权候选按指定日截断。扩展任务参数和步骤指标，双库表结构与日志版本不变。 |
| `v1.16.0-dev` | 2026-12-16 | 原生岗位 | 登记五份项目级 Agent 配置、角色对应关系与只读需求交接检查。 |
| `v1.16.0-dev` | 2026-12-16 | 需求管理 | 增加需求和历史回执 v2，支持分类、排期、确认、重复关联与验收。保留 v1 数据和原主写登记。 |
| `v1.16.0-dev` | 2026-12-16 | 本机会话协作 | 登记主写状态、独立需求和回执 v1，补充写入预检、交接及用户接管约定。 |
| `v1.16.0-dev` | 2026-12-16 | 交割单、分时复盘 | 新增账本增量起点与拟写成交只读检查。明确分时整批失败、逐股结果和日志失败的输出约定。未改表结构、哈希或退出码。 |
| `v1.16.0-dev` | 2026-12-15 | 盘后复盘 | 登记按需 1 分钟线命令、行情源、本地文件 v1 和时点裁剪。双库表结构不变。 |
| `v1.16.0-dev` | 2026-12-15 | 简报与笔记 | 登记本地报告 JSON v1、`ReviewReport`、`load_review_report` 与 `journal-report` 锚点。原简报、门面和双库结构不变。 |
| `v1.15.0-dev` | 2026-12-15 | 情绪周期 | 新增 `MarketBreadth`、`load_market_breadth`、`cached_market_breadth`。情绪页增加可选复盘日期参数及 `emo-market` 目录锚点。无待执行迁移时仅修复落后的 SQLite 版本号。双库结构和同步流程不变。 |
| `v1.14.0` | 2026-12-15 | 后台任务通知与页面引导 | 新增 `SyncJobManager.poll_notification()` 和 `acknowledge_notification(job_id)`，分离当前通知与审计历史。补记页面就绪提示的复用范围。快照、双库和 JSONL 格式均不变。 |
| `v1.14.0-phase4b` | 2026-12-15 | 盘后同步接口 | 两个盘后同步函数新增可选关键字参数 `refresh_trades`，统一流水线消除第 1 阶段隐式归因刷新。无表结构变更。 |
| `v1.14.0-phase4a` | 2026-12-11 | Data Readiness Engine / Sync Center 3-Tier Wizard (Zero Schema Change) | **新增** `src/data_readiness.py`（6 个结构化模型：`DataHealthMetrics`、`ReadinessStepStatus`、`ReadinessAction`、`ReadinessHint`、`StarterPackSpec`、`DataReadinessReport`；单连接严格只读探针 `evaluate_data_readiness()` 与 3 档冷启动包 `get_starter_packs()` / `get_starter_pack()`）；**抽出** `src/history_sync.py::compute_daily_bars_gap_from_coverage()` 供 `detect_daily_bars_gap()` 与就绪度引擎复用零漂移；**新增** `ui/common.py::cached_data_readiness(db_fp)` 与 `PAGE_TOC_MAP["sync_center"]` 锚点 `sync-wizard`；**升级** `ui/tab_sync.py` 健康卡片合并为单次 WAL 缓存只读探针，并新增数据就绪后自动折叠的「新手 3 档冷启动向导」；**零表结构变更**。 |
| `v1.13.0` | 2026-12-11 | Pipeline / UI Gap Banner / Sync Center (Phase 3B, Zero Schema Change) | **扩展** `src/pipeline.py::PipelineOptions`（新增 `history_lookback_days=30`、`history_repair_gaps=False`、`history_max_auto_gap_days=7`，支持 `none`/`smart_gap`/`today_tx`/`recent_n_days`/`active_core`/`trades_only`/`full_market` 7 种 `history_mode` 100% 向后兼容）与 Stage 2 分发（盘中跳过视作非致命告警，批全败才标失败）；**新增** `ui/common.py::cached_daily_bars_gap(db_fp)`（WAL 指纹缓存，严格只读离线优先）与 `ui/components/sync_actions.py::render_daily_bars_gap_banner()`（`>7` 天断档顶部黄条 + 可调 N 天一键后台回溯）；**升级** `app.py` 侧边栏一键盘后快同步与 `ui/tab_sync.py` `daily_eod` 预设默认开启 `history_mode="smart_gap"`，升级同步中心②卡片支持当日全市场 / 近 N 天回溯（5/7/15/30/60/90 天）/ 核心活跃股快补 / 1–3 年完整底座；**零表结构变更**。 |
| `v1.13.0-phase3a` | 2026-12-11 | History Sync Engine / TX Quotes / DuckDB Read Helpers (Zero Schema Change) | **新增** `src/history_sync.py` 3 个结构化数据模型（`DailyBarsGapStatus`、`DailyTxSyncReport`、`SmartGapSyncReport`）及当日全市场增量日K与分层回溯引擎（`sync_stock_meta`、`collect_active_core_codes`、`detect_daily_bars_gap`、`sync_daily_bars_today_tx`、`sync_recent_gap_smart`）；**修复** `sync_baostock_history` 在 Baostock 空返或滞后时将 `sync_checkpoint` 误推进至 `end_ymd` 的缺陷，并扩展支持 `lookback_days`、`start_date`、`scope` (`full_market`/`active_core`/`trades_only`)、`repair_gaps` 及超时重连重试；**升级** `annotate_bars_limit_and_lianban(..., prev_lianban_map)` 与 `rebuild_historical_emotion(..., incremental_days)` 支持窗口预热原子增量重算；**加固** `src/common/tx_quotes.py` 拦截 `volume<=0` 停牌股零价污染并支持批量重试/错误收集；**新增** `src/storage/duckdb_bars.py` 单连接读接口（`load_stock_meta_codes`、`load_prev_lianban_map`、`load_daily_bars_coverage_summary`）并在 `src/history_store.py` 门面导出（40→43 符号）；**零表结构变更**。 |
| `v1.12.0` | 2026-12-11 | Modular Slimming / Shared Base (Zero Schema Change) | **新增**公共底座 `src/common/`（`stock_codes.py`、`http_client.py`、`tx_quotes.py`、`baostock_client.py`）消除 4 处跨模块重复代码，并修复 `concept_sync.py` 并发线程代理竞态与 `history_sync.py` Baostock socket 超时保护；**拆分** `src/db.py` (1,074→63 行) 至 `src/storage/sqlite_*.py`、`src/history_store.py` (1,459→97 行) 至 `src/storage/duckdb_*.py`、`ui/tab_market.py` (1,163→18 行) 至 `ui/tab_{relay,anomaly,emotion,theme,journal}.py` + `ui/components/`（并将 `ui/tab_dragon.py`、`ui/tab_strategy.py`、`app.py` 一并收口至复用组件），全部保留薄门面 100% 向后兼容；归档低频 `.bat` 至 `scripts/`；**零表结构变更、零行为漂移**（黄金快照与本机实库只读指纹 0 差异）。 |
| `v1.11.0` | 2026-12-11 | Migrations / Diagnostics / Regression Net | **新增** SQLite 与 DuckDB `schema_migrations` 版本留痕表（同步维护 SQLite `PRAGMA user_version` 与升级前 `<data_dir>/backups/` 原子滚动备份）；**新增** `src/migrations.py`（`MigrationStep`、`SchemaStatus`、Class A/B/C 兼容性分级规范）与严格只读体检工具 `src/diagnostics.py`（`DiagnosticReport`、`collect_readonly_diagnostics`、`compare_diagnostic_fingerprints`）；**新增** 4 套防回归测试（`test_migrations.py`、`test_ui_smoke.py`、`test_e2e_pipeline.py`、`test_golden_regression.py`）。 |
| `v1.10.0` | 2026-12-10 | SQLite / Config / Models / Perf APIs | **新增** SQLite 表 `sync_job_logs` 及按月文件契约 `data/logs/sync_jobs_YYYYMM.jsonl` (`schema_version=1`)；**新增** `JobLogRecord` 模型与 `src/job_logger.py`；**扩展** `LocalConfig.log_dir`、`PipelineStepResult(metrics, elapsed_sec)`、`SyncJobSnapshot(job_type, trigger_source, params, updates_summary, db_delta, extra)`；**新增**单连接批量读接口 `load_stock_kline_duckdb_payload()`、`load_stocks_preclose_on_date()` 与 `ui/common.py` WAL 指纹缓存层；**建立**本文档及 `tests/test_contracts.py` 自动化防漂移守卫。 |
| `v1.9.0` | 2026-12-10 | Models / K-Line APIs | **新增** `src/kline_engine.py`（`StockKlineBundle`、`compute_qfq_bars_and_mas`、`sync_single_stock_recent_bars`、`load_stock_kline_bundle`）与 `ui/stock_viewer.py`；**新增** `load_stock_search_catalog`、`load_stock_meta_one`、`load_stock_dragon_waves`、`load_recent_market_trade_dates`；**扩展** `load_stock_kline()` 返回 `tradestatus`。 |
| `v1.8.0` | 2026-12-10 | UI Navigation Contract | **确立** `ui/common.py::WORKSPACE_NAV`（4 工作区 × 11 子视图）与 `PAGE_TOC_MAP` 契约，引入 `tests/test_ui_navigation.py` 入口签名与锚点守卫。 |
| `v1.7.1–v1.7.2` | 2026-12-10 | Local Config Contract | **新增** `src/config.py::LocalConfig` 与 `config.local.example.toml` 契约及 `python -m src.config` 脱敏诊断 CLI。 |
| `v1.7.0` | 2026-12-09 | DuckDB / Anomaly Models | **新增** DuckDB 表 `index_daily_bars`、`recent_qfq_bars` 及 `AnomalyScanResult`。 |
| `v1.6.0` | 2026-12-09 | SQLite / Async Models | **新增** SQLite 表 `ui_usage_events`、`SyncJobSnapshot` 与 `SyncJobManager`。 |
| `v1.4.0–v1.5.0` | 2026-12-08 | DuckDB / Pipeline Models | **新增** DuckDB 表 `concept_meta`、`stock_concepts`、`concept_daily`、`theme_waves`、`dragon_candidates`、`bars_5m`、`stock_f10_checkpoint` 及 `ConceptSyncReport`、`Sync5mReport`、`PipelineOptions`、`PipelineStepResult`、`PipelineReport`。 |
| `v1.1.0–v1.3.0` | 2026-12-08 | SQLite / DuckDB / Trade & Strategy | **新增** SQLite 表 `trade_executions`、`trade_round_trips`、`strategy_runs`、`strategy_signals`；**新增** DuckDB 底座 `stock_meta`、`daily_bars`、`sync_checkpoint`、`hist_market_daily`、`hist_industry_daily` 及 `ImportParseResult`、`HistorySyncReport`、`ParamSpec`、`BacktestConfig`、`BacktestResult`。 |
| `v1.0.0` | 2026-12-01 | Initial SQLite Schema | **初始化** 6 张核心盘后表（`daily_summary`、`zt_pool`、`prev_zt_pool`、`zb_pool`、`dt_pool`、`tier_promotions`）与 `SyncResult`。 |
