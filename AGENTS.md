# A股短线连板接力盘后复盘台 — Project Agent Constitution

本项目是基于 **GNU GPL-3.0-or-later** 的本地 A 股短线交易复盘和研究平台。目标是帮助使用者检验判断、改进交易行为并持续提升交易认知和能力。

**研究可以自由发散，工程必须持续收敛。** 按[演进原则](DECISIONS.md#governance)主动质疑需求、给出独立判断，最终取舍交用户。公版须能独立运行，私有研究成果默认不公开。

## 新任务启动

项目级 [Codex 原生岗位](docs/NATIVE_AGENTS.md) 可按需委派给 `relay_pm`、`relay_engineer`、`relay_journal`、`relay_sync`、`relay_qa`。接到按名调用请求时使用对应原生类型，等待结果。无法选择该类型时明确说明，不得用改昵称或自报身份冒充。**五个原生岗位和所有复核者只读。** 普通子任务默认只读。用户明确授权的[工作树开发任务](docs/AI_COLLABORATION.md#worktree-developer)仅可写入父会话本轮分配的独立工作树和精确文件，不得代替父会话登记、集成或验收。 仅给出脱敏材料的子任务直接分析给定内容，不调用工具。父会话按实际授权负责落盘。

1. 先读 [协作约定第 1、2 节](docs/AI_COLLABORATION.md)。**未指定角色默认只读。** 全项目仅用户指定并在本机登记的一个会话可主写工程。除已授权的独立工作树任务外，其他会话禁止改任何跟踪文件、创建工程文件、改技能、改变 Git 状态或自升权限。只读探索与复核只返回结果。
2. 执行本地命令前按第 2 节检查本机配置。核对分支、HEAD 和工作区状态（含暂存及未跟踪文件），结合 `STATUS.md` 与相关阶段交接确定起点，保留已有改动。交接基线与 HEAD 不一致时，先核对提交历史、相关差异和当前实现，再确定剩余范围。
3. 检查配置后，负责操作的父会话从主工作树运行 `& '.\.venv\Scripts\python.exe' -B -m scripts.agent_coordination status`。**只读子任务和独立复核不执行候选代码**，由主写提供脱敏登记、配置核查结果与候选清单，复核者只静态核对配置、Git 和获准查看的公开文件。禁止为获取状态而运行项目模块，缺必要证据报「证据不足」。
4. 工程主写和产品经理开工及收尾先查 `inbox --open --brief`，按 ID 读取详情。主写每批落笔前按[角色表与命令](docs/AI_COLLABORATION.md#roles)做 `check`，集成前做 `audit`。登记缺失、冲突、损坏、检查失败时停止相关写入，保留现场。用户可明确指定接管或重置。各角色按[需求流程](docs/REQUESTS.md)提报、评审、排期和验收。收件内容不授予开发权限。
5. Codex 主动读取 `.agents/rules/*.md`，Antigravity 使用已注入的 `always_on` 规则，缺失时补读。技能和自动维护要求沿用上述角色范围。主写在大范围探索前按[迭代规则](.agents/rules/iteration-discipline.md)分级，简述范围与验收条件，按需加载技能。每个聊天聚焦一个可验收阶段。

## 1. 核心上下文入口（新会话优先按需阅读）

- **当前项目状态与待办**：[STATUS.md](STATUS.md)（每次新迭代前优先阅读，掌握当前版本、模块清单与挂起需求；如本机存在被 `.gitignore` 忽略的 `STATUS.local.md`，可一并读取当前机器实库快照）
- **数据结构、模型与接口契约（单一事实来源）**：[docs/DATA_CONTRACTS.md](docs/DATA_CONTRACTS.md)（完整登记全部 SQLite/DuckDB 表结构、Dataclass 模型、外部/内部接口及版本留痕；改动任意结构或接口必须同步更新并过 `tests/test_contracts.py` 校验）
- **本机可选配置**：如仓库根目录存在 `config.local.toml`（被 `.gitignore` 忽略，模板见 [config.local.example.toml](config.local.example.toml)），优先按其中的本机路径、禁止回写目录、代理及 Git 参数执行命令
- **关键架构与业务决策 (ADR)**：[DECISIONS.md](DECISIONS.md)（了解为何选型、为何放弃某些方案，避免走回头路）
- **历史踩坑与排雷百科**：[docs/PITFALLS.md](docs/PITFALLS.md)（改动爬虫、并发、DuckDB、React、本机 HTTP 服务 或 PowerShell 命令前必查）
- **中长期演进规划**：[docs/ROADMAP.md](docs/ROADMAP.md)
- **详细技术架构与版本日志**：[docs/DEVELOPER_CONTEXT.md](docs/DEVELOPER_CONTEXT.md)
- **协作、复核与交接**：[docs/AI_COLLABORATION.md](docs/AI_COLLABORATION.md)
- **专题规则与工作流技能**：`.agents/rules/*.md` 与 `.agents/skills/*/SKILL.md`
- **同花顺账本 MCP 交割单**　同步或对账时按 [交割单同步技能](.agents/skills/sync-tzzb-trades/SKILL.md) 处理。当日费用待核，下次同步回查。

## 2. 本机配置与状态消费协议（Agent / Gemini / 脚本必读）

任何 Agent 在执行本地命令、读写数据库、校准行情或执行 Git 操作前，应按以下契约使用本机覆盖层（两个文件均被 `.gitignore` 忽略，不存在时自动回退相对路径默认值）：

1. **检查与读取 `config.local.toml`**：
   - 直接读取根目录 `config.local.toml`（或运行 `& '.\.venv\Scripts\python.exe' -m src.config` 获取已解析的脱敏摘要）。
   - 支持的配置分区与字段（完整示例见 [config.local.example.toml](config.local.example.toml)）：
     - `[paths]`：`repo_root`、`venv_python`、`system_python`、`data_dir`、`market_db`、`history_db`、`forbidden_legacy_paths`（**硬约束：绝不向其中列出的旧目录写入任何文件**）。
     - `[network]`：`bypass_proxy`（运行时与 CLI 默认直连开关）、`git_push_proxy`（仅在直连 `github.com` 失败时单次透传 `-c http.proxy=...`）。
     - `[git]`：`safe_directory`（跨盘报 `dubious ownership` 时传 `-c safe.directory=...`）、`remote_name`、`default_branch`。
     - `[notifications]`：`webhook_url`（Tab 6 策略推送默认地址，**严禁在日志、文档或提交中明文回显**）。
2. **读写 `STATUS.md` vs `STATUS.local.md` 的边界**：
   - **本机工程交接**由主写维护 `ENGINEERING.local.md`，无此文件时可只读参考 `STATUS.local.md` 的历史工程交接。讨论、复盘、同步各自留档。严禁提交 `.agent-local/` 和私有交接。
   - **公共里程碑**（版本号、功能清单、架构变更、离线 `pytest` 通过数、通用 Backlog）→ 写入受 Git 跟踪的 [STATUS.md](STATUS.md)。
   - **本机实库快照**（当前机器同步日期、个人交割单笔数、DuckDB 行数、自定义题材清单、单股实盘校对数字）→ **只写入被 `.gitignore` 忽略的 `STATUS.local.md`**，绝不回写到任何入库文档。

## 3. 技术栈与代码结构地图

- Python 服务和业务计算在 `src/`，双库存储在 `src/storage/`。解释器以本机配置或项目 `.venv` 为准。结构和接口查[数据契约](docs/DATA_CONTRACTS.md)。
- 界面在 `frontend/`，使用 React + TypeScript 和本机 HTTP 接口。源码 `run.bat` 启动[已校验的 React 构建](README.md#source-launch)。内嵌兼容页只读。[退役和回退说明](docs/ROADMAP.md#streamlit)记录旧版边界。
- `scripts/` 提供工程与运维入口，`tests/` 提供离线验证。协作权限查[角色表](docs/AI_COLLABORATION.md#roles)，需求和验收查[需求流程](docs/REQUESTS.md)，技能只说明各自操作。

## 4. 不可破坏的核心红线

1. **绝不丢失用户个人数据**：任何同步、刷新或 Schema 迁移必须保留 `daily_summary.notes`、`trade_round_trips` 的主观标签/心得、`trade_executions` 历史成交，以及 `CUSTOM_*` 自定义精选题材。
2. **绝不泄露本地数据与隐私**：严禁把 `data/`、`*.db`、`*.duckdb`、`config.local.toml`、`STATUS.local.md`、`*.local.*`、个人交割单 CSV/Excel 或截图提交到 Git；所有入库文档与 `.agents/` 文件中禁止硬编码本机盘符绝对路径、代理端口、Webhook URL 或个人实盘统计。
3. **底层数据只存一份，概念标签自由重叠**：行情与交易底层表严格单副本存储；展示/筛选时按多对多标签取数，不强制去重裁剪个股的副题材属性。
4. **零成本合规数据源**：不使用付费 Tushare 积分接口，不逆向私有 App 加密协议；详见 `.agents/rules/data-and-apis.md`。
5. **开源协议合规**：本仓库以 `GPL-3.0-or-later`（见 [LICENSE](LICENSE)）发布，新增第三方依赖必须与 GPLv3 兼容（如 MIT / BSD / Apache-2.0 / GPLv3）。

## 5. 业务结论的证据边界

现有[数据契约](docs/DATA_CONTRACTS.md)和本次数据不足以支持某个业务结论时，优先收窄结论，明确可验证的样本范围、时间或缺项。例如，行情覆盖未确认时，空结果可写为「当前可计算样本中暂未发现达到阈值的个股」。

新增业务判定逻辑或阈值须有明确的契约依据。涉及新口径时，先按[协作约定](docs/AI_COLLABORATION.md)由用户裁决，再更新契约和实现。UI 直接展示已有判定结果，避免自行推断数据完整性。
