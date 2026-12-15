# 架构与产品决策记录 (DECISIONS / ADR)

记录本项目的关键技术选型、金融口径取舍与已否定方案，防止长期迭代中重复踩坑或遗忘上下文。

---

## ADR-001：本地双库分离架构 (`SQLite + DuckDB`)
- **背景**：项目引入 3 年全市场 370 万+ 日线与 5 分钟线，体量达数百 MB，同时又需要高可靠事务承载每日个人笔记、交割单与埋点。
- **决策**：默认存放于项目相对目录 `data/`（支持通过 `config.local.toml` 自定义数据盘位置），采用 **双库分工**：
  - `data/market.db`（SQLite WAL）：存每日盘后复盘池、复盘笔记、交割单流水/回合、策略运行记录与使用频次埋点（强事务、小体量、零丢个人记录）。
  - `data/history.duckdb`（DuckDB）：存 3 年全市场日线、概念多对多映射、题材波段、剪枝 5m 与基准指数（列式 OLAP 聚合极快）。
- **放弃方案**：全塞进 SQLite（370 万行窗口聚合慢 10x+）或全塞进 DuckDB（不适合高频单行更新个人笔记/埋点）。

## ADR-002：零成本合规数据源组合（拒绝高门槛付费与私有逆向）
- **背景**：需要覆盖盘后涨跌停池、3 年全市场日线、5 分钟线、现代概念题材（含华为昇腾等）及 4 条交易所基准指数。
- **决策**：组合 4 个免费公开接口：东财 `push2ex`（涨跌停池）+ 东财 `emweb` F10（个股现代概念多标签）+ 腾讯 `index_zh_daily_tx` / `qt.gtimg.cn`（指数与批量现价）+ Baostock（全市场日线、前复权候选日线与剪枝 5m），新浪作指数兜底；并内置自定义 `CUSTOM_*` 精选题材库承接手工/开盘啦题材。
- **放弃方案**：
  - Tushare Pro `kpl_concept_cons`（需 5000 积分，前期投入过高且收益不明确）；
  - 逆向开盘啦 App 私有加密接口（不合规且易失效）；
  - 东财 `push2` 全量 400 概念抓取（第 4 页起触发 `Push2RateLimitError`）；
  - 同花顺概念成分页（HTTP 403）与新浪老概念池（缺少华为昇腾等现代题材）。

## ADR-003：底层数据单副本存储 + 多概念标签自由重叠（不强制去重）
- **背景**：同一只核心股（如 `600410 华胜天成`）同时兼具 `开盘啦·华为昇腾`、`华为昇腾`、`华为鸿蒙`、`芯片概念`、`算力` 等多个题材。
- **决策**：行情日线 (`PK: trade_date, code`)、5m 线、涨停池与交割单回合严格**只存一份**；概念归属用多对多表 `stock_concepts` 维护，自定义 `CUSTOM_*` 置顶排序且永不被自动同步覆盖；各前端页面按选定标签筛选/聚合展示，不做去重裁剪（仅在策略回测买入与分时折线图绘图时按股票代码去重防止重复建仓或重画曲线）。

## ADR-004：主线波段 Top-3 剪枝 + 分歧日 5 分钟 VWAP 龙头辨识
- **背景**：纯日线规则难以分辨真龙头与跟风股；若全市场拉取 5 分钟 K 线体积过大、耗时过长。
- **决策**：先通过概念日度热度状态机识别「20cm+10cm 共振启动 + 3 日持续性确认」波段，再将每个波段日剪枝为**启动后累计涨幅前 3 + 最高连板标（≤5 只）**，仅对分歧日的剪枝核心标的按需拉取 Baostock 5 分钟 K 线计算分时均价线 (VWAP) 承接与率先拉起排名。

## ADR-005：数据同步第四步解耦 + 30 天增量活跃窗口重算
- **背景**：原先每次盘后同步都会全量重算 3 年 6,200+ 波段与 15 万条龙头记录（耗时 60–120 秒），导致 15:35 日常复盘等待过久。
- **决策**：
  1. 将耗时的第四步（概念波段重算 + 剪枝 5m）彻底拆出「每日盘后快同步」，在 Tab 8 设独立异步专区按需运行；
  2. 优化 `rebuild_concept_daily` 与 `build_theme_waves_and_dragons` 为**字典索引 + 30 天活跃窗口增量合并**（含 30 天波段跨度缓冲，实测 `concept_daily 0.48s` + `waves 11s`），完整保留历史波段；全量 3 年重建仅作为显式手动选项。

## ADR-006：进程内单队列异步引擎 (`SyncJobManager`) + DuckDB 线程锁 + 非打断式回调提示
- **背景**：同步步数多、耗时久，需要后台异步执行并在结束后通知前端。
- **决策**：采用进程内单队列守护线程 `SyncJobManager`（防重复提交并发冲突）+ 按文件隔离的 DuckDB `threading.RLock` + SQLite WAL 模式；前端顶部挂 `@st.fragment(run_every=3)` 局部轮询进度条，任务结束后弹出 `st.toast` 并显示手动「🔄 刷新最新数据」横幅（**不强制自动整页刷新**，防止打断复盘笔记编辑）。
- **放弃方案**：独立 OS 子进程写 DuckDB（Windows 下 DuckDB 独占文件锁会直接导致前台只读连接报 `IO Error`）。

## ADR-007：渐进重构（懒加载导航 + `ui/` 拆分 + 本地使用频次埋点）先于前后端分离
- **背景**：`app.py` 膨胀至 2,200+ 行，且 Streamlit `st.tabs()` 在任意点击时全量重跑 8 个页面，既拖慢交互又无法区分真实页面访问频次。
- **决策**：先以极低成本将顶层切换改为按需懒加载导航、拆分 `ui/*.py` 并在 SQLite 建纯本地 `ui_usage_events` 埋点表；实盘使用 2–4 周后，再凭真实高频数据决定是否投入 FastAPI + React 前后端分离。

## ADR-008：龙头雷达多选与「全部题材龙头」采用平铺展示
- **背景**：用户需要在 Tab 7 自由勾选多个题材（如 A+B 或全选 A/B/C）查看下属龙头。
- **决策**：新增 `load_dragon_candidates_for_waves(wave_ids)`，前端提供「🌟 全部题材龙头」全选与多选框，按 **`所属主线 × 龙头`** 原样平铺（同一股入选多波段时各自保留一行，对照各自波段涨幅排名），与 ADR-003 不强制去重原则一致。

## ADR-009：严重异动监管采用严格交易所 4 指数口径 + 双轨价格存储（不复权回测 + 前复权异动）
- **背景**：不同板块对应不同交易所基准指数；`daily_bars` 为精确判断涨跌停采用不复权存储，且 15:35 收盘后往往滞后于 `market.db`（例如 12-09 `000158 常山北明` 未涨停但当日收 `25.25`）。
- **决策**：
  1. 严格对标 4 条正式指数（`sh000002` / `sz399107` / `sz399102` / `sh000688`），排除 ST，滚动计算 10 日内 100% / 30 日内 200% 最大偏离与 T+1~T+5 触发比值/空间（保留 2 位小数）；
  2. 保持 `daily_bars` 不复权不变，另建轻量 `recent_qfq_bars` 缓存表，通过 **Baostock 前复权 (`adjustflag='2'`) + `qt.gtimg.cn` 单次批量现价** 仅刷新近 32 天高涨幅候选股与近 3 日连板股（~71 股，约 13 秒），确保 15:35 盘后异动计算误差为 `0.00%`。

## ADR-010：左侧边栏原生零重跑页内目录索引
- **背景**：Tab 1、Tab 5、Tab 7、Tab 8 纵向模块较多，频繁手工滚动查找效率低。
- **决策**：在现有左侧边栏底部渲染随当前页动态切换的 `📌 当前页目录索引` + `⬆️ 回到页面顶部`，使用 `<a target="_self" href="#anchor">` + `.toc-anchor { scroll-margin-top: 4.5rem }`，点击零 Python 重跑、不遮挡主区宽表格。

## ADR-011：本机配置与个人实库状态解耦 (`config.local.toml` + `STATUS.local.md`)
- **背景**：开源与跨机复用要求仓库内代码、文档及 `.agents/` 规范不包含特定机器的绝对盘符路径、本机代理端口、私有 Webhook 或个人交割单统计；同时本机长期迭代又希望保留自定义路径、防呆约束与个人实库快照。
- **决策**：
  1. 引入零新增依赖的配置加载器 `src/config.py`（Python 3.11+ 标准库 `tomllib`）与入库模板 `config.local.example.toml`；真实本机配置 `config.local.toml` 与本机实库快照 `STATUS.local.md` 均加入 `.gitignore`；
  2. 所有入库代码、脚本、治理文档与 `.agents/` 规则技能统一使用相对路径与通用占位符，缺省即可零配置启动，存在 `config.local.toml` 时自动生效本机覆盖。

## ADR-012：左侧 4 大功能工作区 × 顶部单行子视图双层懒加载架构 + 常驻大盘 KPI 锚点
- **背景**：随着功能扩展至 8 个平级长标题页（含严重异动监控、多标签题材、精选题材库、交割单、策略回测、异步同步与频次看板），顶部平铺导航经常折成两排，高频盘后与低频运维混杂，原 Tab 1 / Tab 8 过长，且原 Tab 3（今日题材轮动）与 Tab 7（主线龙头雷达/精选题材库）强关联却彼此割裂。
- **决策**：
  1. 在 `ui/common.py` 建立单一事实来源的 `WORKSPACE_NAV` 与 `PAGE_TOC_MAP`，左侧边栏收纳为 **4 大角色化工作区**（`📊 每日盘后复盘` / `🐉 题材与龙头` / `💼 实盘与策略` / `⚙️ 数据与系统`），主内容区仅渲染当前工作区的 **2–4 个单行短子视图**（共 11 个子视图，严格按需懒加载且各自独立记忆上次停留页）；
  2. 保留顶部 **当日 6 张大盘 KPI 卡片全站常驻**，确保在看题材龙头、复盘交割单或做策略研究时始终保持大盘温度锚点；
  3. 拆出独立子视图 `🚨 严重异动`（同时在 `🔥 连板梯队` 保持 `监管预警` 徽章联动）、`📌 精选题材库`（统一归入 `🐉 题材与龙头`）与 `📊 使用频次与设置`；将侧边栏低频代理设置与库状态收纳进默认折叠条；
  4. 新增 `tests/test_ui_navigation.py` 自动化守护 `WORKSPACE_NAV`、`PAGE_TOC_MAP`、`ui/tab_*.py` 锚点与 `app.py` 路由的一致性。

## ADR-013：零冗余表本地链式前复权 K 线引擎 + 混合单股实时补齐 + `@st.dialog` 1280px 宽屏局部重跑查看器
- **背景**：盘后复盘在「连板梯队 / 严重异动 / 龙头雷达 / 今日题材 / 策略实验室 / 交割单」6 大高频页均需随时查看个股前复权日 K 线与 `MA3/5/7/20/30/250` 均线位置；若在 DuckDB 再存一份全市场 3 年前复权表会导致双倍磁盘膨胀且同步翻倍；若采用独立页面跳转又会打断梯队/龙头对比节奏。
- **决策**：
  1. **零冗余表精确本地前复权 (`src/kline_engine.py`)**：直接基于 DuckDB 现有 3 年不复权 `daily_bars` 的除权参考价 `preclose[t] / close[t-1]` 反向累乘还原全量前复权 OHLC 与每日 `qfq_factor`（实测与 Baostock `adjustflag='2'` 误差 `≤ 1e-6`），在切片展示前先基于完整 3 年序列计算 `MA3/5/7/20/30/250`，并按 `qfq_factor` 自动折算历史交割单 `B/S` 点纵坐标（Hover 保留原始真实成交价）；
  2. **混合按需最新日线补齐**：仅缺 1 个交易日（15:35–17:30 窗口）时自动通过 `qt.gtimg.cn` 单股快照（~0.1s、零 WAF、120s 内存缓存）融合当日完整 OHLCV；缺多日时绝不拼接跨日跳空假 K 线，而是显式标注 `K线数据日` 并提供「⚡ 一键补齐该股近 20 日线」（单股直连 Baostock 写回 `daily_bars`，不拉全市场行业表，~0.5s 完成）；
  3. **全站统一宽屏弹窗 + 原地内嵌 (`ui/stock_viewer.py`)**：依托 Streamlit 1.68 `@st.dialog(width="large", position="center")` 原生 `@st.fragment` 局部重跑能力，在弹窗内切换周期与均线不触发主页面重跑；通过 `resolve_dataframe_row_selection_trigger` 按表去重记忆防关闭后误重弹，并在 `💼 交割单归因` 原地内嵌复用同一组件。

## ADR-014：WAL 文件指纹缓存 + 双落盘审计日志 + 自动化契约防漂移 + 渐进式开源 UI 演进路线
- **背景**：(1) `v1.9.0` 实测发现点击股票行弹出 K 线时体感耗时 5–12 秒（主因系 `scan_market_severe_anomalies` 无缓存重跑 4.5s + `missing_days <= 1` 误触发 6s 网络请求 + 单股重复开关 DuckDB 7 次）；(2) 同步任务日志仅驻留内存，重启即丢且缺乏结构化数据变更审计；(3) 长期迭代中表结构、Dataclass 与接口缺乏单一事实来源与强制防漂移约束；(4) 需要明确后续 UI 美化的开源选型路线而不盲目重写前端。
- **决策**：
  1. **WAL 文件指纹自动失效缓存 + 单连接批量读**：在 `ui/common.py` 引入 `get_db_cache_fingerprint()`（读取 `market.db(+wal)` 与 `history.duckdb(+wal)` 的 `mtime_ns + size` + 手动版本号），缓存侧边栏统计、严重异动扫描与单股 K 线 Bundle；同步将单股 K 线 6 个查询合并为 `load_stock_kline_duckdb_payload()` 单连接读，并将异动 SQL 预筛收紧为当前态 `arg_max(close, trade_date)/MIN(close)`，点击看图耗时降至 `< 150–220 ms`；
  2. **SQLite + 按月 JSONL 双落盘任务日志 (`src/job_logger.py`)**：每次任务执行前后自动抓双库轻量快照算 `db_delta`（Before → After），同时写入 `sync_job_logs`（供前端重启恢复与筛选）与 `<log_dir>/sync_jobs_YYYYMM.jsonl`（带 `schema_version=1` 与 `extra` 扩展区，敏感字段自动脱敏）；
  3. **单一事实来源契约 + 自动规则 + 测试拦截**：新增 [docs/DATA_CONTRACTS.md](docs/DATA_CONTRACTS.md)、`.agents/rules/dev-standards-and-contracts.md` (`trigger: always_on`) 与 `tests/test_contracts.py`，确保所有真实数据表与核心 Dataclass 100% 留痕同步；
  4. **UI 开源框架分阶段演进（体验优化、暂不重写）**：近期首选在现有 Streamlit 架构内嵌入 **TradingView Lightweight Charts (Apache 2.0)**（Canvas 金融级 K 线）配合轻量组件美化（`streamlit-shadcn-ui` / `streamlit-aggrid`）；若后续 Streamlit 重跑模型确成核心瓶颈，再按顺序评估纯 Python **NiceGUI (MIT)** 或 **FastAPI + React + shadcn/ui**。

## ADR-015：双库版本化 Schema 迁移引擎 + 四层防回归测试安全网 (`v1.11.0`)
- **背景**：在进入大规模代码瘦身（Phase 2）、当日全市场增量日K与 N 天回溯（Phase 3）及新用户引导（Phase 4）前，原代码库存在两项结构性风险：(1) `history.duckdb` 仅有 `CREATE TABLE IF NOT EXISTS` 而无版本留痕或老表加列机制，`market.db` 也仅有零散 `ALTER TABLE` 且无升级前备份；(2) 原 49 个离线测试覆盖了算法公式，但未真实执行 11 个 UI 子页渲染逻辑、未演练历史老库原地升级，且流水线测试过度 Mock，无法向用户强证明“重构或迭代不改变老功能”。
- **决策**：
  1. **统一版本化迁移引擎 (`src/migrations.py`)**：双库新增 `schema_migrations` 版本表（SQLite 同步维护 `PRAGMA user_version`），确立 **Class A（安全增量）/ Class B（衍生重算）/ Class C（破坏性变更禁令）** 三级红线；老 SQLite 库跨版本升级前自动使用 `sqlite3.Connection.backup()` 创建 WAL-safe 原子备份至 `<data_dir>/backups/`（滚动保留 3 份）；
  2. **四层防回归安全网**：新增 `tests/test_migrations.py`（3 代老库原地升级与零丢个人资产验证）、`tests/test_ui_smoke.py`（`DummyStreamlit` 驱动 11 个子页 + KPI 头 + K 线面板在空库/满库 26 组真实渲染路径冒烟，绕开 Windows 沙盒 `AppTest` 阻塞）、`tests/test_e2e_pipeline.py`（仅 Mock 外网边界的真实双库 5 阶段串联，并校验绝不触碰生产库）、`tests/test_golden_regression.py`（6 大量化引擎数值黄金快照锁）；
  3. **严格只读本机实库体检 CLI (`src/diagnostics.py`)**：通过 SQLite `?mode=ro` 与 DuckDB `read_only=True` 计算情绪、K 线前复权 MA、异动偏离与龙头波段的确定性指纹，支持 `--save-baseline` / `--compare` 在重构前后做零写入、零误差实盘级核验。

## ADR-016：门面兼容式代码瘦身与公共底座抽象 (`v1.12.0`)
- **背景**：历经多个快速迭代后，`src/history_store.py`（1,459 行）、`ui/tab_market.py`（1,163 行）、`src/db.py`（1,074 行）均膨胀为千行上帝文件，且股票板块/代码转换、腾讯 `qt.gtimg.cn` 批量行情、Baostock 会话与 socket 超时、线程安全直连 HTTP Session 在 7 个模块中重复实现（其中 `history_sync.py` 漏设 socket 超时、`concept_sync.py` 在多线程池中改写全局 `os.environ`）。
- **决策**：
  1. **抽出统一公共底座 (`src/common/`)**：收口 `stock_codes.py`（板块/代码/基准指数，且北交所 `8/4/92` 前缀优先级高于沪市 `6/9`）、`http_client.py`（每请求 `sess.trust_env` 零线程竞争）、`tx_quotes.py`（统一批量快照与停牌/时间戳解析，直接服务 Phase 3）、`baostock_client.py`（统一超时保护与安全登出重连）；
  2. **门面 100% 向后兼容拆分**：将 `src/db.py` 拆为 `src/storage/sqlite_*.py`（5 个短模块）、`src/history_store.py` 拆为 `src/storage/duckdb_*.py`（5 个短模块）、`ui/tab_market.py` 拆为 5 个按子页独立的 `ui/tab_*.py` 模块，原入口文件均保留为 18–97 行薄 re-export 门面，且子模块统一经由 `sqlite_core` / `duckdb_core` 单点钩子调用，确保全部外部导入、测试与脚本 0 破坏；同时建立 `ui/components/` 统一收口全站表格选股联动（含 `tab_dragon.py` / `tab_strategy.py`）与异步提交反馈（含 `app.py` / `tab_sync.py`），低频 `.bat` 归档至 `scripts/`（根目录仅保留双击入口 `run.bat`）；
  3. **零漂移验证红线**：拆分完成后以 Phase 1 锁定的 6 引擎黄金快照、11 页空/满双态冒烟及本机实库 `diagnostics --compare` 证明对外计算与展示行为 100.00% 不变（0 差异）。

## ADR-017：当日全市场增量日K分层最少接口同步 + 断档感知 Checkpoint + 灵活 N 天回溯 (`v1.13.0`)
- **背景**：(1) 此前每日盘后快同步（15:35）不更新 DuckDB `daily_bars`，而 Baostock 日线在 17:30 后才就绪且单连接拉全市场 5,200+ 股耗时长，导致日线底座经常滞后数天；(2) 旧同步中心仅支持「1–5 年全市场」或「仅交割单」，缺乏 5/7/15/30/60/90 天灵活断档回溯与核心活跃股快补；(3) 原 `sync_baostock_history` 存在 17:30 前空返误推 `sync_checkpoint` 到 `end_ymd` 的隐蔽断档缺陷及 Baostock `10002007` 断流不抛异常问题。
- **决策**：
  1. **数据源分工经实测确立**：当日全市场增量日K采用 `src/common/tx_quotes.py` 批量请求 `qt.gtimg.cn`（每批 60–80 股，全市场约 70 次 HTTP / ~12 秒，含完整 OHLCV、`preclose`、换手与报价时间戳 `quote_hms`）；实测评估 `ak.stock_zh_a_spot_tx()` 虽可返回全市场列表但缺失 `open/high/low/preclose/quote_hms`，明确不用于日K入库、仅保留作未来新股列表发现备选；历史多日精确复权/补缺仍由 Baostock 承担。
  2. **分层最少接口策略 (`sync_recent_gap_smart`) 默认接入每日快同步**：
     - `gap == 0`：0 次网络调用直接跳过；
     - `gap == 1`：仅走腾讯批量快照（0 次 Baostock）；
     - `2 <= gap <= 7`：先对核心活跃股集合（近 7 日 DuckDB 涨停、近 5 个交易日盘后涨跌停/炸板池、异动候选、交割单与精选题材）执行 Baostock 近 7 日补齐，再以腾讯批量补齐当日全市场快照（较全市场减少 ~90% Baostock 请求）；
     - `gap > 7` 或冷启动：仅补当日全市场快照保秒级体验，且顶部由 WAL 指纹缓存驱动的 `render_daily_bars_gap_banner()` 弹出黄条提示「一键补充近 N 天缺口（默认 30 天可调，断点自动跳过已最新股票）」。
  3. **安全守卫与增量情绪重算**：强制双层收盘守卫（本地时钟 `< 15:00` + 报价时间戳 `< 150000` 均拒写日K）、停牌防零价守卫（`open <= 0` 或 `volume <= 0` 严格标记 `tradestatus=0`）、断档感知 `sync_checkpoint`（仅按实际 `max_td` 推进，跨断档暂留断点，空返绝不推进）、Baostock `10002007` 双重校验重连，以及 15 日预热窗口原子增量重算 `rebuild_historical_emotion(incremental_days=...)`（`<1s`，与全量重建逐列等价），全量 3 年重建保留为显式维护选项。

## ADR-018　会话报告与个人笔记分开保存（`v1.16.0-dev`）

- **背景**　用户希望在盘后会话中编写报告，随后从复盘台按日期查阅。生成时间可能晚于行情同步，报告可能包含个人交易记录。
- **决定**　会话写入配置数据目录下的独立[按日 JSON 文件](docs/DATA_CONTRACTS.md#review-report)，复盘台按所选日读一份并核对日期。系统简报的复制范围和 SQLite 笔记的保存入口保持独立。报告使用纯文本，避免 Markdown 图片在浏览器触发网络请求。
- **取舍**　固定五段文字便于会话编写和离线核验。仅核对格式与日期，内容证据由作者与读者核实。小文件随页面重读，同日替换不依赖数据库指纹。报告不随双库备份，迁移电脑时需单独保管。
