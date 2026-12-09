# A股短线连板接力盘后复盘台 — Project Agent Constitution

本仓库 (`a-share-relay-dashboard`) 是一个纯 Python 本地 A 股短线量化复盘 Web App（聚焦**连板接力 / 情绪周期 / 多标签现代题材 / 交割单归因 / 3年全市场回测 / 龙头雷达 / 严重异动监管**），计划长期持续迭代。

## 1. 核心上下文入口（新会话优先按需阅读）

- **当前项目状态与待办**：[STATUS.md](STATUS.md)（每次新迭代前优先阅读，掌握当前版本、模块清单与挂起需求；如本机存在被 `.gitignore` 忽略的 `STATUS.local.md`，可一并读取当前机器实库快照）
- **本机可选配置**：如仓库根目录存在 `config.local.toml`（被 `.gitignore` 忽略，模板见 [config.local.example.toml](config.local.example.toml)），优先按其中的本机路径、禁止回写目录、代理及 Git 参数执行命令
- **关键架构与业务决策 (ADR)**：[DECISIONS.md](DECISIONS.md)（了解为何选型、为何放弃某些方案，避免走回头路）
- **历史踩坑与排雷百科**：[docs/PITFALLS.md](docs/PITFALLS.md)（改动爬虫、并发、DuckDB、Plotly、Streamlit 或 PowerShell 命令前必查）
- **中长期演进规划**：[docs/ROADMAP.md](docs/ROADMAP.md)
- **详细技术架构与版本日志**：[docs/DEVELOPER_CONTEXT.md](docs/DEVELOPER_CONTEXT.md)

## 2. 技术栈与运行环境

- **项目根目录**：当前仓库根目录 `<REPO_ROOT>`（所有代码、配置与数据默认使用相对路径；本机自定义路径与防呆约束见 `config.local.toml`）
- **虚拟环境**：`<REPO_ROOT>/.venv`（Python 3.10+，推荐 3.12 + Streamlit + DuckDB + SQLite WAL + Pandas `<3.0.0` + Plotly + AKShare + Baostock + Pytest）
- **Git 远端**：通过 `git remote -v` 查看当前仓库远端（默认 `origin/main`）
- **本地配置与双库**（已严格 `.gitignore`，绝不入库 Git）：
  - `config.local.toml`（可选）：本机目录覆盖、默认直连/代理开关、Git `safe.directory` / 推送代理与私有 Webhook URL（由 `src/config.py` 加载）。
  - `STATUS.local.md`（可选）：当前机器本地实库同步日期、数据体量与个人校验备忘。
  - `data/market.db`（SQLite WAL）：每日盘后池、情绪汇总、个人复盘笔记、交割单流水与回合归因、策略运行/信号记录、本地使用频次埋点 `ui_usage_events`。
  - `data/history.duckdb`（DuckDB）：全市场 3 年日线 `daily_bars`、历史情绪/行业、多对多现代概念 `stock_concepts`/`concept_meta`/`concept_daily`、题材波段与剪枝龙头 `theme_waves`/`dragon_candidates`、剪枝 5m `bars_5m`、异动基准指数 `index_daily_bars` 与前复权候选 `recent_qfq_bars`。

## 3. 代码结构地图

- [app.py](app.py)：精简入口壳（页面配置、全局 CSS、侧边栏、顶部异步进度横幅、懒加载顶层导航、左侧动态目录索引）。
- `ui/`：按页面拆分的展示层模块（`common.py`、`tab_market.py`、`tab_trades.py`、`tab_strategy.py`、`tab_dragon.py`、`tab_sync.py`）。
- `src/`：纯 Python 业务与数据引擎（`config.py`、`db.py`、`fetcher.py`、`analytics.py`、`sync.py`、`history_store.py`、`history_sync.py`、`concept_sync.py`、`theme_engine.py`、`anomaly_monitor.py`、`trade_importer.py`、`trade_analytics.py`、`strategy_engine.py`、`strategies.py`、`pipeline.py`、`sync_jobs.py`、`notifier.py`）。
- `tests/`：全离线可重复运行的 `pytest` 单元测试套件。

## 4. 不可破坏的核心红线

1. **绝不丢失用户个人数据**：任何同步、刷新或 Schema 迁移必须保留 `daily_summary.notes`、`trade_round_trips` 的主观标签/心得、`trade_executions` 历史成交，以及 `CUSTOM_*` 自定义精选题材。
2. **绝不泄露本地数据与隐私**：严禁把 `data/`、`*.db`、`*.duckdb`、`config.local.toml`、`STATUS.local.md`、`*.local.*`、个人交割单 CSV/Excel 或截图提交到 Git；所有入库文档与 `.agents/` 文件中禁止硬编码本机盘符绝对路径、代理端口或个人实盘统计。
3. **底层数据只存一份，概念标签自由重叠**：行情与交易底层表严格单副本存储；展示/筛选时按多对多标签取数，不强制去重裁剪个股的副题材属性。
4. **零成本合规数据源**：不使用付费 Tushare 积分接口，不逆向私有 App 加密协议；详见 `.agents/rules/data-and-apis.md`。
5. **专题规则自动生效**：数据接口红线、UI/A股规范与迭代文档维护纪律分别定义在 `.agents/rules/` 下，开发时一并遵守。
