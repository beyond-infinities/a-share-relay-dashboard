import { lazy, Suspense, useEffect, useState } from "react";
import { initial, useMarketSnapshot } from "./components/useMarketSnapshot";
import { MarketToolbar, MarketNotices, useUnsavedWarning } from "./components/MarketToolbar";
import type { NoteEdits } from "./components/JournalPage";
import { AnomalyPanel } from "./components/AnomalyPanel";
import { CycleObservationPanel } from "./components/CycleObservationPanel";
import { PositionReview } from "./components/PositionReview";
import { MetricCards } from "./components/MetricCards";
import { RelayLadderTable } from "./components/RelayLadderTable";
import { PromotionPanel, RiskPanel } from "./components/RelayFeedback";
import { RelayComparison } from "./components/RelayComparison";
import { StockChartDialog } from "./components/StockChartDialog";
import { ThemePanel } from "./components/ThemePanel";
import type { Filters, Stock } from "./types";
import { workspace } from "./api/workspace";
import { selectedTool } from "./components/WorkspaceNav";
import { PageFrame } from "./components/PageFrame";
import { BoardCharts, ChartTitle } from "./components/ChartTitle";
import { routeFor, usagePage } from "./components/catalog";
import "./styles.css";
import "./components/workspace.css";

const EmotionPage = lazy(() => import("./components/EmotionPage"));
const RotationPage = lazy(() => import("./components/RotationPage"));
const RadarPage = lazy(() => import("./components/RadarPage"));
const AnomalyScanPage = lazy(() => import("./components/AnomalyScanPage"));
const JournalPage = lazy(() => import("./components/JournalPage"));
const Correction = lazy(() => import("./components/Correction"));
const currentAnchor = () => window.location.hash || "#overview";
const canNavigate = () => window.dispatchEvent(new Event("relay-before-navigate",{cancelable:true}));
const shapes = ["一字板", "T字板", "早盘秒板", "烂板回封", "分歧回封", "尾盘偷袭", "换手封板"];
export default function App() {
  const [stock, openStock] = useState<Stock | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [anchor, setAnchor] = useState(currentAnchor);
  const [edits, setEdits] = useState<NoteEdits>({});
  const [lookup, showLookup] = useState(false);
  const [receipt,report] = useState("");
  const route = routeFor(anchor);
  const page = route.board;
  const tool = selectedTool("#" + page);
  const journal = page === "journal", emotion = page === "emotion";
  const rotation = page === "rotation", radar = page === "radar", scan = page === "anomaly";
  const overview = page === "overview";
  const { query, date, payload, error, reload } = useMarketSnapshot(
    tool ? "off" : overview || emotion ? "full" : "compact");
  const pending = Object.keys(edits).filter(day => edits[day]);
  useUnsavedWarning(pending.length > 0);

  useEffect(() => {
    function navigate() {
      const next = currentAnchor();
      const switching = routeFor(next).board !== page;
      if (switching && !canNavigate()) {
        window.history.replaceState(window.history.state,"",anchor);
        return;
      }
      if (switching) {
        openStock(null);
        showLookup(false);
        report("");
      }
      const usage = usagePage(anchor, next);
      if (usage) void workspace("usage-view", {page: usage}).catch(()=>{});
      setAnchor(next);
    }
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, [anchor, page]);

  function load(next: typeof initial, savedMessage="") {
    if (!savedMessage && !canNavigate()) return false;
    report(savedMessage);
    openStock(null);
    reload(next);
    return true;
  }
  const ready = payload?.status === "ready";
  const filtering = query.concept || query.industry || query.board_shape || query.min_lianban !== 2;
  const change = (values: Partial<Filters>) => load({ ...query, date, ...values });
  const summary = ready && <MetricCards home={payload.home} />;
  const market = {date, snapshot: payload, lookup, select: (value: string) => load({ ...query, date: value })};
  return <PageFrame route={route} anchor={anchor} date={date} toolbar={!tool &&
    <MarketToolbar {...market} showLookup={showLookup} />}>
    {tool ? <Suspense fallback={<div className="notice">正在载入…</div>}>
      <tool.Page selected={date} />
    </Suspense> : <>
      <MarketNotices {...market} open={openStock} pending={pending} />
      {error && <div role="alert" className="notice">{error}<button onClick={() => load({ ...query, date })}>重试</button></div>}
      {!payload && !error && <div role="status" className="notice">正在读取行情快照…</div>}
      {payload?.status === "missing" && <div className="notice">{(radar || scan) && date
        ? "所选日期缺少盘后快照，" + (radar ? "雷达单独查询截至该日的波段存档。" : "异动扫描仅使用本地可核行情。")
        : "所选日期没有可核实的盘后快照，请切换交易日。"} <a className="accent" href="#sync">查看数据覆盖</a></div>}
      {journal && ready && date && date === (query.date || date) &&
        <Suspense fallback={<div className="notice">载入简报与笔记…</div>}>
          <JournalPage key={date} date={date} edit={edits[date]} setEdits={setEdits} />
        </Suspense>}
      {emotion && date && (payload || error) && <Suspense fallback={<div className="notice">载入情绪周期…</div>}>
        <EmotionPage key={date} summary={summary} date={date} cycle={ready && "relay" in payload ? payload.cycle_observation : undefined} />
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
      {overview && ready && "relay" in payload && <>
        {receipt && <div className="notice" role="status">{receipt}</div>}
        <BoardCharts board="overview" slots={{
          summary,
          promotion: <PromotionPanel payload={payload} open={openStock} />,
          themes: <ThemePanel rows={payload.theme_observation.rows} />,
          ladder: <section className="panel" id="ladder">
            <div className="panel-head">
              <ChartTitle chart="ladder"><span className="tag">{payload.relay.ladder.length} 只</span></ChartTitle>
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
                load({...query,date},message);
              }}/>
            </Suspense>
          </section>,
          comparison: <RelayComparison key={date} date={date} />,
          risk: <RiskPanel payload={payload} open={openStock} />,
          space: <AnomalyPanel rows={payload.anomaly_space.rows} open={openStock} />,
          cycle: <CycleObservationPanel observation={payload.cycle_observation} linkToHistory />,
          position: <PositionReview date={date} summary />,
        }} />
      </>}
      {date && stock && <StockChartDialog stock={stock} date={date} onClose={() => openStock(null)}
        anomaly={ready && overview && "relay" in payload ? payload.anomaly_space.rows.find(row => row.code === stock.code) : undefined} />}
      <footer>本地行情快照 · {!overview ? <a className="accent" href="#overview">返回盘后总览</a> : "梯队筛选仅作用于连板和首板列表"}
        {ready && <a className="accent" target="_blank" rel="noopener noreferrer"
          href={`/?classic=1&trade-date=${date}`}>　兼容页 ↗</a>}
      </footer>
    </>}
  </PageFrame>;
}
