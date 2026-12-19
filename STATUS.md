# 项目状态看板 (STATUS)

- **当前开发基线**　`v1.16.0-dev`（2026-12-17）
- **开源协议**：`GPL-3.0-or-later`（详见 [LICENSE](LICENSE)）
- **默认分支**：`origin/main`
- **运行环境**：仓库相对路径 `.venv`（Python 3.10+，推荐 3.12）；本机可选覆盖见 `config.local.toml`（模板：[config.local.example.toml](config.local.example.toml)，终端运行 `.\.venv\Scripts\python.exe -m src.config` 可一键核查生效态）
- **自动化测试基线**　`pytest -q` **385/385 通过，0 警告**。D16b 新增题材观察证据、净流出保留活跃、资金缺失待核、目标日精确读取、版本化 API、独立 React 前端架构、TypeScript 配置和 fallback 展示检查。D04 增加昨日连板样本缺失边界和全链路展示检查。D07 增加独立五段草稿生成、重复运行去重、成交待核、前 10 只分时边界、禁写路径、日期绑定、损坏交易库和会话内截图证据整理检查。既有覆盖 D16 当日题材证据、按日纠正、重复重跑保护、晚到消息防倒推、本地 HTTP 纠正接口、Streamlit 兼容和完整离线回归。
- **[原工程会话通知](docs/INBOX_NOTIFICATION.md)**　支持用户预先授权的单一试点，原产品会话确认待开发或验收通过后定向通知原主写。领取与收尾独立防重。其他需求保持人工查收。

---

## 1. 当前已上线核心能力（4 大工作区 × 11 懒加载子视图）

| 一级工作区 | 子视图 | 模块 | 核心能力与当前状态 |
| :--- | :--- | :--- | :--- |
| **📊 每日盘后复盘** | `🔥 连板梯队` | `ui/tab_relay.py` | 4 级晋级漏斗、多标签概念过滤连板梯队墙（首两列冻结 + 自动联动 `监管预警` 徽章列）、高标断板反馈与炸板/跌停风险池。 |
| | `🚨 严重异动` | `ui/tab_anomaly.py` | 独立监管预警视图：4 大交易所正式基准指数、10 日 100% / 30 日 200% 偏离扫描、T+1~T+5 触发比值/空间（2 位小数）与默认展开的单股 5 日压异动释放曲线。 |
| | `🌡️ 情绪周期` | `ui/tab_emotion.py` | 所选复盘日的市场广度与逐股涨幅分布，展示可计算样本、排除项和重建汇总核对结果。保留 5 因子情绪评分与上证对照、涨跌停与最高板、昨日连板溢价与晋级率曲线、历史日度对比表。 |
| | `📋 简报与笔记` | `ui/tab_journal.py` | 首页按日选题接续 Codex 复盘会话，五段报告按章自动显示讨论纪要。系统简报可独立复制。笔记草稿在当前会话按日保留，点击保存才写入 SQLite。 |
| **🐉 题材与龙头** | `🐉 主线龙头雷达` | `ui/tab_dragon.py` | 主线波段状态机（20+10 共振 & 3 日确认）、**「全部题材龙头」全选与多题材叠加平铺（`所属主线` 列）**、分歧日剪枝 5 分钟 VWAP 均价线对比图。 |
| | `🧭 今日题材轮动` | `ui/tab_theme.py` | 默认**现代概念多标签（可重叠、底层数据不重复）** + 东财行业单标签双口径；Top 15 堆叠图、近 10 日持续性热力图（15:35 实时融合当日涨停池）与按标签钻取。 |
| | `📌 精选题材库` | `ui/tab_dragon.py` | 独立双栏管理页：粘贴导入开盘啦等 `CUSTOM_*` 自定义精选题材、列表维护与删除（置顶排序且永不被 F10 自动同步覆盖，保存后自动后台 60 天波段增量重算）。 |
| **💼 实盘与策略** | `💼 交割单归因` | `ui/tab_trades.py` | 同花顺/东财/通用 CSV/Excel 哈希去重导入 + 手工录入、FIFO 回合撮合、情绪/量能比/板块排名/自动买点卖点画像/卖后 3 日最高涨幅、按概念标签筛选、B/S 复盘 K 线与主观打标。 |
| | `🧪 策略实验室` | `ui/tab_strategy.py` | DuckDB 3 年全市场回测（T+1、一字涨跌停、涨停续持、佣金印花税滑点），内置 4 套策略（含 `DragonInitiativeStrategy`），盘后 EOD Probe 与飞书/企微/钉钉 Webhook 推送（支持 `config.local.toml` 默认值）。 |
| **⚙️ 数据与系统** | `🔄 数据同步与任务` | `ui/tab_sync.py` | `SyncJobManager` 后台异步队列引擎（`@st.fragment` 3 秒进度 + 非打断 `st.toast` & 刷新横幅）、统一异步流水线（每日快同步默认接入**当日全市场增量日K `smart_gap` 分层最少接口策略**：`gap=0` 零请求、`gap=1` 腾讯批量 ~12 秒、`2–7d` 核心活跃股+全市场快照、`>7d` 顶部黄条一键补近 N 天）、②卡片支持 **当日全市场 / 近 N 天回溯（5/7/15/30/60/90 天）/ 核心活跃股快补 / 1–3 年完整底座** 与 `<1s` 增量情绪重算、第四步独立异步专区、**SQLite (`sync_job_logs`) + 按月 JSONL (`data/logs/sync_jobs_YYYYMM.jsonl`) 双落盘审计日志**。 |
| | `📊 使用频次与设置` | `ui/tab_sync.py` | 纯本地页面/功能使用频次统计看板 + `config.local.toml` 脱敏配置、日志目录与当前网络代理状态只读概览。 |

- **初始化与后台提醒**　空库默认进入同步中心的三档向导。各复盘页可按缺项单独补齐。后台任务完成或失败后，多个页面共享一次提醒，点「稍后」只收起横幅，点「刷新最新数据」才重新加载页面。服务重启后历史任务仍可查，不再弹出。
- **全局交互、性能架构、契约与治理**：左侧 4 大工作区纵向导航 + 顶部常驻当日 6 张大盘 KPI 卡片 + 单行短子视图懒加载切换 + **双库 WAL 文件指纹缓存 (`get_db_cache_fingerprint`) 与单连接 DuckDB K 线聚合读**（点击看图从 5–12 秒降至 `< 150–220 ms`，写库自动失效）+ **全站通用「前复权日 K 线查看器」**（`src/kline_engine.py` + `ui/stock_viewer.py`）+ **单一事实来源契约手册 [docs/DATA_CONTRACTS.md](docs/DATA_CONTRACTS.md)** + 自动生效规则 `.agents/rules/dev-standards-and-contracts.md`（与 `tests/test_contracts.py` 防漂移联动）+ 可选本机配置层 `src/config.py`。

---

## 2. 本地数据底座结构与自检指引

- **会话协作**　[权限和接管](docs/AI_COLLABORATION.md#roles)与[需求管理](docs/REQUESTS.md)支持分类提报、版本规划、去重、用户确认和验收退回。主写维护 `ENGINEERING.local.md`，本机需求、回执、runtime ledger 和单会话控制器绑定存放于忽略目录 `.agent-local/`。无后台轮询，已接管主写可在当前会话完成 ready → active → verify。
- **D16-4 独立前端试点**　首页与连板梯队先看今日高标，再看完整梯队。F10 长期概念从 DuckDB 只读读取，涨停接口提供的“涨停原因”保存为按日 `zt_pool.daily_attribution` 并与概念标签并列展示。缺字段留空，不排除关联股。D16b 已增加题材活跃度、资金证据和波段阶段的只读观察层，D16c 增加 10/30 日原始偏离、盘中与收盘空间及未触线观察，D16d 增加证据驱动的市场大周期、小周期及新旧题材周期观察。T+1 测算线距收盘沿用异动引擎 headroom，日线最高价仅作盘中距离代理，分时回落缺证时待核。前端基础为 `frontend/` React + TypeScript + Vite + ECharts。当前未迁移 Streamlit 页面、写入路径、后台同步或账户体系。
- **D04 昨日连板样本边界**　展示层使用 `prev_lb_sample_status` 和 `prev_lb_sample_count` 先核实昨日连板样本。空样本或不可核时，梯队 KPI、情绪曲线、历史日表和系统简报显示缺样本或待核，不用其他涨停群体替代。有效样本保留原值，不改评分、停复牌匹配和存储。
- **D16 完整多题材归因**　新增 `zt_daily_attributions` 证据表，按交易日、股票和题材保存原始原因、来源、时间、AI 初判、用户纠正和历史。独立前端增加仅限 localhost 的当日归因纠正入口，重跑保留纠正，晚于涨停时间的消息标记为 `late` 并不进入当日显示归因。原始行情、长期概念和精选题材不改，题材分组允许重叠，市场总数按股票去重。
- **[Codex 项目级岗位](docs/NATIVE_AGENTS.md)**　产品、工程、复盘、同步与独立复核按需委派。通过 `roles` 核对五份配置及最小需求摘要，子角色只读，父会话按既有权限执行。

> 个人机器的实时库体量、同步日期与交割单统计不纳入版本控制，统一记录在本机被 `.gitignore` 忽略的 `STATUS.local.md` 中，或直接在 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 实时查看。

- **`<data_dir>/review_reports/YYYYMMDD.json`**　[生成说明](docs/USER_GUIDE.md#local-review-report)、[报告模板](docs/review_report.template.json)和[合成示例](docs/review_report.example.json)。个人报告仅存本机。
- **`<data_dir>/review_reports/YYYYMMDD.discussion.json`**　[逐题讨论](docs/DATA_CONTRACTS.md#review-discussion)绑定当日原稿，保留优先级、分歧和证据待核项。定稿、修改原则与采纳预案分别确认。
- **`<data_dir>/review_intraday/`**　盘后会话可[按需补齐沪深个股 1 分钟线](docs/DATA_CONTRACTS.md#review-intraday)，按决策时点读取，独立于龙头雷达的 5 分钟线。
- **盘后快同步**　[单次同步技能](.agents/skills/quick-sync/SKILL.md)与侧栏共用预设，按目标交易日核对分阶段结果。同步管理器按库跨进程互斥。只刷新本地交割单归因，不导入新成交，不补分钟线。
- **账本会话同步**　[交割单同步技能](.agents/skills/sync-tzzb-trades/SKILL.md) 按同一账户的连续核对范围回查，写入前检查批内和库内的成交哈希。账户不明时仅分来源核对。
- **`data/market.db` (SQLite WAL)**（可通过 `config.local.toml` 的 `[paths].data_dir` / `market_db` 重定向）：
  - 存放每日涨跌停/炸板/昨日涨停池、情绪汇总、复盘笔记、交割单流水与回合归因、策略运行记录及纯本地 `ui_usage_events` 使用频次埋点。
- **`data/history.duckdb` (DuckDB)**（可通过 `config.local.toml` 的 `[paths].data_dir` / `history_db` 重定向）：
  - 存放 `stock_meta`（全 A 股行业元数据）、`daily_bars`（3 年不复权日线）、`stock_concepts`（东财 F10 多标签 + `CUSTOM_*` 自定义题材）、`theme_waves` / `dragon_candidates` / `bars_5m`（主线波段与分歧日剪枝 5m）、`index_daily_bars`（4 条交易所监管基准指数）与 `recent_qfq_bars`（高涨幅/连板候选前复权收盘缓存）。
- **日常盘后自检**：15:35 后执行侧边栏 **「🚀 一键盘后快同步」** 即可同步当日涨跌停池 + 4 条监管基准指数 + 当日全市场增量日K（断档 ≤7 天自动分层快补，>7 天顶部弹出黄条一键回溯近 N 天）+ F10 多标签 + 交割单归因；17:30 Baostock 就绪后可按需在 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 执行近 N 天断点回溯或 30 天波段增量重算。

---

## 3. 当前观察期与挂起待办 (Backlog)

### 工程与体验阶段回顾（`v1.11` – `v1.14` · 详见 [阶段执行手册](docs/NEXT_STAGE_PLAN.md)）
1. ~~**Phase 1 (`v1.11.0`) · 防回归测试安全网 & 双库 Schema 兼容性迁移**~~ ✅ **已完成**：已落地 `src/migrations.py`（SQLite/DuckDB `schema_migrations` + 升级前原子备份）、`src/diagnostics.py` 只读体检 CLI 及 4 套防回归测试。
2. ~~**Phase 2 (`v1.12.0`) · 代码瘦身与公共底座抽象**~~ ✅ **已完成**：已抽出 `src/common/`（腾讯批量行情、Baostock 会话、代码板块、线程安全 HTTP）、`ui/components/` 与 `src/storage/`（门面兼容拆瘦 `history_store.py` / `db.py` / `tab_market.py`），归档低频 `.bat` 至 `scripts/`；黄金快照与本机实库只读指纹对比 **0 差异**。
3. ~~**Phase 3 (`v1.13.0`) · 全市场当日增量日K & 灵活 N 天回溯**~~ ✅ **已完成**：已落地 `sync_daily_bars_today_tx` / `sync_recent_gap_smart` / `detect_daily_bars_gap`、修复 17:30 前 `sync_checkpoint` 误推进与 `10002007` 断流重连、升级 `<1s` 窗口预热增量情绪重算，并接入每日盘后快同步默认模式、顶部 >7 天断档黄条一键补齐与同步中心②卡片 7 种日线模式（5/7/15/30/60/90 天灵活回溯）。
4. **Phase 4 (`v1.14.0`) · 新用户初始化向导与数据就绪度引导** ✅ **已完成**。双库就绪度报告、三档向导、7 个功能页和 K 线弹窗的按需补齐入口均已接入。已验证空库及就绪样本库的 11 个子视图切换，以及同步通知跨会话去重。

### 后续方向
- 后续可衔接次日预案与事后核对。昨日连板匹配、停复牌分类和分母另行确认。
- **2–4 周真实使用频次采集**：通过 **「⚙️ 数据与系统 → 📊 使用频次与设置」** 收集每日盘后高频子视图与按钮点击分布，作为中长期裁剪与架构演进依据（详见 [docs/ROADMAP.md](docs/ROADMAP.md)）。

### 中长期候选待办（结合使用频次评估）
1. **飞书复盘文档集成**：打通飞书云文档读取/推送，支持在「📋 简报与笔记」中直接关联或拉取飞书语音转文字复盘文档（当前已提供一键复制 Markdown 简报过渡）。
2. **龙虎榜与游资席位标注**：17:30 后接入免费龙虎榜接口，在连板梯队与龙头雷达标注游资/机构净买。
3. **情绪冰点增强指标**：增加全市场涨跌家数比、跌停核按钮指数、中证 2000 / 微盘股对照。
4. **盘后无人值守定时调度**：一键生成 Windows 任务计划程序脚本（15:40 快同步 + 18:00 增量日线与 30 天波段）。
5. **策略 × 交割单交叉复盘 & 参数热力图**：在「💼 实盘与策略」工作区下扩展实盘成交与策略信号交集诊断，避免参数过拟合。
6. **【体验优化 · 延后】UI 视觉与金融图表组件升级**：近期优先在现有 Streamlit 架构内试水 **TradingView Lightweight Charts (Apache 2.0)** 原生嵌入替换 K 线画布 + 轻量组件（`streamlit-shadcn-ui` / `streamlit-aggrid`）美化；中长期视交互瓶颈与频次数据再评估 **NiceGUI (MIT)** 或 **FastAPI + React + shadcn/ui**（详见 [docs/ROADMAP.md](docs/ROADMAP.md) 与 [DECISIONS.md](DECISIONS.md) `ADR-014`）。
