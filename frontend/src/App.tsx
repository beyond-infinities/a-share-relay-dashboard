import { lazy, Suspense, useEffect, useState } from "react";
import { fetchHomeRelay } from "./api/client";
import type { NoteEdits } from "./components/JournalPage";
import { AnomalyPanel } from "./components/AnomalyPanel";
import { CycleObservationPanel } from "./components/CycleObservationPanel";
import { MetricCards } from "./components/MetricCards";
import { RelayLadderTable } from "./components/RelayLadderTable";
import { RelayFeedback } from "./components/RelayFeedback";
import { StockChartDialog } from "./components/StockChartDialog";
import { ThemePanel } from "./components/ThemePanel";
import type { HomeRelayPayload, Filters, Stock } from "./types";
import { workspace } from "./api/workspace";
import { selectedTool, WorkspaceNav } from "./components/WorkspaceNav";
import "./styles.css";
import "./components/workspace.css";

const EmotionPage = lazy(() => import("./components/EmotionPage"));
const RotationPage = lazy(() => import("./components/RotationPage"));
const RadarPage = lazy(() => import("./components/RadarPage"));
const AnomalyScanPage = lazy(() => import("./components/AnomalyScanPage"));
const JournalPage = lazy(() => import("./components/JournalPage"));
const Correction = lazy(() => import("./components/Correction"));
const pages = { "#emotion": "情绪周期", "#rotation": "题材轮动", "#radar": "主线龙头雷达",
  "#anomaly": "严重异动扫描", "#journal": "简报与笔记" };
const currentAnchor = () => window.location.hash || "#overview";
const initial: Filters & { date: string } = {
  date: "", min_lianban: 2, concept: "", industry: "", board_shape: "", show_first_board: false,
};
const shapes = ["一字板", "T字板", "早盘秒板", "烂板回封", "分歧回封", "尾盘偷袭", "换手封板"];
const iso = (date: string) => date.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");

export default function App() {
  const [query, setQuery] = useState(initial);
  const [payload, setPayload] = useState<HomeRelayPayload | null>(null);
  const [error, setError] = useState("");
  const [stock, openStock] = useState<Stock | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [anchor, setAnchor] = useState(currentAnchor);
  const [edits, setEdits] = useState<NoteEdits>({});
  const journal = anchor === "#journal";
  const tool = selectedTool(anchor);
  const [receipt,report] = useState("");
  const dashboard = !tool;
  const emotion = anchor === "#emotion", rotation = anchor === "#rotation";
  const radar = anchor === "#radar";
  const scan = anchor === "#anomaly";
  const page = Object.prototype.hasOwnProperty.call(pages, anchor) ? anchor as keyof typeof pages : "home";

  useEffect(() => {
    function navigate() {
      openStock(null);
      report("");
      const next = currentAnchor();
      if (next !== anchor) void workspace("usage-view", {page:next.slice(1)}).catch(()=>{});
      setAnchor(next);
    }
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, [anchor]);

  useEffect(() => {
    if (page !== "home" || tool || anchor === "#overview") window.scrollTo(0, 0);
    else if (payload) document.getElementById(anchor.slice(1))?.scrollIntoView();
  }, [page, anchor, payload?.trade_date, tool]);

  useEffect(() => {
    if (!dashboard) {
      if (payload) {
        setQuery(previous => ({ ...previous, date: payload.trade_date || previous.date }));
        setPayload(null);
      }
      setError("");
      return;
    }
    if (payload) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 30000);
    let current = true;
    fetchHomeRelay(query, controller.signal).then(data => {
      if (current) setPayload(data);
    }).catch(exc => {
      if (current) setError(controller.signal.aborted ? "读取超时，请稍后重试。" :
        exc instanceof Error && exc.name === "Error" ? exc.message : "无法连接本地服务。");
    }).finally(() => window.clearTimeout(timeout));
    return () => { current = false; window.clearTimeout(timeout); controller.abort(); };
  }, [query, dashboard, payload]);

  function load(next: typeof initial) {
    report("");
    setError("");
    openStock(null);
    setPayload(null);
    setQuery(next);
  }
  const date = payload?.trade_date || query.date;
  const ready = payload?.status === "ready";
  const filtering = query.concept || query.industry || query.board_shape || query.min_lianban !== 2;
  const change = (values: Partial<Filters>) => load({ ...query, date, ...values });
  return <>
    <header><div className="bar">
      <a className="brand" href="#overview">
        <svg width="31" height="31" viewBox="0 0 32 32" aria-hidden="true">
          <rect width="32" height="32" rx="8" fill="#3275ec"/>
          <path d="M8 16v9m8-17v16m8-20v15" stroke="white" strokeWidth="1.5"/>
          <path d="M8 18v5m8-11v8m8-13v9" stroke="white" strokeWidth="4"/>
        </svg>A股短线复盘台
      </a>
      <WorkspaceNav anchor={anchor}/>
    </div><div className="market-strip">
      <nav aria-label="复盘导航" className="market-nav">
        <a href="#overview" aria-current={anchor === "#overview" ? "page" : undefined}>行情总览</a>
        <a href="#ladder" aria-current={anchor === "#ladder" ? "page" : undefined}>连板梯队</a>
        <a href="#feedback" aria-current={anchor === "#feedback" ? "page" : undefined}>接力反馈</a>
        <a href="#rotation" aria-current={rotation ? "page" : undefined}>题材轮动</a>
        <a href="#radar" aria-current={radar ? "page" : undefined}>龙头雷达</a>
        <a href="#anomaly" aria-current={scan ? "page" : undefined}>异动扫描</a>
        <a href="#space" aria-current={anchor === "#space" ? "page" : undefined}>异动空间</a>
        <a href="#emotion" aria-current={emotion ? "page" : undefined}>情绪周期</a>
        <a href="#journal" aria-current={journal ? "page" : undefined}>简报与笔记</a></nav>

    </div></header>
    <main id="overview">
      {tool ? <>
        <div className="toolbar"><h1>{tool.title}</h1><a className="accent" href="#overview">返回盘后总览</a></div>
        <Suspense fallback={<div className="notice">正在载入…</div>}><tool.Page selected={date} /></Suspense>
      </> : <>
      <section className="toolbar">
        <div><h1>{page === "home" ? "盘后总览" : pages[page]}</h1>
          {ready && <div className="snapshot muted">
            <span>交易日 {iso(date)}</span>
            <span>{payload.home.synced_at ? "同步于 " + payload.home.synced_at : "同步时间待核"}</span>
          </div>}
        </div>
        <div className="controls">
          <input type="date" aria-label="交易日期" value={iso(date)}
            onChange={e => load({ ...query, date: e.target.value.replace(/-/g, "") })} />
          <button onClick={() => load({ ...query, date: "" })}>最新交易日</button>
          <button className="primary" onClick={() => load({ ...query, date })}>刷新</button>
        </div>
      </section>
      {error && <div role="alert" className="notice">{error}<button onClick={() => load({ ...query })}>重试</button></div>}
      {!payload && !error && <div role="status" className="notice">正在读取行情快照…</div>}
      {payload?.status === "missing" && <div className="notice">{(radar || scan) && date
        ? "所选日期缺少盘后快照，" + (radar ? "雷达单独查询截至该日的波段存档。" : "异动扫描仅使用本地可核行情。")
        : "所选日期没有可核实的盘后快照，请切换交易日。"} <a className="accent" href="#sync">查看数据覆盖</a></div>}
      {ready && <MetricCards home={payload.home} />}
      {journal && ready && date && date === (query.date || date) &&
        <Suspense fallback={<div className="notice">载入简报与笔记…</div>}>
          <JournalPage key={date} date={date} edit={edits[date]} setEdits={setEdits} />
        </Suspense>}
      {emotion && date && (payload || error) && <Suspense fallback={<div className="notice">载入情绪周期…</div>}>
        <EmotionPage key={date} date={date} cycle={ready ? payload.cycle_observation : undefined} />
      </Suspense>}
      {rotation && ready && <Suspense fallback={<div className="notice">载入题材轮动…</div>}>
        <RotationPage key={date} date={date} open={openStock} />
      </Suspense>}
      {radar && date && (payload || error) && <Suspense fallback={<div className="notice">载入龙头雷达…</div>}>
        <RadarPage key={date} date={date} />
      </Suspense>}
      {scan && date && (payload || error) && <Suspense fallback={<div className="notice">载入异动扫描…</div>}>
        <AnomalyScanPage key={date} date={date} />
      </Suspense>}
      {page === "home" && ready && <>
        {receipt && <div className="notice" role="status">{receipt}</div>}
        <div className="primary-grid">
          <section className="panel" id="ladder">
            <div className="panel-head">
              <h2>连板梯队 <span className="tag">{payload.relay.ladder.length} 只</span></h2>
              <div className="controls">
                <select aria-label="最低连板" value={query.min_lianban} onChange={e => change({ min_lianban: +e.target.value, show_first_board: +e.target.value > 1 && query.show_first_board })}>
                  {[1,2,3,4,5].map(n => <option key={n} value={n}>{n} 板及以上</option>)}
                </select>
                <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? "收起" : filtering ? "已筛选" : "筛选"}</button>
              </div>
            </div>
            {expanded && <form className="filters" onSubmit={event => {
              event.preventDefault();
              const values = new FormData(event.currentTarget);
              change({ concept: String(values.get("concept")).trim(), industry: String(values.get("industry")).trim(),
                board_shape: String(values.get("board_shape")) });
            }}>
              <input aria-label="F10 概念" name="concept" defaultValue={query.concept} placeholder="F10 概念" />
              <input aria-label="行业" name="industry" defaultValue={query.industry} placeholder="行业" />
              <select aria-label="板型" name="board_shape" defaultValue={query.board_shape}><option value="">全部板型</option>
                {shapes.map(shape => <option key={shape}>{shape}</option>)}</select>
              <button className="primary">应用</button>
              <button type="button" onClick={() => load({ ...initial, date })}>重置</button>
            </form>}
            <RelayLadderTable open={openStock} rows={payload.relay.ladder} />
            <div className="ladder-foot">
              {query.min_lianban === 1 ? <span>已含首板</span> : <label><input type="checkbox" checked={query.show_first_board}
                onChange={e => change({ show_first_board: e.target.checked })} />展开首板</label>}
              <span className="muted">点股名看日 K · 概念与归因缺证留空</span>
            </div>
            {payload.filters.show_first_board && <RelayLadderTable open={openStock} firstBoard rows={payload.relay.first_board} />}
            <Suspense fallback={null}>
              <Correction date={date} key={date} saved={message=>{
                load({...query,date});report(message);
              }}/>
            </Suspense>
          </section>
          <ThemePanel rows={payload.theme_observation.rows} />
        </div>
        <RelayFeedback payload={payload} open={openStock} />
        <AnomalyPanel rows={payload.anomaly_space.rows} open={openStock} />
        <CycleObservationPanel observation={payload.cycle_observation} linkToHistory />
      </>}
      {ready && stock && <StockChartDialog stock={stock} date={date} onClose={() => openStock(null)}
        anomaly={payload.anomaly_space.rows.find(row => row.code === stock.code)} />}
      <footer>本地行情快照 · {page !== "home" ? <a className="accent" href="#overview">返回盘后总览</a> : "梯队筛选仅作用于连板和首板列表"}
        {ready && <a className="accent" target="_blank" rel="noopener noreferrer"
          href={`/?classic=1&trade-date=${date}`}>　兼容页 ↗</a>}
      </footer>
      </>}
    </main>
  </>;
}
