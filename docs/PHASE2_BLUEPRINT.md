# Phase 2 Blueprint: 统一量化复盘、交割单归因与策略研发平台

> 本文档记录了 2026-12-08 架构讨论后最终敲定的统一底座设计、模块优先级与技术落地路线。

---

## 1. 整体定位与取舍结论

围绕「Review（复盘）+ Trade Analysis（交割单分析）+ Strategy Dev（Make → Test → Probe）+ Messaging（推送）」五大核心能力，确定**高性价比、零服务器运维成本**的演进原则：

1. **先深挖盘后复利，暂缓盘中全天候盯盘**
   - 普通免费 HTTP 接口做 09:15–15:00 高频轮询极易被限流，且未经过历史验证的规则会产生大量噪音告警。
   - **优先落地**：统一数据底座 → **交割单导入与情绪归因分析** → **全市场 2–3 年历史日线底座（DuckDB/Parquet）+ Python 策略回测台** → **盘后信号探测（EOD Probe）+ 可选 Webhook 推送**。
2. **实盘成交同步务实路径**
   - 普通同花顺客户端无官方 API，界面自动化（如 `easytrader`）极易因客户端升级/锁屏失效。
   - **采用插件化适配器**：优先支持同花顺 / 东方财富 / 通用券商 **Excel/CSV 交割单 & 历史成交一键导入（自动列映射 + 哈希去重）**，同时抽象 `TradeSourceAdapter` 接口以便日后开通 `QMT (xtquant)` 时直接对接自动同步。
3. **历史行情粒度**
   - 统一底座保存 **全市场 ~5000 只 A 股近 2–3 年日线**（开高低收、成交额、换手率、复权因子、涨跌停标记），仅对交割单标的或重点复盘股按需拉取分钟线。
4. **策略研发与信号输出**
   - **Python 代码编写策略**（原生支持全市场截面 + 市场情绪周期规则）+ **Streamlit 回测工作台**（净值曲线、胜率、盈亏比、最大回撤、逐笔回测明细，严格执行 `T+1` 与涨跌停流动性约束）。
   - 验证通过的策略一键加入「每日收盘信号探测面板」，并预留飞书/企业微信/Telegram Webhook 推送接口。

---

## 2. 统一数据底座架构

```text
  [ 每日盘后同步 ]                    [ 券商导出 / 手工录入 / QMT ]
   AKShare / Baostock                        CSV / Excel / Form
          │                                          │
          ▼                                          ▼
  ┌─────────────────────────┐              ┌──────────────────────┐
  │  data/history/ (DuckDB) │              │  trade_importer.py   │
  │  全市场 2-3 年日线 OHLCV │              │  格式识别 + 去重入库  │
  └───────────┬─────────────┘              └──────────┬───────────┘
              │                                       │
              └───────────────┬───────────────────────┘
                              ▼
             ┌────────────────────────────────────┐
             │     data/market.db (SQLite)        │
             │  • daily_summary / zt_pool / ...   │
             │  • trade_executions                │
             │  • trade_round_trips               │
             │  • strategy_runs / strategy_signals│
             └────────────────┬───────────────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
  Review 盘后复盘      Trade 交割单情绪归因     Strategy 回测与探测
  (已建成 v1.0.x)      (Phase 2A - 立即落地)   (Phase 2B/2C)
```

---

## 3. 统一数据库扩展 Schema（SQLite `data/market.db`）

在保留现有 6 张表（`daily_summary`、`zt_pool`、`prev_zt_pool`、`zb_pool`、`dt_pool`、`tier_promotions`）的基础上，新增以下表结构：

### 3.1 `trade_executions`（原始成交明细表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `exec_hash` | `TEXT UNIQUE` | `sha256(date|time|code|side|price|qty|amount|order_no)`，防止重复导入 |
| `trade_date` | `TEXT` | 成交日期 `YYYYMMDD`（与 `daily_summary.trade_date` 对齐） |
| `trade_time` | `TEXT` | 成交时间 `HH:MM:SS` |
| `code` | `TEXT` | 6位股票代码（自动补零并剥离 `.SZ/.SH` 后缀） |
| `name` | `TEXT` | 股票名称 |
| `side` | `TEXT` | `BUY` / `SELL` |
| `price` | `REAL` | 成交均价 |
| `quantity` | `INTEGER` | 成交股数（正整数） |
| `amount` | `REAL` | 成交金额（元） |
| `commission` | `REAL` | 佣金 |
| `stamp_duty` | `REAL` | 印花税 |
| `transfer_fee` | `REAL` | 过户费/其他规费 |
| `net_cash_flow` | `REAL` | 资金净变动（买入为负，卖出为正，含费用） |
| `source` | `TEXT` | `ths_export` / `generic_csv` / `manual` / `qmt` |
| `order_id` | `TEXT` | 委托/成交编号 |
| `notes` | `TEXT` | 单笔备注 |
| `imported_at` | `TEXT` | 导入时间 |

### 3.2 `trade_round_trips`（自动撮合回合与情绪归因表）
将同一只股票从建仓到清仓（FIFO 持仓归零，支持分批买入/分批卖出/做T）聚合成一笔完整交易回合：
- **回合指标**：`code`, `name`, `entry_date`, `exit_date`, `status` (`CLOSED` / `OPEN`), `buy_qty`, `sell_qty`, `avg_buy_price`, `avg_sell_price`, `buy_amount`, `sell_amount`, `total_fees`, `net_pnl`, `return_pct`, `holding_days`
- **市场归因字段（自动关联本地 `daily_summary` 与 `zt_pool`）**：
  - `entry_emotion_score`, `entry_emotion_phase`（买入日大盘情绪分与周期阶段）
  - `entry_max_height`（买入日市场空间高度）
  - `entry_is_zt`, `entry_lianban`（买入当天该股是否涨停及连板数，区分 `首板` / `2板` / `3板+` / `非涨停`）
  - `exit_emotion_phase`（卖出日情绪阶段）
- **主观复盘字段**：`strategy_tag`（如 `1进2接力`、`冰点低吸`、`龙头首阴`）、`mistake_tag`（如 `高潮追高`、`情绪退潮未止损`、`卖飞`）、`review_note`

### 3.3 策略与探测预留表（Phase 2B/2C 使用）
- `strategy_runs`: `run_id`, `strategy_name`, `params_json`, `start_date`, `end_date`, `total_return_pct`, `win_rate`, `profit_factor`, `max_drawdown_pct`, `trade_count`, `equity_curve_json`, `created_at`
- `strategy_signals`: `(trade_date, strategy_name, code)` PK, `signal_type`, `score`, `reason`, `notified`, `created_at`

---

## 4. 分期实施路线图

- **Phase 2A（本期立即交付）**：
  1. 升级 `src/db.py`，初始化 `trade_executions`、`trade_round_trips`、`strategy_runs`、`strategy_signals` 四张统一表。
  2. 实现 `src/trade_importer.py`：支持同花顺/东方财富/通用券商 `.csv` / `.xlsx` / `.xls` 编码自动识别（UTF-8 / GB18030 / GBK / 制表符分隔）、常见中文表头自动映射、用户自定义列映射兜底、手工单笔补录、哈希去重。
  3. 实现 `src/trade_analytics.py`：FIFO 回合撮合器（区分已清仓回合与持仓中）、净盈亏/胜率/盈亏比/最大单笔盈亏统计、**自动关联 `daily_summary` 情绪周期与 `zt_pool` 连板高度**、生成按「情绪阶段」「连板层级」「策略标签」拆分的归因矩阵。
  4. 在 `app.py` 新增第 5 个标签页 **`💼 交割单与交易归因`**（含示例模板下载、文件导入/手工录入、核心绩效 KPI、累计盈亏曲线、情绪周期×连板层级胜率归因图、单笔回合复盘打标编辑）。
- **Phase 2B（下一步）**：全市场 2–3 年日线存储层（`DuckDB` + `Baostock`/`AKShare` 增量同步 + 历史涨跌停/情绪重建）。
- **Phase 2C（后续）**：Python 截面策略框架 + Streamlit 回测对比页 + 盘后信号探测（EOD Probe）+ Webhook 推送器。
