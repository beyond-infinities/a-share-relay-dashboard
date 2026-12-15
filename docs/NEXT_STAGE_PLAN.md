# 下一阶段工程与产品演进执行手册（`v1.11.0` – `v1.14.0`）

本文保留 `v1.11.0` 至 `v1.14.0` 的原始分阶段规格。当前进展见 [STATUS.md](../STATUS.md)。

> **架构纪律**：严格遵循 [AGENTS.md](../AGENTS.md)、[docs/DATA_CONTRACTS.md](DATA_CONTRACTS.md) 与 `.agents/rules/*.md`（零付费接口、双库个人数据零丢失、契约防漂移、离线全测试 0 警告）。

---

## 一、核心背景与 5 大既定目标

围绕日常实盘复盘、新用户部署上手与长期代码可维护性，本轮规划确立以下 5 项核心目标：

1. **全市场当日增量日K + 灵活 N 天回溯**：打破当前日线底座“盘后快同步不更新日K、手工同步只能按 1–5 年拉取”的局限，将**当日全市场增量日K**纳入每日盘后快同步，并提供灵活的 **N 天断档回溯（默认 `N=30` 天）**，同时修复 `sync_checkpoint` 在 17:30 前可能误推进导致永久断档的隐蔽缺陷。
2. **新用户初始化体验 & 全站数据就绪度引导**：解决全新部署后看到单日情绪点、空白历史题材、空白龙头雷达却不知应回溯多少天的问题；在同步中心提供分档冷启动向导，并在各功能页就地给出「缺少多少天数据 + 原因 + 一键补齐」提示。
3. **双库 Schema 向前/向后兼容性保障**：为 `market.db` (SQLite) 与 `history.duckdb` (DuckDB) 建立正式的版本化迁移引擎与升级前自动备份，确保老用户已同步的历史日线、复盘笔记、交割单主观标签与 `CUSTOM_*` 自定义精选题材在后续任意版本升级中 100% 可用、零丢失。
4. **代码瘦身、模块化拆分与公共逻辑抽象**：消除腾讯行情、Baostock 会话、股票板块代码、代理绕过 Session 等跨模块重复代码，拆瘦 3 个千行大文件（`src/history_store.py`、`src/db.py`、`ui/tab_market.py`），并保持原导入路径门面 100% 兼容。
5. **可证明“老功能未坏”的多层防回归测试网**：补齐现有 49 个测试的 3 大盲区——**11 个 UI 子页无头渲染冒烟（空库/满库双态）**、**历史老库原地升级兼容性测试**、**重构前后黄金基准快照对比 + 本机实库只读体检命令**。

---

## 二、已确认 / 推荐默认的关键决策

| 决策项 | 当前记录方案 | 说明与备注 |
| :--- | :--- | :--- |
| **执行顺序** | **默认推荐（稳健流）**：`Phase 1 (测试与兼容基座) → Phase 2 (代码瘦身抽底座) → Phase 3 (日K增量与N天回溯) → Phase 4 (新用户引导)` | 先立测试安全网再瘦身，瘦身抽出的 `tx_quotes` / `baostock_client` 直接服务 Phase 3 零返工；若下次会话更急需解决日K滞后，也可在 Phase 1 完成后优先做 Phase 3。 |
| **目录整理力度** | **默认推荐（方案 A · 轻量瘦身 + 门面兼容）**：抽出 `src/common/`、`src/storage/`、`ui/components/`，拆瘦 3 个千行大文件，保留 `src/db.py` / `src/history_store.py` 统一 re-export 门面，低频 `.bat` 归档至 `scripts/`（根目录保留 `run.bat`）。 | 改动面与回归风险最低，所有旧导入与测试 patch 路径平滑兼容，同时把最大单文件行数从 1,300+ 行压至 ≤ 500 行左右。 |
| **每日快同步日K策略** | **已确认**：① 将全市场当日增量日K默认纳入每日盘后快同步；② **断档 ≤ 7 天时自动快补近 7 日（分层最少接口设计）**；③ **断档 > 7 天时顶部弹黄条提示「一键重新补充 N 天缺口（默认 `N=30` 天，可调）」**。 | **最少接口调用设计**：`gap=0` 零请求；`gap=1` 走腾讯批量接口 `qt.gtimg.cn`（~70 次 HTTP 请求 / ~8 秒覆全市场 5,200+ 股，0 次 Baostock）；`2 ≤ gap ≤ 7` 执行「当日全市场批量（~70 次）+ 核心活跃股近 7 日 Baostock 精准补齐（~200–500 股，较全市场减少 ~92% 请求，约 10–25 秒）」；`gap > 7` 走顶部黄条一键后台补齐 N 天（默认 30 天可调，断点自动跳过已最新股票）。 |

---

## 三、分阶段详细执行规格（每阶段对应 1 个独立新会话）

### Phase 1 (`v1.11.0`)：防回归测试安全网 + 双库 Schema 兼容性迁移引擎

- **目标**：在不改变任何现有业务行为的前提下，先搭好“改代码绝不弄坏老功能、升级绝不弄坏老数据库”的自动化护城河。
- **核心改动范围**：
  1. **双库版本化迁移引擎** (`src/common/migrations.py` 或 `src/migrations.py`)：
     - SQLite (`market.db`) 引入 `schema_migrations(version, name, applied_at, notes)` + `PRAGMA user_version`；升级跨版本前自动滚动备份到 `data/backups/market_v{old}_{ts}.db`（保留最近 3 份）。
     - DuckDB (`history.duckdb`) 引入 `schema_migrations(version, name, applied_at, notes)`；支持幂等列探测 (`information_schema.columns`) 与安全 `ALTER TABLE ADD COLUMN`。
     - 老库无版本表时自动认领升级至 `V1` 基线，严格遵守 **Class A（安全增量）/ Class B（衍生表可重算）/ Class C（禁止破坏性变更，需 ADR 与备份）** 三级兼容规范（同步写入 `docs/DATA_CONTRACTS.md` 与 `.agents/rules/dev-standards-and-contracts.md`）。
  2. **老库兼容性测试** (`tests/test_migrations.py`)：
     - 构造模拟 `v1.0.0`、`v1.5.0`、`v1.10.0` 旧表结构（预置模拟复盘笔记、交割单主观标签、`CUSTOM_*` 题材、历史日线），执行最新 `init_db()` / `init_history_db()` 与读写 API，断言 0 报错、0 丢个人数据。
  3. **11 个子页无头 UI 冒烟测试** (`tests/test_ui_smoke.py`)：
     - 用轻量 `DummyStreamlit` 桩绕过 Windows 沙盒 `AppTest` 阻塞问题（`PITFALL #16`），分别在**全新空库**和**完整样本双库**下真实调用全部 11 个子视图渲染函数 + 弹窗 K 线面板（22 组真实渲染路径），拦截列名错配、`KeyError`、空态崩溃。
  4. **真实双库端到端集成测试** (`tests/test_e2e_pipeline.py`) + **重构用黄金快照基线** (`tests/test_golden_regression.py`)：
     - 仅 Mock 最外层外部报文，真实串联 SQLite + DuckDB 全链路验证；
     - 冻结情绪分、严重异动、前复权 K 线 MA、龙头评分、回测净值、FIFO 归因的黄金基准输出；
     - 提供只读本机实库体检 CLI（`python -m src.diagnostics`），支持在真实本地库上输出只读基线摘要供重构前后对比（绝不写库、绝不输出隐私路径/金额）。
- **验收标准**：
  - `pytest -v` 全部通过（0 错 0 警告），覆盖率覆盖全部 11 个页面空/满双态与 3 代老库迁移；
  - `docs/DATA_CONTRACTS.md` 更新 `schema_migrations` 契约与 `v1.11.0` 变更留痕。

---

### Phase 2 (`v1.12.0`)：代码瘦身、公共底座抽象与大文件模块化拆分（行为零变化）

- **前置条件**：Phase 1 已合入且黄金基准快照就绪。
- **目标**：在**对外功能与计算结果 100.00% 不变**的前提下，消除 4 类重复代码、拆瘦 3 个千行大文件，为 Phase 3 铺好干净可复用的底座。
- **核心改动范围**：
  1. **抽出公共底座 `src/common/`**：
     - `src/common/stock_codes.py`：统一 6 位代码规范化、沪/深/创/科/北板块与涨跌停幅度、交易所基准指数映射、A 股与 ETF 过滤。
     - `src/common/http_client.py`：统一线程安全 `create_http_session(bypass_proxy)`，收口代理绕过逻辑。
     - `src/common/tx_quotes.py`：合并 `anomaly_monitor.py` 与 `kline_engine.py` 重复的 `qt.gtimg.cn` 代码转换、批量请求与 OHLCV 解析逻辑。
     - `src/common/baostock_client.py`：统一 `baostock_session(timeout=15.0)` 上下文管理器（含 socket 超时保护、安全登出/重连）与 `fetch_bs_table(rs)`，同时修复 `history_sync.py` 缺失的超时保护。
  2. **拆分存储层大文件（门面 100% 向后兼容）**：
     - 拆分 `src/db.py`（1,008 行）→ `src/storage/sqlite_core.py`、`sqlite_market.py`、`sqlite_trades.py`、`sqlite_strategy.py`、`sqlite_telemetry.py`；保留 `src/db.py` 作为完整 re-export 门面。
     - 拆分 `src/history_store.py`（1,349 行）→ `src/storage/duckdb_core.py`、`duckdb_bars.py`、`duckdb_concepts.py`、`duckdb_dragon.py`、`duckdb_kline.py`；保留 `src/history_store.py` 作为完整 re-export 门面。
  3. **拆分前端大文件 & 公共 UI 组件**：
     - 拆分 `ui/tab_market.py`（1,151 行）→ 按工作区子视图拆为独立短模块（如 `tab_relay.py`、`tab_anomaly.py`、`tab_emotion.py`、`tab_theme.py`、`tab_journal.py`，或保持 `ui/tab_market.py` 薄转发避免破坏旧测试导入）。
     - 建立 `ui/components/` 收纳可复用 UI 片段（表格 K 线联动、异步提交反馈封装、为 Phase 4 预留 `readiness_banner.py`）。
  4. **根目录脚本整理**：
     - 根目录保留 `run.bat`（双击一键启动），将 `sync_history.bat`、`sync_concepts.bat`、`sync_5m_pruned.bat` 归档至 `scripts/`（并同步更新文档与同步中心说明）。
- **验收标准**：
  - Phase 1 的 `test_golden_regression.py`、`test_ui_smoke.py`、`test_migrations.py`、`test_contracts.py` 全部 100% 通过；
  - 在本机实库跑重构前后 `python -m src.diagnostics` 只读指纹对比，差异 = `0`；
  - 核心业务文件单文件体积显著瘦身（消除 >1,000 行上帝文件）。

---

### Phase 3 (`v1.13.0`)：全市场当日增量日K（融入每日快同步）+ 灵活 N 天回溯 & 缺口修复

- **前置条件**：建议在 Phase 2 之后（直接复用 `src/common/tx_quotes.py` 与 `src/common/baostock_client.py`），并务必在**全新独立会话**中启动。
- **工作量评估与建议会话拆分（遵循 `PITFALL #22`）**：
  - 预估体量：涉及核心引擎（`history_sync.py`、`pipeline.py`、`sync_jobs.py`）、前后端接线（`app.py`、`ui/tab_sync.py`、`ui/common.py`）、离线单测与本机真机补齐校对（约 8–10 个核心文件）。
  - **建议拆分**：若希望稳健可控，可拆为 **会话 3A（引擎与单测）**：实现 `sync_daily_bars_today_tx` / `sync_recent_gap_smart`、修复 `sync_checkpoint` 误推进、实现灵活 N 天回溯与增量情绪重算，完成全部离线单测绿灯；**会话 3B（流水线/UI 接线与实盘校对）**：接入每日快同步、`ui/tab_sync.py` N 天回溯卡片、顶部断档黄条提醒、真机补齐 5,200+ 股实测与文档/契约更新。若单会话推进顺利且上下文充裕，也可按 3A → 检查点 → 3B 一次完成，但中途如接近压缩阈值必须先在 3A 绿灯处交接。
- **核心改动范围**：
  1. **全市场当日增量日K + 分层最少接口 7 日快补 (`sync_daily_bars_today_tx` + `sync_recent_gap_smart`)**：
     - **接口调用最小化分层策略**：
       - `gap == 0`：0 次网络调用直接跳过；
       - `gap == 1`：复用 `tx_quotes.py` 每批 60–80 只批量请求 `qt.gtimg.cn`（~70 次 HTTP GET，约 6–12 秒覆盖全市场 5,200+ 只 A 股，0 次 Baostock 调用）；
       - `2 <= gap <= 7`：先执行当日全市场批量快照（~70 次），再自动对**核心活跃股集合**（近 15 日涨停/炸板/跌停/异动候选/交割单/精选题材，约 200–500 股）跑一次近 7 日 Baostock 精确补齐（比全市场减少 ~92% 调用，约 10–25 秒，按股推进 `sync_checkpoint`），其余冷门股仍可按需单股秒补或后台补齐；
       - `gap > 7`：快同步仅补当日全市场快照（保秒级体验、不误推断档股 `sync_checkpoint`），顶部展示**黄条提醒 + 「⚡ 一键补充近 N 天缺口（默认 `N=30` 天，可调）」**。
     - **默认接入**：侧边栏 **「🚀 一键盘后快同步」** 与同步中心 `daily_eod` 预设默认开启。
     - **冷启动自动补 `stock_meta`**：若新用户 `stock_meta` 为空，自动用 2–3 秒先拉全 A 股代码/行业表再执行快照。
     - **收盘时间守卫**：校验报价日期与时间戳，盘中（`15:00` 前）严禁把未收盘价写进 `daily_bars`。
     - **停牌股守卫**：`open <= 0` 或 `volume <= 0` 的停牌股按 `tradestatus = 0` 处理，绝不写入 `0` 价格污染均线与 K 线。
     - **连板数 (`lianban_count`) 快速接续**：单条 DuckDB SQL 读取上一交易日连板数直接递推当日 `is_zt / is_dt / touched_zt / lianban_count`。
  2. **Baostock 灵活 N 天回溯 + 修复 Checkpoint Bug + 增量情绪重算**：
     - **修复 `src/history_sync.py` 隐蔽 Bug**：`sync_checkpoint` 严格只推进到实际拿到的最大交易日 `max_td`，拉不到当日数据时绝不推进到 `end_ymd`。
     - 扩展 `sync_baostock_history(...)` 支持 `lookback_days: int | None`、`start_date: str | None`、`scope`（`"full_market"` / `"active_core"` / `"trades_only"`）与 `repair_gaps: bool`。
     - 升级 `rebuild_historical_emotion(incremental_days=...)`，补近 5/30 天日线时仅增量重算活跃窗口情绪（`< 1s`），全量 3 年重建保留为显式选项。
     - 同步中心「② 历史日线底座」卡片从“仅支持 1–5 年”升级为支持 **当日全市场日K / 近 N 天断档回溯（默认 30 天，可选 5/7/15/30/60/90 天）/ 核心活跃股快补 / 1–3 年完整回测底座**。
  3. **附带校验备选接口**：实测验证 `ak.stock_zh_a_spot_tx()` 字段完整性，评估用于新上市股票自动发现或兜底源。
- **验收标准**：
  - 离线单测覆盖：盘中拒绝写入、停牌股不写 0 价、连板递推准确、多日断档不误推 checkpoint、17:30 前 Baostock 空返不误推 checkpoint、N 天回溯与增量情绪重算；
  - 真机实测：把滞后数日的本地 `daily_bars` 补齐至最新交易日，15:35 后执行盘后快同步可秒级拉全当日日K，K 线弹窗与异动监控误差 `0.00%`。

---

### Phase 4 (`v1.14.0`)：新用户分档冷启动向导 + 全站数据就绪度显式引导

- **前置条件**：强依赖 Phase 3（依托灵活 N 天回溯实现 1–2 分钟新手极速上手包），并务必在**全新独立会话**中启动。
- **工作量评估与建议会话拆分（遵循 `PITFALL #22`）**：
  - 预估体量：新增 `src/data_readiness.py` + `ui/components/readiness_banner.py`，并触达同步中心 3 档冷启动向导及 7+ 个子视图/侧边栏引导条与空/满双态 UI 冒烟测试（约 12–15 个文件，跨后端诊断 + 多页前端 UI）。
  - **建议拆分为 2 个独立会话**：**会话 4A（就绪度诊断引擎 + 同步中心 3 档冷启动向导 + 单测）**，先完成 `src/data_readiness.py` 契约、向导流水线与单元测试绿灯；**会话 4B（全站 `readiness_banner.py` 多页嵌入 + `test_ui_smoke.py` 空/满双态覆盖 + 文档收口）**，避免单次会话跨越过多 UI 页面导致上下文压缩与细节遗漏。
- **目标**：让首次部署的新用户零学习成本完成初始化，在任意子页看到数据不全时都能立刻明白“缺什么、要补几天、点哪里一键补齐”，且对已完成初始化的老用户零打扰。
- **核心改动范围**：
  1. **数据就绪度诊断引擎 (`src/data_readiness.py`)**：
     - 复用 WAL 指纹缓存轻量计算 5 大库健康指标（盘后池天数、日线天数与滞后缺口天数、F10 概念数、波段/5m 数、基准指数天数），为 11 个子视图输出结构化 `ReadinessHint`。
  2. **同步中心「新手 3 档冷启动向导」**（数据已就绪时自动折叠收起）：
     - **🚀 档位 1 · 极速上手包（1–2 分钟 · 新手推荐）**：近 15 天盘后池 + 当日全市场日K + 4 条基准指数 + 近 15 天 F10 概念。
     - **⚖️ 档位 2 · 短线实战标准包（5–10 分钟）**：近 20 天盘后池 + 全市场近 60 天日线（含近 30 天快速覆盖）+ 近 30 天 F10 概念 + 近 30 天波段龙头。
     - **🏛️ 档位 3 · 3 年完整量化回测包（15–25 分钟 · 后台挂机）**：全市场 3 年日线 + 3 年情绪 + 概念波段 + 剪枝 5m。
  3. **全站就地“缺数据解释 + 一键补齐”引导条 (`ui/components/readiness_banner.py`)**：
     - **情绪周期页**：不足 5 天时明确说明“当前仅有 X 天，因此只显示单点，建议回溯近 15~20 天盘后池” + 一键后台补齐按钮。
     - **今日题材轮动页**：缺少近 10 日历史题材时说明原因 + 一键触发补齐近 10 天盘后池与 F10 概念热度重建。
     - **主线龙头雷达页**：3 步依赖进度清晰展示当前卡点（日线 ≥ 30 天 → F10 打标 → 波段重算）+ 一键补齐按钮。
     - **严重异动 / K 线弹窗 / 策略实验室 / 侧边栏顶部**：检测到日线滞后断档时，统一展示醒目黄条提示滞后天数 + 一键补充 N 天缺口（默认 `N=30` 天）。
- **验收标准**：
  - 在全新临时空库下通过 `test_ui_smoke.py` 验证全部 11 个子视图均正确渲染清晰引导与动作按钮、0 报错；
  - 人工在空库态与完整库态下切换验证：老用户视角简洁零打扰，新用户视角路径清晰。

**2026-12-15 验收记录**　`tests/test_ui_smoke.py` 通过 `app.main()` 遍历 11 个子视图。另用本地无头浏览器切换空库与 11 个视图均就绪的合成样本库，共核对 22 个场景。空库的 7 个功能页提供按需补齐入口，精选题材说明代码表前置条件，交割单提供导入与手动录入，设置页可直接查阅。同步中心提供三档向导，就绪后折叠。K 线弹窗缺口由独立用例验证。
