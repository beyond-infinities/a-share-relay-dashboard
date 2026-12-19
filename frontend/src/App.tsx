import { useEffect, useState } from "react";
import { fetchHomeRelay } from "./api/client";
import { ActivityStageChart } from "./components/ActivityStageChart";
import { CycleObservationPanel } from "./components/CycleObservationPanel";
import { DeviationSpaceChart } from "./components/DeviationSpaceChart";
import { MetricCards } from "./components/MetricCards";
import { RelayLadderTable } from "./components/RelayLadderTable";
import type { HomeRelayPayload, Filters } from "./types";
import "./styles.css";

const initial: Filters & { date: string } = { date: "", min_lianban: 2, concept: "", industry: "", board_shape: "", show_first_board: false };

export default function App() {
  const [filters, setFilters] = useState(initial);
  const [payload, setPayload] = useState<HomeRelayPayload | null>(null);
  const [error, setError] = useState("");
  const load = async () => { try { setError(""); const next = await fetchHomeRelay(filters); setPayload(next); if (!filters.date && next.trade_date) setFilters((current) => current.date ? current : { ...current, date: next.trade_date }); } catch (exc) { setError(exc instanceof Error ? exc.message : "读取失败"); } };
  useEffect(() => { void load(); }, []);
  const update = (key: keyof typeof filters, value: string | boolean | number) => setFilters((current) => ({ ...current, [key]: value }));
  const themes = payload?.theme_observation?.rows ?? [];
  const anomalyRows = payload?.anomaly_space?.rows ?? [];
  return <main className="shell">
    <header className="hero"><div><p className="eyebrow">D16 · 独立前端</p><h1>A股短线复盘台</h1><p className="subtle">前后端分离的只读观察层，保留证据边界和缺项状态。</p></div><span className="readonly">LOCAL API · READ ONLY</span></header>
    <section className="filters"><label>日期<input value={filters.date} onChange={(event) => update("date", event.target.value)} placeholder="YYYYMMDD" /></label><label>最低连板<select value={filters.min_lianban} onChange={(event) => update("min_lianban", Number(event.target.value))}><option value={1}>1 板</option><option value={2}>2 板</option><option value={3}>3 板</option><option value={4}>4 板</option></select></label><label>概念<input value={filters.concept} onChange={(event) => update("concept", event.target.value)} /></label><label>行业<input value={filters.industry} onChange={(event) => update("industry", event.target.value)} /></label><label>板型<input value={filters.board_shape} onChange={(event) => update("board_shape", event.target.value)} placeholder="主板 / 创业板" /></label><label className="check-control"><input type="checkbox" checked={filters.show_first_board} onChange={(event) => update("show_first_board", event.target.checked)} />展开首板</label><button onClick={() => void load()}>刷新只读快照</button></section>
    {error && <div className="notice warn">{error}</div>}
    {payload?.status === "missing" && <div className="notice warn">当前日期没有可核实快照，保留页面外壳。{payload.reason}</div>}
    {payload?.status === "ready" && <><MetricCards home={payload.home} /><section className="panel"><div className="panel-head"><div><p className="eyebrow">Theme observation</p><h2>题材活跃度与波段阶段</h2></div><span className="subtle">资金字段缺失时显示待核</span></div><div className="theme-layout"><ActivityStageChart rows={themes} /><div className="theme-list">{themes.map((row) => <article className="theme-row" key={row.concept_code}><div><strong>{row.concept_name}</strong><span>{row.stage}</span></div><div className="theme-stats">{row.activity.zt_count} 涨停 · {row.activity.lianban_count} 连板</div><div className={row.divergence ? "divergence" : "pending"}>{row.funds.direction === "待核" ? "资金待核" : row.funds.direction === "outflow" ? "净流出，保留活跃并提示分歧" : "资金证据已提供"}</div></article>)}</div></div></section><CycleObservationPanel observation={payload.cycle_observation} /><section className="panel"><div className="panel-head"><div><p className="eyebrow">D16c</p><h2>高标异动空间观察</h2></div><span className="subtle">日线最高价代理，分时缺证待核</span></div><DeviationSpaceChart rows={anomalyRows} /><div className="theme-list">{anomalyRows.map((row) => <article className="theme-row" key={row.code}><div><strong>{row.code} {row.name}</strong><span>{row.lianban_count} 板</span></div><div className="theme-stats">10日 {row.raw_deviation_10d_pct ?? "待核"}% · 30日 {row.raw_deviation_30d_pct ?? "待核"}%</div><div className={row.status === "ready" && (row.triggered_10d || row.triggered_30d) ? "divergence" : "pending"}>T+1测算线距收盘 {row.trigger_line_headroom_pct ?? "待核"}% · 收盘回落 {row.pullback.close_pct ?? "待核"}% · 盘中回落 {row.pullback.intraday_pct ?? "待核"}%</div></article>)}</div></section><section className="panel"><div className="panel-head"><h2>连板梯队</h2><span className="subtle">F10 概念与当日归因并列展示</span></div><RelayLadderTable rows={payload.relay.ladder} />{payload.filters.show_first_board && <><div className="panel-head first-board-head"><h2>首板</h2></div><RelayLadderTable rows={payload.relay.first_board} /></>}</section></>}
    <footer className="subtle">接口版本 v1 · 不自动筛除关联股 · 不据此触发交易</footer>
  </main>;
}
