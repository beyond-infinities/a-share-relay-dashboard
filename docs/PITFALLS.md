# 历史踩坑与排雷记录 (PITFALLS)

记录本项目从 `v1.0.0` 到 `v1.8.0` 实际踩过的真实坑点与已验证解法，供后续迭代查阅避雷。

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

---

## 三、金融口径与数据对齐坑

### 9. 异动扫描时 DuckDB 滞后导致非涨停强势股读到旧收盘价
- **现象**：`2026-12-09` 实盘校对 `000158 常山北明` 时，看板算出 `23.72 / +82.6%`，实际应为 `25.25 / +93.37% / T+1 +13.74%`。
- **根因**：DuckDB `daily_bars` 停在 `12-07`，常山北明在 `12-08/12-09` 未涨停，未被 `market.db` 涨停池融合覆盖。
- **解法**：新增 `recent_qfq_bars` 轻量缓存表，按 `latest_close/min_12d >= 1.45 OR latest_close/min_32d >= 1.95` 精筛 ~70 只高涨幅候选股 + 近 3 日连板股，通过 Baostock 前复权 + `qt.gtimg.cn` 批量更新至当日，并在前端展示 `数据日` 列。

### 10. 交割单归因中东财行业名 vs Baostock 证监会行业名不匹配 & ETF 误标
- **现象**：涨停池买入的交割单 `entry_sector_rank` 为 `NaN`；ETF 交易被诊断为 `待补历史日线`。
- **解法**：`src/trade_analytics.py` 优先按 Baostock 行业名匹配 `hist_industry_daily`；将 `51/56/58/15/16` 开头的代码直接标注为 `ETF波段介入`，并在 F10 概念采集时自动跳过 ETF。

---

## 四、Streamlit / Plotly 前端坑

### 11. `st.tabs()` 全量后台重跑拖慢点击且无法埋点
- **现象**：8 个顶层页面用 `st.tabs()` 时，任意筛选触发全部 8 页的 DuckDB 查询与图表重绘。
- **解法**：顶层改为按需懒加载的横向 `st.radio`（配合 `flex-wrap: wrap !important` 防右侧溢出），并按页拆分为 `ui/tab_*.py`。

### 12. Streamlit 1.68 顶部主标题被顶栏裁切
- **现象**：`.block-container { padding-top: 1.3rem }` 导致页面顶部 `h2` 标题及 emoji 上半截被透明工具栏遮住。
- **解法**：设置 `.block-container { padding-top: 3.1rem !important }` 并增加 `h1/h2/h3` 行高 `1.38`。

### 13. Plotly 图表标题与横向图例重叠 & 热力图 `MM-DD` 被误解析为年份
- **现象**：标题盖住 legend；热力图横轴 `11-28` 等字符串被 Plotly 当成 `Jan 2000–Jan 2001` 压缩成细条。
- **解法**：统一走 `ui/common.py::apply_chart_layout()`（`t=72`, `title y=0.97`, `legend y=1.02`），热力图与 K 线强制 `xaxis=dict(type="category")`。

### 14. Streamlit 双层导航 CSS 串扰、`st.segmented_control` 反选 `None` 与 TOC 锚点漂移
- **现象**：把工作区导航迁到左侧边栏、主区保留单行子视图后，全局 `div[role="radiogroup"]` CSS 会干扰侧边栏纵向菜单；改用 `st.segmented_control` 时误点当前已选中项会反选返回 `None` 导致正文空白；子页拆分后侧边栏目录锚点容易漏同步。
- **解法**：CSS 严格分域隔离（`[data-testid="stSidebar"] div[role="radiogroup"]` 纵向全宽菜单 vs `section.stMain div[role="radiogroup"]` 横向单行胶囊）；子视图继续使用必有单选值的 `st.radio(horizontal=True)` 并按工作区独立分配 `key=f"nav_subview_{ws_idx}"` 记忆停留页；以 `ui/common.py::WORKSPACE_NAV` + `PAGE_TOC_MAP` 为单一事实来源，并用 `tests/test_ui_navigation.py` 自动守护锚点、路由与渲染入口签名一致性。

### 15. 受限沙盒下 `streamlit.testing.v1.AppTest` 阻塞在 `asyncio.socketpair()`
- **现象**：在无网络/受限本地沙盒中运行 `AppTest.from_file("app.py").run()` 时，进程卡死在 Windows `asyncio.proactor_events._make_self_pipe` (`socket.socketpair`)，根本未进入业务代码。
- **解法**：离线自动化 UI 防回归以纯静态 AST/源码检查 + 真实模块导入与 `inspect.signature` 签名校验（如 `tests/test_ui_navigation.py`）+ 核心业务函数单测为主，不将 `AppTest` 事件循环塞进离线 `pytest` 基线。

---

## 五、Windows / PowerShell 5.1 / Git 环境坑

### 16. `pandas 3.x` 依赖回溯冲突 & 迁移目录后 `.venv` 指向失效旧 Python
- **现象**：不锁版本安装触发 `pandas 3.1.2` 与 Streamlit/AKShare 冲突；项目迁移磁盘/目录后 `.venv` 指向已删除的旧 Python 解释器。
- **解法**：`requirements.txt` 锁定 `pandas>=2.2.0,<3.0.0`；使用当前有效 Python 执行 `& '<PYTHON_312_EXE>' -m venv --upgrade .venv` 重建指向（本机解释器路径可记录在 `config.local.toml` 的 `[paths].system_python`）。

### 17. Windows 代理、PowerShell 5.1 引号与 Git 所有权/推送重置
- **现象**：本机代理导致国内行情 SSL 超时（需直连），而推送 `github.com` 直连又易出现 `Recv failure: Connection was reset`（需走系统代理）；PowerShell 5.1 不支持 `&&`/`||` 且内联双引号转义易吞引号；跨盘目录执行 Git 偶发 `dubious ownership`。
- **解法**：行情默认直连模式（可在 `config.local.toml` 的 `[network].bypass_proxy` 定制）；推送 GitHub 遇重置时优先读取 `config.local.toml` 的 `[network].git_push_proxy` 或 Windows 注册表 `HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyServer` 并单次传入 `-c http.proxy=...`；跨盘 Git 命令按 `[git].safe_directory` 传入 `-c safe.directory=<REPO_ROOT>`。
