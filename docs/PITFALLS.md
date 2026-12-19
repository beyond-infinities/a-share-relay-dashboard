# 历史踩坑与排雷记录 (PITFALLS)

记录本项目已复现的问题、根因与验证过的解法。

---

## 一、数据源与反爬限流坑

### 1. 东方财富 `push2` / `push2his` 高频限流 (`Push2RateLimitError`)
- **现象**：抓取全量概念板块第 4 页起报错，或调用 `index_zh_daily_em` 导致 `sh_index_pct` / `total_amount` 写入 `None`。
- **根因**：`push2.eastmoney.com` / `push2his` 对批量轮询有严格风控。
- **解法**：指数改用腾讯 `ak.index_zh_daily_tx`（新浪 `index_zh_daily_sina` 兜底）；现代概念改用东财 F10 域名 `emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax`（非 `push2`，且用 `IS_PRECISE is not None` 精准过滤行业/风格噪点）。

### 2. 腾讯单股前复权接口 `web.ifzq.gtimg.cn` 多线程触发 WAF 501
- **现象**：8 线程并发请求 `web.ifzq.gtimg.cn/appstock/app/fqkline/get` 返回 HTTP `501`（跳转 `waf.tencent.com/501page.html`），导致拉取 0 只股票。
- **根因**：腾讯单股历史 K 线域名对短时间高并发直接触发 WAF 封禁。
- **解法**：候选股 45 日前复权历史改用 **Baostock 单连接持久化 TCP (`adjustflag='2'`)**，当日 15:35–17:30 补齐改用 **`https://qt.gtimg.cn/q=...` 每批 50 只单次批量请求**（零 WAF，0.2 秒/批）。

### 3. AKShare `1.20.44+` 接口改名与空跌停池 `NoneType` 崩溃
- **现象**：`tool_trade_date_hist_sina` / `stock_zh_index_daily_em` / `stock_zh_index_daily` 不存在；无跌停股或超 30 天窗口时 `stock_zt_pool_dtgc_em` 抛 `TypeError("NoneType")` 或 `ValueError`。
- **解法**：升级为 `calendar_trade_date_hist_sina` / `index_zh_daily_tx` / `index_zh_daily_sina`；在 `src/fetcher.py::_retry_call` 区分「合法空池」与「网络瞬时异常」。

### 4. 开盘前（09:30 前）抓取写入昨日陈旧数据 & 部分超时把跌停数覆盖成 0
- **现象**：早盘 09:00 同步时，东财接口返回昨天的数据却被保存成今天日期；或某接口超时导致 `dt_count=0` 覆盖了正常记录。
- **解法**：`get_recent_trade_dates()` 增加 09:30 截断；新增 `_verify_eastmoney_qdate()` 校验返回 `qdate == trade_date`；`src/sync.py` 遇到任意子池网络异常直接跳过当日保存，绝不写入残缺快照。

### 5. Baostock 5 分钟线 TCP 永久挂起
- **现象**：拉取数百只股票 5m K 线时偶发卡死数十分钟不返回。
- **解法**：在 `src/theme_engine.py` 和 `src/anomaly_monitor.py` 调用 Baostock 前显式设置 `socket.setdefaulttimeout(15.0 ~ 20.0)`，异常时自动 `logout/login` 重连并恢复原 timeout。

---

## 二、并发、锁与性能坑

### 6. Windows 下 DuckDB 混合只读/读写连接冲突 & 多进程写锁
- **现象**：后台同步线程打开 `read_only=False` 时，前台 UI 打开 `read_only=True` 报错 `Can't open a connection to same database file with a different configuration`；跨进程同时读写直接报 Windows 文件占用 `IO Error`。
- **解法**：采用**同进程单队列后台线程 (`SyncJobManager`)**；在 `src/history_store.py` 为每个库文件路径维护 `threading.RLock` 串行化短连接，并按 `(path, st_ctime_ns)` 缓存 `init_history_db()` 避免只读路径反复触发写锁；SQLite 在 `src/db.py` 启用 `WAL` + `timeout=30.0` + `busy_timeout=15000`。

### 7. 在 `ThreadPoolExecutor` 中修改 `os.environ` 绕过代理导致线程竞态
- **现象**：多线程中反复进入/退出修改全局 `os.environ["HTTP_PROXY"]` 的上下文管理器，线程退出恢复代理时把正在发请求的兄弟线程搞超时。
- **解法**：多线程 HTTP 请求一律使用独立 `sess = requests.Session(); sess.trust_env = not bypass_proxy`，严禁在工作线程内篡改全局环境变量。

### 8. `build_theme_waves_and_dragons()` 全量 Pandas 循环耗时过久
- **现象**：每次同步都用 `g.iloc[i]` 和 `day_bars[day_bars["code"].isin(members)]` 遍历 3 年 35,000 次 `(波段, 日)`，单次耗时 60–120 秒，且每轮重复打开 DuckDB 读 `bars_5m`。
- **解法**：一次性预加载 `bars_5m`、将日线索引为 `{trade_date: {code: tuple}}` 字典（`O(|members|)` 查找）、仅 SQL 加载有效概念成分股，并新增 `incremental_days=30` 增量窗口合并（`concept_daily 0.48s` + `waves ~11s`）。

### 9. Streamlit 重跑路径无缓存全市场扫描 + 重复开关 DuckDB + 本地已最新时误发同步网络请求（点击看图卡 5–12 秒）
- **现象**：点击连板梯队或侧边栏查看单股前复权 K 线时，UI 卡顿长达 5–12 秒才刷出弹窗。
- **根因（3 重叠加）**：(1) `scan_market_severe_anomalies()` 裸奔在主页面重跑路径且 SQL 用 `MAX(close)/MIN(close) >= 0.30` 预筛，在普涨行情下把 3,470 只股（15.6 万行）全放进 Python 循环，每次点击空耗 **4.56 秒**；(2) `kline_engine.py` 误将自动补实时日线写成 `len(missing_days) <= 1`，导致本地已最新（`missing=0`）时仍同步请求 `qt.gtimg.cn`（最长阻塞 **6 秒**）；(3) 单股加载连续开关 DuckDB 7 次（每次打开 400MB 文件固定耗 ~35 ms，共耗 273 ms），叠加侧边栏 `get_history_stats()` 每次重跑全扫 371 万行（113 ms）。
- **通用解法（已沉淀为 `.agents/rules/dev-standards-and-contracts.md` 性能红线）**：
  1. 用 SQLite(`-wal`) + DuckDB(`.wal`) 的 `mtime_ns + size` 指纹 (`ui/common.py::get_db_cache_fingerprint`) 驱动 `@st.cache_data`，让高频只读查询在点击重跑时 `< 1 ms` 命中且写库后自动失效；
  2. 嵌入式 DuckDB 单业务请求的多表查询合并到**一次只读连接**（`load_stock_kline_duckdb_payload`，7 次连接 273 ms → 单连接 34.5 ms），严禁在 `for` 循环中开库；
  3. 窗口预筛改用当前态 `arg_max(close, trade_date) / MIN(close)`（附安全余量与保底条件），冷跑 4,560 ms → 958 ms 且结果 100% 一致；
  4. 离线优先：严格仅当 `len(missing_days) == 1` 时才发起短超时 `(1.5s, 2.5s)` 实时快照请求，本地已最新或查看历史日时 **0 网络请求**。

---

## 三、金融口径与数据对齐坑

### 10. 异动扫描时 DuckDB 滞后导致非涨停强势股读到旧收盘价
- **现象**：`2026-12-09` 实盘校对 `000158 常山北明` 时，看板算出 `23.72 / +82.6%`，实际应为 `25.25 / +93.37% / T+1 +13.74%`。
- **根因**：DuckDB `daily_bars` 停在 `12-07`，常山北明在 `12-08/12-09` 未涨停，未被 `market.db` 涨停池融合覆盖。
- **解法**：新增 `recent_qfq_bars` 轻量缓存表，按 `latest_close/min_12d >= 1.45 OR latest_close/min_32d >= 1.95` 精筛 ~70 只高涨幅候选股 + 近 3 日连板股，通过 Baostock 前复权 + `qt.gtimg.cn` 批量更新至当日，并在前端展示 `数据日` 列。

### 11. 交割单归因中东财行业名 vs Baostock 证监会行业名不匹配 & ETF 误标
- **现象**：涨停池买入的交割单 `entry_sector_rank` 为 `NaN`；ETF 交易被诊断为 `待补历史日线`。
- **解法**：`src/trade_analytics.py` 优先按 Baostock 行业名匹配 `hist_industry_daily`；将 `51/56/58/15/16` 开头的代码直接标注为 `ETF波段介入`，并在 F10 概念采集时自动跳过 ETF。

---

## 四、Streamlit / Plotly 前端坑

### 12. `st.tabs()` 全量后台重跑拖慢点击且无法埋点
- **现象**：8 个顶层页面用 `st.tabs()` 时，任意筛选触发全部 8 页的 DuckDB 查询与图表重绘。
- **解法**：顶层改为按需懒加载的横向 `st.radio`（配合 `flex-wrap: wrap !important` 防右侧溢出），并按页拆分为 `ui/tab_*.py`。

### 13. Streamlit 1.68 顶部主标题被顶栏裁切
- **现象**：`.block-container { padding-top: 1.3rem }` 导致页面顶部 `h2` 标题及 emoji 上半截被透明工具栏遮住。
- **解法**：设置 `.block-container { padding-top: 3.1rem !important }` 并增加 `h1/h2/h3` 行高 `1.38`。

### 14. Plotly 图表标题与横向图例重叠 & 热力图 `MM-DD` 被误解析为年份
- **现象**：标题盖住 legend；热力图横轴 `11-28` 等字符串被 Plotly 当成 `Jan 2000–Jan 2001` 压缩成细条。
- **解法**：统一走 `ui/common.py::apply_chart_layout()`（`t=72`, `title y=0.97`, `legend y=1.02`），热力图与 K 线强制 `xaxis=dict(type="category")`。

### 15. Streamlit 双层导航 CSS 串扰、`st.segmented_control` 反选 `None` 与 TOC 锚点漂移
- **现象**：把工作区导航迁到左侧边栏、主区保留单行子视图后，全局 `div[role="radiogroup"]` CSS 会干扰侧边栏纵向菜单；改用 `st.segmented_control` 时误点当前已选中项会反选返回 `None` 导致正文空白；子页拆分后侧边栏目录锚点容易漏同步。
- **解法**：CSS 严格分域隔离（`[data-testid="stSidebar"] div[role="radiogroup"]` 纵向全宽菜单 vs `section.stMain div[role="radiogroup"]` 横向单行胶囊）；子视图继续使用必有单选值的 `st.radio(horizontal=True)` 并按工作区独立分配 `key=f"nav_subview_{ws_idx}"` 记忆停留页；以 `ui/common.py::WORKSPACE_NAV` + `PAGE_TOC_MAP` 为单一事实来源，并用 `tests/test_ui_navigation.py` 自动守护锚点、路由与渲染入口签名一致性。

### 16. 受限沙盒下 `streamlit.testing.v1.AppTest` 阻塞在 `asyncio.socketpair()`
- **现象**：在无网络/受限本地沙盒中运行 `AppTest.from_file("app.py").run()` 时，进程卡死在 Windows `asyncio.proactor_events._make_self_pipe` (`socket.socketpair`)，根本未进入业务代码。
- **解法**：离线自动化 UI 防回归以纯静态 AST/源码检查 + 真实模块导入与 `inspect.signature` 签名校验（如 `tests/test_ui_navigation.py`）+ 核心业务函数单测为主，不将 `AppTest` 事件循环塞进离线 `pytest` 基线。

### 17. `st.dataframe(on_select="rerun")` + `@st.dialog` 关闭后误重弹，以及跨年 K 线 `MM-DD` 坐标碰撞
- **现象**：(1) 开启 `st.dataframe(on_select="rerun")` 后，用户点行弹出 `@st.dialog` 并关闭弹窗，随后再切其他筛选控件时，因为表格行选中状态仍留在组件里，弹窗会被重复触发；若传入未 `reset_index(drop=True)` 的过滤 DataFrame，位置索引还可能错位；(2) K 线横轴若仅用 `MM-DD` 分类标签，在切换 `250日 / 全3年` 时不同年份的同月同日会碰撞折叠；(3) 历史除权前成交的交割单原始价格直接画在前复权 K 线上会严重偏离实体。
- **解法**：(1) 所有可点选表格在渲染前强制 `.reset_index(drop=True)`，并通过 `ui/stock_viewer.py::resolve_dataframe_row_selection_trigger` 按 `table_key` 记录上次已处理的 `(row_idx, code)`，仅在选中真正变化时触发弹窗且渲染后立即消费 `_kline_dialog_open` 标记；(2) 前复权 K 线横轴统一采用带年份前缀的 `YY-MM-DD` 分类标签（`xaxis=dict(type="category")`）；(3) `B/S` 点纵坐标统一乘以成交日 `qfq_factor` 对齐前复权 K 线，同时在 Hover 提示保留原始真实成交价。

---

## 五、Windows / PowerShell 5.1 / Git 环境坑

### 18. `pandas 3.x` 依赖回溯冲突 & 迁移目录后 `.venv` 指向失效旧 Python
- **现象**：不锁版本安装触发 `pandas 3.1.2` 与 Streamlit/AKShare 冲突；项目迁移磁盘/目录后 `.venv` 指向已删除的旧 Python 解释器。
- **解法**：`requirements.txt` 锁定 `pandas>=2.2.0,<3.0.0`；使用当前有效 Python 执行 `& '<PYTHON_312_EXE>' -m venv --upgrade .venv` 重建指向（本机解释器路径可记录在 `config.local.toml` 的 `[paths].system_python`）。

### 19. Windows 代理、PowerShell 5.1 引号与 Git 所有权/推送重置
- **现象**：本机代理导致国内行情 SSL 超时（需直连），而推送 `github.com` 直连又易出现 `Recv failure: Connection was reset`（需走系统代理）；PowerShell 5.1 不支持 `&&`/`||` 且内联双引号转义易吞引号；跨盘目录执行 Git 偶发 `dubious ownership`。
- **解法**：行情默认直连模式（可在 `config.local.toml` 的 `[network].bypass_proxy` 定制）；推送 GitHub 遇重置时优先读取 `config.local.toml` 的 `[network].git_push_proxy` 或 Windows 注册表 `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyServer` 并单次传入 `-c http.proxy=...`；跨盘 Git 命令按 `[git].safe_directory` 传入 `-c safe.directory=<REPO_ROOT>`。

### 20. 类方法默认参数在定义时绑定 `DEFAULT_DB_PATH` 绕过实例隔离（`SyncJobManager.submit_pipeline`）
- **现象**：测试中构造 `SyncJobManager(db_path=tmp_sql, history_db_path=tmp_duck)` 后调用 `mgr.submit_pipeline(...)`（未显式重传路径），由于方法签名写死 `db_path=DEFAULT_DB_PATH` 而非 `None`，导致实例配置的临时路径被忽略并误写了真实生产库。
- **根因**：Python 函数默认参数在定义期即求值固定；当实例类已保存 `self._db_path` 时，对外方法若再用模块常量作默认值，调用方省略参数就会静默覆盖实例属性。
- **解法**：`SyncJobManager.submit_pipeline()` 签名改为 `db_path: Path | str | None = None, history_db_path: Path | str | None = None`，内部回退至 `self._db_path` / `self._history_db_path`；所有端到端与 UI 冒烟测试增加生产双库 `(mtime_ns, size)` 前后一致性断言强制拦截越界写入。

### 21. 北交所 `920xxx` 代码前缀与沪市 `9` 前缀判断顺序冲突
- **现象**：将股票代码转换为东财 `SH/SZ/BJ` 或腾讯 `sh/sz/bj` 前缀时，若先判断 `code.startswith(("6", "9"))` 再判断北交所 `("8", "4", "92")`，则北交所 `920xxx` 新代码会被误判为沪市 `SH920xxx` / `sh920xxx`。
- **根因**：沪市 B 股历史上占用了 `900xxx`，而北交所 2024 年起启用 `920xxx` 号段，二者同以 `"9"` 开头。
- **解法**：在 `src/common/stock_codes.py` 中统一所有交易所前缀映射函数，严格**先判北交所 `("8", "4", "92")`**，再判沪市 `("6", "9", ...)`，最后回退深市 `SZ/sz`，并通过 `tests/test_common.py` 锁定 `920001` 回归用例。

### 22. 单次会话承担过大迭代触发上下文压缩、质量下降或上下文溢出
- **现象**：在单个 AI 会话中连续执行大规模多文件重构或跨阶段迭代（如单会话串联 Phase 1 + Phase 2，或一次改动 20+ 核心文件、数千行 Diff 并叠加完整测试与活文档更新），会在末期触发上下文压缩甚至直接耗尽上下文窗口；压缩后容易出现遗留死导入/残留局部变量、UI 复用组件收口不彻底、部分边界情况漏检，往往还需另开独立审查会话善后。
- **根因**：大文件读取、长 `git diff`、全量测试输出与多轮排查日志会迅速填满上下文窗口；一旦发生摘要压缩，跨文件隐式约定与边角细节的保真度会显著下降。
- **解法**：在**制定迭代或大功能计划阶段强制评估工作量并给出建议的会话拆分方案**——按改动核心文件数、预估 Diff 规模与独立验收闭环切分会话（经验舒适区：单会话聚焦单一清晰阶段/子目标，控制核心代码改动在约 ≤ 10–15 个文件或可一次性完整自审的体量内，并具备独立 `pytest -v` 绿灯与可提交检查点）；若某阶段同时包含底层引擎改造、多页 UI 接线与实盘校对，优先拆为「会话 A（核心引擎 + 离线单测）→ 会话 B（UI 集成 + 冒烟 + 文档收口）」，交接时将明确进展与复核清单落盘至 `STATUS.md` / `STATUS.local.md` 或阶段计划文档，绝不在已很重的会话里强开下一阶段。

### 23. Baostock `10002007` 断流不抛异常且 17:30 前空返误推 `sync_checkpoint`
- **现象**：Baostock 批量拉取日线遇 TCP 断流或超时时，若仅 `except Exception` 重连，后续股票仍会全部失败；同时在 17:30 前日线未出时若将空返或旧数据仍写入 `max(max_td, end_ymd)` 到 `sync_checkpoint`，下次同步会永久跳过当日并制造隐蔽断档。
- **根因**：`baostock.util.socketutil.send_msg` 内部吞掉 socket 异常并改为返回 `rs.error_code = '10002007'`（甚至在 `rs.next()` 分页中途变非 `"0"`），不会触发 Python 异常分支；原断点逻辑又用目标日期 `end_ymd` 覆盖了实际拿到的 `max_td`。
- **解法**：查询后与 `_fetch_bs_table(rs)` 分页完成后**双重检查 `rs.error_code != "0"`** 并抛出 `RuntimeError` 走 `reconnect_baostock(bs)` 重试一次；`sync_checkpoint` 严格仅在拿到非空数据时推进至 `max(last_done, max_td)`，空返绝不推进，并在 `tests/test_history_sync.py` 锁定 `10002007` 与 17:30 前空返/滞后回归用例。

### 24. 只读 SQLite 路径误调 `init_db()` 触发写锁并击穿 UI WAL 指纹缓存
- **现象**：前端或只读诊断函数（如 `detect_daily_bars_gap()`）读取 `market.db` 的 `daily_summary` 日期时，如果顺手调用 `init_db(market_db_path)`，会导致每次只读探测都触发 SQLite 写事务。
- **根因**：`init_db()` 会打开读写连接并执行迁移检测与 `PRAGMA user_version`，即使表结构无变化也可能更新 `market.db-wal` 的 `mtime_ns/size`，从而破坏 `ui/common.py::get_db_cache_fingerprint()` 缓存命中率并在并发写时争抢写锁。
- **解法**：所有纯只读 SQLite 辅助查询统一通过 URI 只读模式（`file:<abs_uri>?mode=ro`）连接并捕获 `sqlite3.OperationalError` 兼容空库/未建表态，在 `tests/test_history_sync.py` 与本机只读抽检中强制断言 `market.db` `(mtime_ns, size)` 前后零变动。

### 25. SQLite WAL 模式 `?mode=ro` 首次读物化 0 字节 `-wal` 文件导致缓存首读误失效
- **现象**：SQLite WAL 模式数据库在最后一次读写连接正常关闭并清理 `-wal` 后，首次以 URI 只读模式（`?mode=ro`）打开查询时，虽然不写入任何 WAL 帧且主库零变动，但 SQLite 会生成一个 0 字节的 `market.db-wal` 占位文件（并在只读连接关闭时保留）；若缓存指纹直接取 `-wal` 的 `(mtime_ns, size)`，会导致首次只读后指纹从 `(0, 0)` 跳变为 `(mtime_ns, 0)` 触发多余缓存穿透。
- **根因**：WAL 读协议需要建立共享内存与 `-wal` 句柄，只读连接无权在关闭时删除空 `-wal`；0 字节 `-wal` 不包含任何未提交帧。
- **解法**：在 `ui/common.py` 中对 `-wal`/`.wal` 使用 `_wal_sig()`，当 `st_size == 0` 时归一化为 `(0, 0)`（真实写盘或 checkpoint 均会改变非零 WAL 大小或主库 `mtime_ns/size`，零漏失）；只读单元测试校验主库 `(mtime_ns, size)` 零变动且 `-wal` 体积为 0，并验证连续第二次只读所有文件签名完全不变。

### 26. 日线历史深度升级（如 1 日/60 天 → 3 年）受 `sync_checkpoint` 跳过保护导致零写入
- **现象**：用户先执行档位 1（当日快照）或档位 2（近 60 天日线）后，`sync_checkpoint.last_synced_date` 已推进到最新交易日；随后在冷启动向导或就绪度引导条中点击升级更深历史窗口（如 60 天或 3 年回测包）时，若 `PipelineOptions.history_repair_gaps=False`，`sync_baostock_history` 会按 `last_done >= end_ymd` 跳过全部股票（或次日仅向前回看 20 天），导致历史深度扩充沦为空跑。
- **根因**：`sync_checkpoint` 仅记录已同步到的**最晚日期**，不记录每只股票的**最早覆盖日期**；纯尾端增量补齐应走断点跳过，而历史深度扩充必须重扫目标起始日期。
- **解法**：在 `src/data_readiness.py` 中明确区分**尾端断档恢复**（`history_repair_gaps=False`，跳过最新股）与**历史深度扩充/档位升级**（`short_term_standard`、`full_quant_3y`、龙头 60 天引导及浅历史 `<31d`/`<60d` 扩深动作强制 `history_repair_gaps=True`），并在 `tests/test_data_readiness.py` 锁定该契约。

### 27. 重新打开页面时重复弹出旧任务的完成或失败通知
- **现象**　点过「刷新最新数据」或「稍后」，重开浏览器又看到同一任务。点「稍后」还会重跑整页。
- **根因**　`st.session_state` 的标记随会话消失，`get_latest_snapshot()` 在空闲时会返回历史首条，服务重启也会读回旧日志。片段内无参数的 `st.rerun()` 会重跑整个应用。
- **修复**　共享管理器只在当前任务结束时发布通知，在同一把锁下领取首次提醒并按任务 ID 确认。用按钮回调在片段重绘前收起横幅，仅主动刷新才更新缓存版本并重跑整页。回归覆盖双会话、迟到的旧确认及历史恢复。
- **双页交错点击**　A 页点「稍后」后，B 页在下次轮询前仍可点击旧横幅的刷新按钮。若先轮询，返回空或新任务就会漏掉 B 页的点击。因此刷新回调只暂存被点击的任务 ID，片段先取出并清除请求，再按原 ID 确认并刷新本页。新任务的首次提醒留给下一次轮询。

### 28. 重复设置相同的 SQLite 版本号导致只读页面缓存失效
- **现象**　同一复盘日连续渲染时，日线未更新，广度查询仍重复执行。对比双库指纹发现只有 SQLite 主库的修改时间在变化。
- **根因**　盘后数据读取调用 `init_db()`，即使没有待执行的迁移，重复设置相同的 `PRAGMA user_version` 也会写入 WAL。
- **修复**　无待执行迁移时仅修复落后的版本号。回归用另一个连接的 `PRAGMA data_version` 检查是否发生提交，并通过实际页面入口验证同日命中、切日隔离和更新后重新查询。

### 29. Streamlit 切日或切页后清理笔记控件
- **现象**　返回原日期时，未保存的内容可能恢复为库中原文。一直保留所有控件键的测试替身容易漏掉这一点。
- **根因**　Streamlit 会清理本轮没有渲染的控件状态。给编辑器键加日期可以区分日期，仍无法跨页面保留草稿。
- **修复**　用 `on_change` 把文字复制到按日期区分的普通会话键，包括清空后的空字符串。保存成功或改回原文后清掉该日草稿。离线测试模拟移除控件键，浏览器另验切日、切页与新会话。

### 30. 新浪 1 分钟线的竞价时间与复盘时点
- **现象**　按 240 个交易分钟等距建表时，收盘前看似少了两条。按成交秒数向上取整又会提前读到下一分钟的价格。
- **原因**　当前源把开盘成交计入 09:31，14:57 后直接给出 15:00 收盘竞价结果，时间戳标示区间结束。
- **处理**　逐个核对 [238 个预期时点](DATA_CONTRACTS.md#review-intraday)，不补造 14:58、14:59。查询先从开盘累计量额，再截取截至指定时刻已结束的分钟。上游改变时间划分时重新核验。

### 31. 乱序导入会让账本增量漏查
- **现象**　账本核到 8 日，券商文件先补了 10 日。按最新成交日拉取会漏掉 9 日。缺少时间和委托号的同要素分笔还可能被唯一键静默跳过。
- **根因**　多来源共用成交表，最新一行无法证明账本已连续核完。表和哈希都缺少账户维度。
- **处理**　先确认同账户，用[只读检查](DATA_CONTRACTS.md#tzzb-reconciliation)计算含首日的回查范围并检查最终哈希。混库仅核对，冲突分笔单列待核。

### 32. 分时命令退出 1 时结果行数不同
- **现象**　同样退出 1，可能没有输出，也可能已有成功结果。
- **根因**　路径和日线库检查在逐股输出之前，维护日志在输出之后。
- **处理**　分别读取标准输出和标准错误。无结果时查整批错误，有结果时逐行核对状态。测试覆盖禁写、坏库、缺库、部分成功和日志失败。

### 33. 多个会话在同一工作树写入
- **现象**　工程、讨论和同步会话分别更新同一份交接或公共文件，单看 Git 状态无法还原各自的意图。
- **根因**　模型名称和任务名称不能区分会话。先查询空闲再覆盖登记有竞争窗口，把锁文件存在视作占用会让崩溃后的接管受阻。
- **处理**　将各类交接分开。登记使用固定文件上的系统短锁，锁内重读旧版本并原子更新。恢复前核对当前身份、版本及未提交差异。写入失败保留旧登记，被替换的会话停止落笔。预检不覆盖绕过命令的写入。

### 34. 协作预检和 Windows 管道的回退行为
- **现象**　已有配置解析失败时预检仍允许默认路径。含特殊字符的登记或需求在 GBK 管道中无法输出。
- **根因**　应用启动时容忍缺失或损坏的配置。直接输出 Unicode 又依赖终端编码。
- **处理**　协作工具区分缺文件和加载失败，后者只提供只读诊断。文件用 UTF-8，命令行 JSON 转义非 ASCII 字符。用无效 TOML 和 GBK 流验证。

### 35. 单条损坏提报影响整个需求箱
- **现象**　旧格式提报混入数字优先级时，与新格式的字符串优先级一起排序会导致所有需求不可见。
- **处理**　逐条按版本验证原文和回执后再排序，混用字段的文件列入 damaged。完整列表和开放摘要都要验证正常需求仍能读取。

### 36. 岗位配置和实际调用需要分别验证
- **现象**　TOML 和本机检查均通过时，已有会话仍可能没有按名委派入口。普通子线程也可能按提示词模仿岗位回答。
- **处理**　在新会话使用合成案例，核对子线程创建、等待、完成及配置特有的输出，不在父提示里写出预期标题。记录实际客户端和证据范围。子角色继承父权限，需要只读沙箱时在父会话设置。

### 37. 脱敏摘要仍要核对归并链
- **现象**　需求归并后丢失主单或形成环时，详情拒绝读取，直接按原 ID 生成的岗位摘要却可能仍显示归并成功。
- **处理**　收件箱和岗位摘要共用只读查询，先核对完整归并链，再按六个字段生成摘要。主单编号、说明和自由文本不随摘要转交。

### 38. 侧栏任务运行时独立进程仍能提交同步
- **现象**　页面单例只知道本进程的任务。独立命令可同时写同一库，即使两端只共享一个库文件。
- **处理**　在管理器启动线程前分别锁定实际库路径，直到日志写完。加载历史也可能初始化 SQLite，命令禁用历史恢复。用独立解释器验证拒绝重复提交，用临时双库验证启动失败、快照异常后能再次提交。测试导入前隔离默认数据目录，避免默认管理器在用户目录创建锁文件。

### 39. 已完成序列的登记版本变化不应阻塞诊断
- **现象**　历史序列已经走完，产品会话重新登记或提交计划后，`sequence-status` 仍报 `sequence registration changed`，无法判断上一轮是否真的完成，也无法开始下一轮。
- **根因**　序列绑定把登记 revision、HEAD 和工作范围作为全生命周期的强绑定。完成后的历史记录不再需要阻止只读诊断，直接覆盖又会丢失顺序和投递证据。
- **处理**　活动序列继续 fail-closed，必须显式 `sequence-rebind --expect REVISION --by-user` 才能换绑当前登记，并保留 order、cursor、deliveries 及投递时的历史 revision/thread。完成序列只读返回 `completed/stale` 诊断。启动新序列时用显式 `sequence-start --order ... --by-user`，先归档旧记录再建立新绑定，禁止自动续接或重发保留投递。

### 39. 回补指定交易日时旧快照被清空或混入后续候选
- **现象**　超窗异常被转换成空表，指数可用时仍可能覆盖旧池。日期校验超时后按请求日保存，无法证明源数据日期。仅截断下载范围也会让最近入选的股票挤掉目标日候选。
- **处理**　日期缺失或校验失败、子池超窗时跳过整日保存。仅跌停接口允许把特定的 `NoneType` 异常当作空池，其他子池同类解析异常需重试，失败时保留原记录。前复权候选的日期窗口和窗口内价格都用同一截止日，在临时双库中同时验证旧池保留、早晚两组候选和不指定日期的路径。

### 40. 切日后旧原稿被当作新一天的空讨论
- **现象**　调用方传入前一天已读取的原稿时，如果先检查新一天的讨论文件是否存在，会把日期不匹配误判为可初始化。
- **处理**　原稿和讨论状态都携带交易日。读取前核对原稿日期，追加前再核对日期与原稿指纹，保存时校验当前版本。在合成样本中覆盖次日尚无讨论、同名题、同章多题和重排后的逐题更新。

### 41. 只看最后一条纪要会漏掉后来出现的证据缺口
- **现象**　核账后的交易题已有结论，后续发现只有截图或资料尚未核对，原纪要仍保留当时的核实状态。
- **处理**　按顺序读取纪要和来源变化，另算题目当前的待核状态。成交资料不足时只将已讨论的交易题恢复待核。补齐资料后需再写一条核对结果，不能单靠切换来源解除待核。

### 42. 消息入队后恢复失败，命令仍返回成功
- **现象**　[本机回环实验](INBOX_NOTIFICATION.md)中，模拟服务接受消息、拒绝恢复。CLI 输出警告并返回 0。已加载的空闲会话也可能只收到入队和状态查询请求。
- **处理**　分开记录入队、恢复与原会话实际查收的证据。故障时保留原回执并人工查收。读取期间收到的新事件合并为一次补读，检查是否有新事件和结束读取须在同一临界区内完成。

### 43. 一次投递的两个调用都返回非零
- **现象**　两个进程竞争一次试发，先取得锁的进程已发出消息，写回结果时另一进程正在复核预留记录。两边都可能返回 1。仅检查退出码会误判为没有投递。
- **处理**　先保存一次性预留，释放锁后调用 CLI。写回失败时分开报告持久状态与投递观察，禁止重发。测试直接核对模拟发送次数、持久状态和进程重启后的拒发结果。两个输出流都要检查恢复警告。

### 44. CLI 路径变化后仍要能核对已排队事件
- **现象**　入队后升级或移除 CLI，若把发送工具校验放在全部状态查询之前，原主写就看不到先前的投递结果。
- **处理**　分开核对主写绑定与 CLI 路径。发送时仍要求原路径匹配。读取已存回执和领取已到达的消息时，继续严格校验原身份、授权范围和最新票据。

### 45. 混合日期格式可能让未来行情进入历史日 K
- **现象**　按字符串比较时，带短横线的未来日期可能排在八位复盘日之前。若直接参与前复权，它会改变此前的价格和均线。中间缺一日也可能被误算为除权。
- **处理**　标的和交易日历都只接受可解析的八位日期。按本地日历检查内部断档，明确停牌可跳过，其余缺口截断复权链。先对连续区间计算均线，再缩放视图。用未来日期、已知停牌、缺行和失效前收分别回归。

### 46. 同日两套情绪分与空白归因
- **现象**　盘后快照与历史回算可能在同一天给出不同的情绪分和连板数。原始涨停池可能没有原因列，部分个股的明细又可能遮住其他个股的原始原因。
- **处理**　首页和周期观察从同一事务读取所选日快照与此前的连续性证据。归因按日期、代码和题材逐条合并。涨停后发布的消息隔离，盘后复盘单独标源，仅在同步时核对。检查无原因列、混合来源、缺失纠正、复跑、跨日和晚一秒的样例。
- **回归**　概念热力图保留全零日期，行业先选有涨停池的快照再截取最近十日。基准指数先检查目标日的有效收盘，缺值时尝试备用源，中间交易日缺价时禁止把跨日涨幅记作单日涨幅。

### 47. 历史波段的结束日和候选日不能混用
- **现象**　只按启动日过滤会让较晚的确认状态和峰值混进早期回顾。若前收或日 K 沿用顶部交易日，同一候选的图表和分数也可能来自不同日期。
- **处理**　先限定波段的最新或结束日，再按确认条件、数量和共振取榜。选中波段的候选日期按并集合并，分数保留各题材记录。分时、前收和日 K 共用实际候选日。缺失分时格点不能当作零成交量跳过，累计均价在缺口后留空。

### 48. 缓存补价可能跨过停牌或缺失交易日
- **现象**　最后一条有效收盘之后仍可能有 ST 或停牌标记。日线和指数同时缺一天时，只看两表会缩短偏离窗口。单个日期的指数记录也不足以证明可以计算偏离。
- **处理**　状态检查到所选日，按日线、指数、前复权、历史日汇总和盘后快照与四池核对日期。缺口不拼接，明确停牌单独处理。候选未能计算时，再核实是否有可比较的连续样本。用同时缺日、单点基准、间断基准、真实零命中和晚到状态分别回归。SQLite 只读连接可能产生空 WAL，不能把空文件出现当作行情改变。

### 49. 行情重抓期间保存的笔记可能回退
- **现象**　笔记保存返回成功，重抓同日行情后却恢复为旧原文。
- **根因**　重抓在取得 SQLite 写锁前先读笔记，随后才替换股池和汇总。中间提交的新笔记会被旧副本覆盖。
- **处理**　把旧笔记读取移到股池写入后的同一事务内。保存端持锁核对日期和原文版本。回归测试在首条股池写入前插入一次独立保存，核对重抓后的原文。
