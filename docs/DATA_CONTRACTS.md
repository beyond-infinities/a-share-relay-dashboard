# 数据结构、模型与接口契约手册 (DATA CONTRACTS)

> **单一事实来源 (Single Source of Truth)** · 当前契约基线 **`v1.16.0-dev`**（2026-12-16）
> **维护纪律**：遵循 `.agents/rules/dev-standards-and-contracts.md`，任何新增或修改 SQLite/DuckDB 表结构、Python `@dataclass` 模型、本地结构化文件格式、外部数据源接口或跨模块公开函数签名，**必须同步更新本文件并在文末「契约变更留痕 (Contract Changelog)」追加记录**；离线测试套件 `tests/test_contracts.py` 会自动拦截遗漏。

---

## 1. SQLite (`data/market.db`, WAL 模式) — 全部 13 张表

所有 `trade_date` 均统一为 8 位字符串 `YYYYMMDD`；6 位股票代码 `code` 统一零填充（如 `000158`）。默认路径由 `src/config.py::get_default_market_db_path()` 解析。

| 表名 | 主键 / 唯一约束 | 写入模块 | 核心字段与业务语义 | 数据保护红线 |
| :--- | :--- | :--- | :--- | :--- |
| `daily_summary` | `PK (trade_date)` | `src/db.py` (`save_day_snapshot` / `update_daily_note`) | `zt_count`, `lianban_count`, `dt_count`, `zb_count`, `zb_rate`, `max_height`, `prev_zt_*`, `prev_lb_*`, `promo_1_to_2_rate`, `promo_2_to_3_rate`, `promo_lb_rate`, `sh_index_close`, `sh_index_pct`, `total_amount`, `emotion_score`, `emotion_phase`, `notes`, `synced_at` | **重抓覆盖时必须无条件保留用户 `notes`** |
| `zt_pool` | `PK (trade_date, code)` | `src/db.py` | 当日涨停池：`name`, `pct_chg`, `close_price`, `amount`, `float_mv`, `total_mv`, `turnover_rate`, `seal_amount`, `first_seal_time`, `last_seal_time`, `bomb_count`, `limit_stat`, `lianban_count`, `industry` | 单副本按日替换 |
| `prev_zt_pool` | `PK (trade_date, code)` | `src/db.py` | 昨日涨停今日表现：`yesterday_lianban`, `yesterday_seal_time`, `pct_chg`, `close_price`, `limit_up_price`, `turnover_rate`, `speed`, `amplitude`, `today_promoted`, `today_lianban`, `industry` | 单副本按日替换 |
| `zb_pool` | `PK (trade_date, code)` | `src/db.py` | 当日炸板池：`pct_chg`, `close_price`, `limit_up_price`, `amount`, `turnover_rate`, `first_seal_time`, `bomb_count`, `limit_stat`, `amplitude`, `industry` | 东财仅留 30 天，本地永久留存 |
| `dt_pool` | `PK (trade_date, code)` | `src/db.py` | 当日跌停池：`pct_chg`, `close_price`, `amount`, `turnover_rate`, `seal_amount`, `last_seal_time`, `board_amount`, `continuous_dt`, `open_count`, `industry` | 网络异常时禁止写 0 覆盖 |
| `tier_promotions` | `PK (trade_date, from_tier)` | `src/db.py` | 4 级晋级漏斗（`from_tier` ∈ `{1,2,3,4}`）：`tier_label`, `from_count`, `promoted_count`, `promotion_rate`, `avg_pct`, `win_rate`, `promoted_stocks_json` | 按日由 `zt_pool` × `prev_zt_pool` 计算 |
| `trade_executions` | `PK (id)`, `UNIQUE (exec_hash)` | `src/db.py` (`insert_trade_executions`) | 原始交割单成交流水：`exec_hash` (SHA-256 去重), `trade_date`, `trade_time`, `code`, `name`, `side` (`BUY`/`SELL`), `price`, `quantity`, `amount`, `commission`, `stamp_duty`, `transfer_fee`, `net_cash_flow`, `source`, `order_id`, `notes`, `imported_at` | **用户资产红线：任何同步不得删除或篡改** |
| `trade_round_trips` | `PK (id)`, `UNIQUE (trip_key)` | `src/trade_analytics.py` -> `src/db.py` (`replace_round_trips`) | FIFO 撮合交易回合：`code`, `name`, `entry_date`, `exit_date`, `status` (`CLOSED`/`OPEN`), `buy_qty`, `sell_qty`, `avg_buy_price`, `avg_sell_price`, `buy_amount`, `sell_amount`, `total_fees`, `net_pnl`, `return_pct`, `holding_days`, `entry_emotion_*`, `entry_tier_label`, `entry_amount_ratio`, `entry_sector_rank`, `entry_bs_diagnosis`, `exit_bs_diagnosis`, `post_exit_3d_max_pct`, `strategy_tag`, `mistake_tag`, `review_note` | **重算归因时按 `trip_key` 严格保留主观 `strategy_tag` / `mistake_tag` / `review_note`** |
| `strategy_runs` | `PK (run_id)` | `src/db.py` (`save_strategy_run`) | 已保存历史回测记录：`strategy_name`, `params_json`, `start_date`, `end_date`, `total_return_pct`, `win_rate`, `profit_factor`, `max_drawdown_pct`, `trade_count`, `equity_curve_json`, `created_at` | 只增不覆盖 |
| `strategy_signals` | `PK (trade_date, strategy_name, code)` | `src/db.py` (`save_strategy_signals`) | 盘后策略探测信号：`name`, `signal_type`, `score`, `reason`, `notified`, `created_at` | 幂等 Upsert |
| `ui_usage_events` | `PK (id)` | `src/db.py` (`record_usage_event`) | 纯本地频次埋点：`event_time`, `event_date`, `page_name`, `action_name`, `detail` | 100% 本地统计、失败静默兜底 |
| `sync_job_logs` | `PK (job_id)` | `src/job_logger.py` (`persist_job_log`) | 后台/单步任务审计日志：`schema_version`, `job_type`, `trigger_source`, `title`, `status`, `started_at`, `finished_at`, `elapsed_sec`, `params_json`, `steps_json`, `updates_summary`, `db_delta_json`, `logs_json`, `warnings_json`, `errors_json`, `extra_json` | 敏感参数自动脱敏；与应用重启解耦持久化 |
| `schema_migrations` | `PK (version)` | `src/migrations.py` (`run_sqlite_migrations`) | Schema 版本留痕：`version`, `name`, `applied_at`, `notes`（同步维护 `PRAGMA user_version`） | 升级现有老库前自动 WAL-safe 备份至 `<data_dir>/backups/`（保留最近 3 份） |

---

## 2. DuckDB (`data/history.duckdb`) — 全部 15 张表

所有连接必须经过 `src/history_store.py::get_history_connection()`（按文件路径 `threading.RLock` 串行化）。默认路径由 `src/config.py::get_default_history_db_path()` 解析。

| 表名 | 主键 | 写入模块 | 核心字段与业务语义 | 性能与业务约束 |
| :--- | :--- | :--- | :--- | :--- |
| `stock_meta` | `PK (code)` | `src/history_sync.py` -> `upsert_stock_meta` | 全 A 股元数据：`bs_code`, `name`, `industry` (证监会行业), `board` (`MAIN`/`CHINEXT`/`STAR`/`BSE`), `limit_pct`, `updated_at` | 用于全局搜股目录与板块涨跌幅判定 |
| `daily_bars` | `PK (trade_date, code)` | `src/history_sync.py` / `src/kline_engine.py` -> `upsert_daily_bars` | 3 年全市场**不复权**日线：`open`, `high`, `low`, `close`, `preclose`, `volume`, `amount`, `turnover`, `pct_chg`, `is_st`, `tradestatus`, `is_zt`, `is_dt`, `touched_zt`, `lianban_count` | **严格单副本不复权**（保涨跌停精确性）；前复权由 `preclose/prev_close` 链式实时还原 |
| `sync_checkpoint` | `PK (code)` | `src/history_sync.py` / `src/kline_engine.py` | 个股断点续传位点：`last_synced_date`, `row_count`, `updated_at` | 单股补齐仅推进至实际拉取到的 `max_td` |
| `hist_market_daily` | `PK (trade_date)` | `src/history_sync.py` (`rebuild_historical_emotion`) | 3 年重建全市场情绪：`zt_count`, `lianban_count`, `dt_count`, `zb_count`, `zb_rate`, `max_height`, `up_count`, `down_count`, `total_amount`, `amount_ma5`, `amount_ratio_ma5`, `prev_zt_avg_pct`, `prev_lb_avg_pct`, `prev_zt_win_rate`, `promo_1_to_2_rate`, `promo_2_to_3_rate`, `promo_lb_rate`, `emotion_score`, `emotion_phase`, `top_industries_json` | 供策略回测与交割单历史情绪匹配 |
| `hist_industry_daily` | `PK (trade_date, industry)` | `src/history_sync.py` (`rebuild_historical_emotion`) | 3 年行业热度排名：`zt_count`, `lianban_count`, `max_height`, `avg_pct`, `total_amount`, `rank_by_zt` | 交割单与策略按证监会行业关联 |
| `concept_meta` | `PK (concept_code)` | `src/concept_sync.py` / `src/history_store.py` | 概念板块元数据：`concept_name`, `member_count`, `is_noise`, `updated_at`（前缀 `CUSTOM_*` / `EM_*`） | **`CUSTOM_*` 置顶且永不被 F10 自动覆盖** |
| `stock_concepts` | `PK (concept_code, code)` | `src/concept_sync.py` / `src/history_store.py` | 多对多概念标签映射：`concept_code`, `concept_name`, `code` | 标签自由重叠、底层行情不复制 |
| `concept_daily` | `PK (trade_date, concept_code)` | `src/concept_sync.py` (`rebuild_concept_daily`) | 概念日度强度：`member_count`, `zt_count`, `zt_20cm_count`, `zt_10cm_count`, `has_resonance`, `lianban_count`, `max_height`, `zb_count`, `zb_rate`, `avg_pct`, `up_ratio`, `total_amount`, `rank_by_zt` | 支持 `incremental_days=30` 极速增量合并 |
| `theme_waves` | `PK (wave_id)` | `src/theme_engine.py` (`build_theme_waves_and_dragons`) | 主线波段状态机：`concept_code`, `concept_name`, `launch_date`, `end_date`, `status` (`ACTIVE`/`ENDED`), `duration_days`, `sustained_3d`, `launch_score`, `has_launch_resonance`, `peak_zt_count`, `peak_max_height`, `divergence_dates_json` | 30 天活跃窗口增量合并保留完整历史 |
| `dragon_candidates` | `PK (wave_id, trade_date, code)` | `src/theme_engine.py` | 波段 Top-3 剪枝核心龙头评分：`concept_code`, `concept_name`, `name`, `wave_day_num`, `cum_ret_since_launch`, `gain_rank_in_theme`, `lianban_count`, `is_divergence_day`, `daily_initiative_score`, `intraday_5m_score`, `total_dragon_score`, `evidence_tags`, `close_above_vwap`, `above_vwap_ratio`, `intraday_div_to_zt`, `first_mover_rank` | 展示时按「主线 × 龙头」平铺不裁剪 |
| `bars_5m` | `PK (trade_date, bar_time, code)` | `src/theme_engine.py` (`sync_pruned_5m_bars`) | 仅分歧日剪枝核心标的 5 分钟 K 线：`open`, `high`, `low`, `close`, `volume`, `amount` | 仅拉取剪枝分歧日，严控库体积 |
| `stock_f10_checkpoint` | `PK (code)` | `src/concept_sync.py` (`upsert_f10_stock_concepts`) | 个股 F10 打标缓存检查点：`tag_count`, `updated_at` | 避免重复抓取已打标股票 |
| `index_daily_bars` | `PK (trade_date, index_code)` | `src/anomaly_monitor.py` (`sync_benchmark_indices`) | 4 条交易所监管基准指数收盘价：`sh000002`, `sz399107`, `sz399102`, `sh000688` + `close`, `pct_chg` | 腾讯主源 + 新浪兜底；兼作轻量交易日历 |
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

<a id="review-intraday"></a>
### 3.4 盘后个股分时 `<data_dir>/review_intraday/YYYYMMDD/六位代码.json`

- 在仓库根目录用项目 Python 运行 `-m src.review_intraday --date YYYYMMDD --codes 代码 [代码 ...] [--sync] [--at HH:MM[:SS]] [--last N]`。仅沪深 A 股收盘后复盘，按北京时间。默认离线，显式 `--sync` 只顺序补缺。先单连接只读核对同日 `daily_bars`，要求交易状态正常，量与开高低收均为有限正数。无法核对时不写。联网时释放库锁。下载尝试按次记录维护日志，仅记日期、汇总计数和错误类别。
- UTF-8 JSON v1 含 `schema_version=1`、`source="sina_1m"`、`trade_date`、`code`、`bars`。每条为 `[HH:MM, open, high, low, close, volume, amount]`，未复权价格与该分钟成交额用元，成交量用股。只保存指定股日，按时间升序。新浪常规样本含 09:31–11:30、13:01–14:57 和 15:00 共 238 点，开盘成交合入首条，收盘竞价合入末条。缺项、重复、日线开高低收不符或请求失败均保留原文件。独立于龙头雷达的 `bars_5m`。
- **整批检查**　参数错误退出 2。`--sync` 目标命中禁止回写目录，或已有日线库查询失败时退出 1。以上情况标准输出为空，原因写入标准错误，不请求行情、不写缓存。日线库文件不存在时仍进入逐股处理。
- **逐股输出**　按输入首次出现顺序去重，标准输出每个代码一行 JSON，含 `code, trade_date, status`。缺库或缺有效日线返回 `no_daily`。成功为 `cached` 或 `synced`，`bars` 返回截至指定时刻已结束的末 N 条（默认 1 条，默认截止 15:00），各条含 `time, open, high, low, close, volume, amount, vwap`。均价为当日截至该条的累计成交额除以累计成交股数，零量时为 null。首条之前返回空数组。无未来分钟、无秒内先后推断。
- **整次退出码**　全部成功退出 0。任一股票失败或维护日志写入失败退出 1，保留逐股输出与已保存的缓存。日志失败另报标准错误。逐股判断使用 `status`，仅非空成功行可用于核对分时。

---

<a id="agent-coordination"></a>
### 3.5 本机工程协作 `.agent-local/`

[协作命令](../scripts/agent_coordination.py)仅用于原始主工作树。JSON 文件用 UTF-8，会话用线程标识的 SHA-256 摘要，时间用 UTC。文件整体忽略，独立于应用双库和业务日志。登记仍用 v1，需求与回执新增 v2。

终端 JSON 对非 ASCII 字符转义，解析后恢复原文。配置缺失沿用默认值，已存在却无法加载时仅保留 `status`、`inbox` 和 `roles` 诊断，拒绝预检和写入。

- `state.json` 保存 `owner, task, branch, head, paths, updated, nonce, action`。空闲时 owner、task 为空，paths 为空数组。revision 为原始文件 SHA-256，未初始化为 `empty`。切换前保留旧文件为 `history-<revision>.bak`。损坏时只读报告摘要，不视为空闲。
- `<id>.request.json` 原文不可变。v1 含 `id, role, summary, created`，id 为 32 位小写十六进制。v2 增加 `proposer, kind, priority, blocking, steps, expected, criteria`。来源、提议值与后续评审结果分开。短格式可先留空，评审必须补齐类型、优先级、阻塞、预期、验收标准和目标版本。
- `<id>.receipt.json` v1 的 `id, status, note, updated, owner` 仍可读，标记历史来源，旧 done 不补造用户验收，旧 active 和 deferred 重新评审后再开发。读取不迁移。v2 含 `id, request_hash, legacy, events`，保留旧回执和顺序历史。每个事件记录 `status, role, actor, note, updated, by_user`，评审附 `plan`，重复项附 `duplicate_of`。读取时校验原文摘要和流转规则。无回执为 pending。损坏条目单列，不覆盖或隐藏其他需求。
- `status / inbox / check / audit` 只读。`claim / plan / release / takeover / reset / request / triage / confirm / duplicate / verdict / reply` 仅写本机协作文件。固定 `write.lock` 短时非阻塞系统锁内重读，原子替换单个文件。需求更新核对 `ticket`（原文与当前回执摘要合成的 SHA-256），工程操作另核对登记 revision、会话、分支和 HEAD。命令返回 JSON，成功退出 0，拒绝或不可用退出 1，参数错误退出 2。详见[协作约定](AI_COLLABORATION.md)和[需求流程](REQUESTS.md)。
- `inbox` 返回 items 和 damaged。每项提供原文、当前 plan、receipt、ticket，重复项含主单当前结果。按 ID 查询附 history 和 legacy。`--brief` 只读摘要，`--open` 排除已关闭及已归并项。缺原文的孤立回执列入 damaged，不自动重建。PM 可用 `verdict` 记录用户验收或退回，主写据此关闭或返工。用户当面向主写验收时可直接留证关闭。

### 3.6 项目级 Codex 岗位（公开配置）

仅 `.codex/agents/` 下的 `relay_pm.toml`、`relay_engineer.toml`、`relay_journal.toml`、`relay_sync.toml` 和 `relay_qa.toml` 纳入工程精确路径白名单。文件名与 `name` 一致，`description` 说明用途，`developer_instructions` 约束任务和交接，`features` 仅可关闭能力。不改变主写登记、角色授权、客户端信任或模型。五岗均只读返回给父会话。

`python -B -m scripts.agent_coordination roles [岗位名] [--id 需求编号]` 是本机只读检查。输出 `profiles` 含 name、role（对应业务分工）、description 和 access（固定 readonly）。指定需求时仅附 `request` 的 id、source、stage、kind、priority、blocking，不回传自由文本、身份、票据或工程登记。缺失、损坏或不符合约定时报错，禁止将结果视作已调度的证明。参见[岗位使用与验证](NATIVE_AGENTS.md)。

---

## 4. 核心 Python 数据模型 (`@dataclass`) 清单

| 模型名 | 定义位置 | 核心字段与职责 |
| :--- | :--- | :--- |
| `ReviewReport` | `src/review_report.py` | `status` 与按 §3.3 顺序排列的 `sections`（标题、正文对）。仅 `ready` 携带正文。 |
| `LocalConfig` | `src/config.py` | `repo_root`, `venv_python`, `data_dir`, `market_db_path`, `history_db_path`, `log_dir`, `forbidden_legacy_paths`, `bypass_proxy`, `git_push_proxy`, `git_safe_directory`, `git_remote_name`, `git_default_branch`, `webhook_url`, `config_file`, `config_loaded` |
| `SyncResult` | `src/sync.py` | `synced_dates`, `skipped_dates`, `warnings`（盘后 EOD 同步返回） |
| `HistorySyncReport` | `src/history_sync.py` | `total_stocks`, `synced_stocks`, `skipped_stocks`, `bars_written`, `rebuilt_days`, `errors` |
| `DailyBarsGapStatus` | `src/history_sync.py` | `target_date`, `duckdb_max_date`, `bulk_max_date`, `gap_trading_days`, `missing_dates`, `stock_meta_count`, `daily_bar_stock_count`, `latest_day_coverage`, `today_covered`, `needs_manual_backfill`, `suggested_backfill_days`, `strategy_tier`（离线优先日K断档诊断） |
| `DailyTxSyncReport` | `src/history_sync.py` | `target_date`, `quote_date`, `skipped_reason`, `total_universe`, `fetched_quotes`, `active_written`, `suspended_written`, `bars_written`, `checkpoints_advanced`, `checkpoints_held_due_to_gap`, `meta_bootstrapped`, `rebuilt_days`, `errors` |
| `SmartGapSyncReport` | `src/history_sync.py` | `target_date`, `strategy_tier`, `gap_before`, `gap_after`, `missing_dates_before`, `missing_dates_after`, `tx_bars_written`, `bs_active_stocks_synced`, `bs_bars_written`, `rebuilt_days`, `needs_manual_backfill`, `suggested_backfill_days`, `warnings`, `errors` |
| `ConceptSyncReport` | `src/concept_sync.py` | `total_boards`, `synced_boards`, `skipped_noise`, `skipped_cached`, `total_links`, `rebuilt_rows`, `errors` |
| `Sync5mReport` | `src/theme_engine.py` | `target_pairs`, `unique_stocks`, `bars_written`, `rescored_rows`, `errors` |
| `AnomalyScanResult` | `src/anomaly_monitor.py` | `as_of_date`, `duckdb_max_date`, `qfq_max_date`, `blended_dates`, `has_index_data`, `scanned_stocks`, `near_10d_count`, `triggered_10d_count`, `near_30d_count`, `triggered_30d_count`, `zt_tomorrow_trigger_count`, `alerts_df`, `badge_map` |
| `StockKlineBundle` | `src/kline_engine.py` | `code`, `name`, `industry`, `board`, `limit_pct`, `bars`, `local_max_date`, `data_max_date`, `as_of_date`, `missing_trade_days`, `live_bar_used`, `freshness_note`, `concept_tags`, `anomaly_info`, `waves`, `executions`, `round_trips` |
| `ImportParseResult` | `src/trade_importer.py` | `records`, `skipped_rows`, `warnings`, `detected_columns` |
| `ParamSpec` | `src/strategy_engine.py` | `name`, `label`, `kind`, `default`, `min_val`, `max_val`, `step`, `help_text` |
| `BacktestConfig` | `src/strategy_engine.py` | `start_date`, `end_date`, `initial_capital`, `max_positions`, `entry_mode`, `exit_mode`, `hold_days`, `keep_holding_if_zt`, `max_open_gap_pct`, `commission_rate`, `min_commission`, `stamp_duty_rate`, `slippage_bps` |
| `BacktestResult` | `src/strategy_engine.py` | `strategy_name`, `strategy_title`, `params`, `config`, `metrics`, `equity_curve`, `trades`, `skipped_signals` |
| `PipelineOptions` | `src/pipeline.py` | `sync_eod`, `eod_days`, `eod_force`, `history_mode` (`none`/`smart_gap`/`today_tx`/`recent_n_days`/`active_core`/`trades_only`/`full_market`), `history_years`, `history_lookback_days`, `history_repair_gaps`, `history_max_auto_gap_days`, `sync_concepts`, `concept_lookback_days`, `concept_force`, `concept_workers`, `rebuild_waves`, `wave_mode`, `wave_incremental_days`, `sync_5m`, `days_5m`, `refresh_trades` |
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
| 涨停/昨涨/炸板/跌停池 | `ak.stock_zt_pool*_em(date)` (东财 `push2ex`) | `src/fetcher.py` | 校验 `_verify_eastmoney_qdate()`；`zb`/`dt` 仅支持近 30 天；空跌停池捕 `TypeError` |
| 大盘与 4 条监管基准指数 | 主源 `ak.index_zh_daily_tx` / 兜底 `ak.index_zh_daily_sina` | `src/fetcher.py`, `src/anomaly_monitor.py` | 禁用 `push2his`；对标 `sh000002`/`sz399107`/`sz399102`/`sh000688` |
| 历史日线 / 前复权 / 5m 线 | Baostock `query_history_k_data_plus` (`adjustflag='3'/'2'`, `frequency='d'/'5'`) | `src/history_sync.py`, `src/theme_engine.py`, `src/anomaly_monitor.py`, `src/kline_engine.py` | 必须设 `socket.setdefaulttimeout(15-20s)` 并在 `finally` 恢复 + `bs.logout()` |
| 盘后复盘按需 1 分钟线 | 新浪 `quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData`，`scale=1` | `src/review_intraday.py` | 近期滚动窗口，按目标日过滤。仅传行情代码和行情参数，独立 Session 遵循代理配置，有限超时。详见 [§3.4](#review-intraday)。 |
| 当日实时收盘/单股与全市场 OHLCV | `https://qt.gtimg.cn/q={sh/sz}{code}` | `src/common/tx_quotes.py` (`anomaly_monitor.py`, `kline_engine.py`, `history_sync.py`) | 独立 `requests.Session()`（`trust_env = not bypass_proxy`）；全市场批同步每批 60–80 股 + 15:00/报价时间戳收盘守卫 + `volume<=0` 停牌零价守卫；K 线单股仅在 `len(missing_days)==1` 触发，超时 `(1.5, 2.5)` |
| 现代概念多标签 | `emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax` | `src/concept_sync.py` | 仅取 `IS_PRECISE is not None`；禁用 `push2` 概念分页 |

### 5.2 核心跨模块公开接口约定

<a id="tzzb-reconciliation"></a>
**账本同步只读检查**　[交割单同步技能](../.agents/skills/sync-tzzb-trades/SKILL.md) 调用 `src/tzzb_reconciliation.py`。两个函数仅查询传入的 SQLite 连接，不请求账本、不写库。库表和成交哈希均无账户字段，调用方须先核实本库与本批来源均属同一账户。仅 `same_account=True` 可继续，其他情况仅分来源核对。

- `money_history_start(conn, *, same_account, end_date, requested_from=None, covered_through=None, agreed_from=None) -> str` 返回含首日的查询起点。日期为有效的八位 `YYYYMMDD` 字符串。用户明确指定的起点优先。否则从同一账户连续核对到的日期与更早的账本待核费日期中取早者。无可信覆盖时回到已约定起点。仅在本机交接中记录连续核对范围，不能用最新成交日推算覆盖。
- `check_execution_changes(conn, changes, *, same_account) -> None` 接收已逐笔配对后的拟写完整记录。补全带原 `id`，新增不带 `id`。无委托号用空字符串，预检拒绝预览占位值 `row-数字` 和 `nan`。用 `compute_execution_hash` 核对最终哈希，排查重复修改、批内冲突和与库中其他行的冲突。调用方负责核对成交要素、笔数和权限。
- 账户不明、范围无效或冲突均以 `ValueError` 拒绝该操作。冲突组留待核实，不以 `INSERT OR IGNORE` 的跳过数认定重复成交。

- **本地复盘报告**　`src/review_report.py::load_review_report(trade_date: str, *, data_dir: Path | None = None) -> ReviewReport`。只在「简报与笔记」有匹配快照时按日读取，无缓存、不建目录、不回退到其他日期。状态为 `ready`、`missing`（目录或文件缺失）、`invalid`（日期参数、编码、结构、版本或大小不合约）、`date_mismatch`（报告日期与所选日不同）或 `unreadable`（路径不支持或读取失败）。异常仅在报告区提示。编辑器草稿按日保留在当前会话，只有显式保存笔记才更新该日 `daily_summary.notes`。
- **K 线单连接聚合读**：`src/history_store.py::load_stock_kline_duckdb_payload(code, benchmark_index=...)` → `src/kline_engine.py::load_stock_kline_bundle(...)` → `ui/common.py::cached_stock_kline_bundle(..., db_fp)` → `ui/stock_viewer.py::render_stock_kline_panel(...)`
- **异动监管扫描**：`src/anomaly_monitor.py::scan_market_severe_anomalies(...)` → `ui/common.py::cached_scan_severe_anomalies(..., db_fp)`（高标/连板页共享指纹缓存）
- **后台异步任务与审计日志**：`ui/common.py::get_sync_job_manager()` → `SyncJobManager.submit_pipeline(...)` / `submit_task(...)` → `src/job_logger.py::persist_job_log(...)`（SQLite + JSONL）
- **后台任务通知**由同一个 `SyncJobManager` 的所有页面共享。`poll_notification() -> tuple[SyncJobSnapshot | None, bool]` 优先返回运行中进度，否则返回本实例最近一次尚未确认的完成或失败快照，无待处理项时返回 `(None, False)`。锁内仅首次取得该终态的调用返回 `True`，用于一次性 Toast。新任务结束会替换旧通知。`acknowledge_notification(job_id: str) -> None` 只确认匹配的任务，重复或过期确认无效。通知不写库，重启恢复的日志仅供 `get_history()` 和 `get_latest_snapshot()` 查询。
- **页面就绪提示**由 `app.main()` 在连板、简报、情绪、异动、题材轮动、龙头及策略页通过 `bind_render_readiness_report()` 共享本次渲染的报告。`render_readiness_banner()` 只在有缺项时展示，补齐操作由用户主动提交。连板与简报空库快捷操作分别补近 15 个和 1 个交易日的盘后数据，均关闭交割单归因。同步中心提供分档向导，K 线弹窗独立检查缺口。
- **盘后同步与交割单归因**：直接调用 `src/sync.py` 的 `sync_latest_n_days` 或 `sync_trade_dates` 时，关键字参数 `refresh_trades=True` 保留成功写入快照后刷新归因的默认行为。统一流水线在第 1 阶段传入 `False`，仅第 5 阶段按 `PipelineOptions.refresh_trades` 使用任务指定的双库刷新一次。关闭时不触发归因，盘后阶段仍尝试更新监管基准指数与候选股前复权缓存。
- **UI 导航单一事实来源**：`ui/common.py::WORKSPACE_NAV`、`VIEW_LABELS`、`PAGE_TOC_MAP` 与 `app.py` 路由、`ui/tab_*.py` 签名由 `tests/test_ui_navigation.py` 强校验。
- **版本化 Schema 迁移与只读体检**：`src/migrations.py::run_sqlite_migrations` / `run_duckdb_migrations` / `get_*_schema_status`（由 `tests/test_migrations.py` 守护 3 代历史老库升级）；`src/diagnostics.py::collect_readonly_diagnostics` / `compare_diagnostic_fingerprints`（严格只读，零写库零联网，用于重构前后指纹对比）。
- **共享公共底座 (`src/common/*`) 与存储/界面门面兼容**：`src/common/stock_codes.py`（板块/涨跌幅/基准/ETF/符号转换）、`src/common/http_client.py`（线程安全 `http_session`）、`src/common/tx_quotes.py`（统一 `qt.gtimg.cn` 单股与批量行情客户端）、`src/common/baostock_client.py`（统一 `baostock_session` 超时保护与登出）；`src/db.py`、`src/history_store.py`、`ui/tab_market.py` 作为 100% 向后兼容的薄门面分别转发至 `src/storage/sqlite_*.py`、`src/storage/duckdb_*.py` 与 `ui/tab_{relay,anomaly,emotion,theme,journal}.py`。
- **当日增量日K与分层断档回溯引擎 (`src/history_sync.py` → `src/pipeline.py` → `ui/`)**：`compute_daily_bars_gap_from_coverage()` / `detect_daily_bars_gap()`（离线优先 50% 覆盖口径检测尾端与内部断档）→ `ui/common.py::cached_daily_bars_gap(db_fp)`（WAL 指纹缓存，零写库零联网）→ `ui/components/sync_actions.py::render_daily_bars_gap_banner()`（`>7d` 顶部断档黄条一键回溯近 N 天）；`sync_daily_bars_today_tx()`（双层 15:00 收盘守卫 + 停牌 `tradestatus=0` 防零价 + `load_prev_lianban_map` 单 SQL 连板接续 + 断档感知 checkpoint 推进）、`sync_recent_gap_smart()`（`gap=0/1/2..7/>7` 最少接口分层同步）、`sync_baostock_history(lookback_days, start_date, scope, repair_gaps)`（仅按实际 `max_td` 推进 checkpoint，消除 17:30 前误推进缺陷）与 `rebuild_historical_emotion(incremental_days=...)`（15 日预热窗口原子增量重算），已全面接入 `src/pipeline.py::run_unified_sync_pipeline` 7 种 `history_mode`、侧边栏一键盘后快同步及 `ui/tab_sync.py` 同步中心②卡片。
- **双库数据就绪度诊断与 3 档冷启动向导 (`src/data_readiness.py` → `ui/common.py` → `ui/tab_sync.py`)**：`evaluate_data_readiness()`（单 SQLite `?mode=ro` + 单 DuckDB `read_only=True` 连接、零联网零写库零建空文件、与 `detect_daily_bars_gap()` 共享 `compute_daily_bars_gap_from_coverage()` 同口径，输出 5 维健康指标与全部 11 个子视图结构化 `ReadinessHint`）+ `get_starter_packs()` / `get_starter_pack(pack_id)`（定义 3 档冷启动向导 `PipelineOptions`）→ `ui/common.py::cached_data_readiness(db_fp)`（WAL 指纹缓存）→ `ui/tab_sync.py::_render_cold_start_wizard()`（冷启动自动展开、数据就绪后自动折叠，锚点 `sync-wizard` 已纳入 `PAGE_TOC_MAP["sync_center"]`）。

### 所选复盘日的市场广度与涨幅分布

- `src/market_breadth.py::load_market_breadth(trade_date, *, db_path=DEFAULT_HISTORY_DB_PATH)` 仅在一个只读连接内查询该日（`YYYYMMDD`）的 `daily_bars` 和 `hist_market_daily`。缺库、缺表、缺行按相应来源无记录处理。读库异常由页面单独提示。无建库、补数或回写。
- 每个代码按日线主键只计一次。先排除 `tradestatus` 非 1 的记录，再排除涨跌幅为空、NaN 或无穷的记录。明细数等于可计算样本数加两类排除数。沿用历史重建对 `pct_chg` 正负的判断，不舍入、不分档。零值可能来自导入兜底，只称「记录为零」。无法据此确认全市场覆盖、未出现的代码或停复牌原因。
- 仅在有可计算样本且有同日重建汇总时比较涨跌家数，其他情况 `summary_matches=None`。汇总只供对照，不能补足缺失明细。原有评分、溢价、昨日连板匹配和分母均保持不变。
- `ui/tab_emotion.py::render_emotion_tab(history_df, trade_date=None)` 由 `app.py` 显式传入侧栏日期，通过 `ui/common.py::cached_market_breadth(trade_date, db_fp)` 按日期与数据库指纹缓存。无日期不查广度，不从最近 60 日趋势推断所选日。

---

## 6. Contract Changelog（契约变更留痕）

| 版本 | 日期 | 变更范围 | 变更明细（表 / 模型 / 接口） |
| :--- | :--- | :--- | :--- |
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
