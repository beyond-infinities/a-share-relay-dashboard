import { ChartTitle } from "./ChartTitle";
import { useCallback, useEffect, useMemo, useState } from "react";
import { fetchRadar, fetchRadarDay } from "../api/client";
import { fixed } from "../format";
import type { OpenStock, RadarCatalog, RadarDay, Stock, Wave } from "../types";
import { StockButton } from "./RelayLadderTable";
import { StockChartDialog } from "./StockChartDialog";
import { RadarCharts } from "./RadarCharts";
import "./radar.css";

const iso = (date: string) => date.slice(0, 4) + "-" + date.slice(4, 6) + "-" + date.slice(6);
const phases: Record<string, string> = {
  LAUNCH: "启动", SUSTAINED: "持续", DIVERGENCE: "分歧", ENDED: "结束",
};

function useRadarResource<T>(request: (signal: AbortSignal) => Promise<T>, label: string) {
  const [result, setResult] = useState<T>();
  const [failed, setFailed] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    setResult(undefined);
    setFailed(false);
    request(controller.signal).then(data => {
      if (active) setResult(data);
    }).catch(() => { if (active) setFailed(true); }).finally(() => window.clearTimeout(timeout));
    return () => { active = false; window.clearTimeout(timeout); controller.abort(); };
  }, [request, attempt]);
  const notice = failed ? <div className="notice" role="alert">{label}暂不可读
    <button onClick={() => retry(n => n + 1)}>重试</button></div> :
    <div className="notice" role="status">正在读取{label}…</div>;
  return { result: failed ? undefined : result, notice };
}

function Scorecard({ data, open }: { data: RadarDay; open: OpenStock }) {
  const [full, expand] = useState(false);
  const { rows } = data;
  return <section className="panel radar-scores">
    <div className="panel-head"><ChartTitle chart="leaders" />
      <span className="muted">{new Set(rows.map(r => r.concept_name)).size} 个题材 · {new Set(rows.map(r => r.code)).size} 只股票 · {rows.length} 条记录</span>
      <label><input type="checkbox" checked={full} onChange={e => expand(e.target.checked)} />展开全部概念</label>
    </div>
    <div className="table-wrap"><table aria-label="按题材保留的龙头候选">
      <thead><tr>{["股票", "所属主线", "总分", "日线 / 60", "5 分钟 / 40", "涨幅排名", "启动以来", "连板",
        "拉起排名", "站稳均价", "均价线上占比", "辨识度证据", "当前概念"].map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{rows.map(r => <tr key={r.wave_id + r.code}>
        <td><StockButton stock={r} open={open} /></td>
        <td>{r.concept_name}{r.is_divergence_day === 1 && <small className="amber">分歧日</small>}</td>
        <td><strong className="accent">{fixed(r.total_dragon_score, "", 1)}</strong></td>
        <td>{fixed(r.daily_initiative_score, "", 1)}</td><td>{fixed(r.intraday_5m_score, "", 1)}</td>
        <td>{r.gain_rank_in_theme}</td>
        <td className={!r.cum_ret_since_launch ? "" : r.cum_ret_since_launch > 0 ? "up" : "down"}>
          {fixed(r.cum_ret_since_launch, "%")}</td>
        <td>{r.lianban_count}</td><td>{r.first_mover_rank ?? "—"}</td>
        <td>{r.close_above_vwap == null ? "待核" : r.close_above_vwap ? "是" : "否"}</td>
        <td>{r.above_vwap_ratio == null ? "待核" : fixed(r.above_vwap_ratio * 100, "%", 1)}</td>
        <td className="label-cell">{r.evidence_tags || "—"}</td>
        <td className="label-cell">{(full ? r.concept_tags : r.concept_tags.slice(0, 5)).join("、") || "—"}
          {!full && r.concept_tags.length > 5 && <b className="accent"> +{r.concept_tags.length - 5}</b>}</td>
      </tr>)}</tbody>
    </table></div>
    <p className="hint bottom">按主线分别列出同一只股票。分时评分缺失时，原总分只含日线分。点股名看截至 {iso(data.day)} 的日 K。</p>
  </section>;
}

function Evidence({ date, day, selection }: { date: string; day: string; selection: string }) {
  const [stock, open] = useState<Stock | null>(null);
  // Refiltering the catalog need not fetch the same selection again.
  const ids = useMemo<string[]>(() => JSON.parse(selection), [selection]);
  const request = useCallback((signal: AbortSignal) => fetchRadarDay(date, day, ids, signal), [date, day, ids]);
  const { result, notice } = useRadarResource(request, "候选证据");
  if (!result) return notice;
  if (!result.rows.length) return <div className="panel empty">所选日暂无匹配记录，请刷新核对波段。</div>;
  return <>
    <Scorecard data={result} open={open} />
    <RadarCharts data={result} open={open} />
    {stock && <StockChartDialog stock={stock} date={day} onClose={() => open(null)} />}
  </>;
}

function WaveTable({ waves, ids, change }: { waves: Wave[]; ids: string[]; change: (ids: string[]) => void }) {
  return <div className="table-wrap"><table aria-label="主线波段榜">
    <thead><tr><th><label><input type="checkbox" aria-label="全选当前波段"
      checked={ids.length === waves.length} onChange={e => change(e.target.checked ? waves.map(w => w.wave_id) : [])} />
      主线题材</label></th>
      {["状态", "启动日", "最新 / 结束日", "持续天数", "3 日确认", "20 + 10 共振", "启动分",
        "峰值涨停", "最高连板", "分歧日数"].map(label => <th key={label}>{label}</th>)}</tr></thead>
    <tbody>{waves.map(w => {
      const selected = ids.includes(w.wave_id);
      return <tr key={w.wave_id} className={selected ? "chosen" : undefined}>
        <td><label><input type="checkbox" checked={selected} aria-label={w.concept_name + " " + w.launch_date}
          onChange={() => change(selected ? ids.filter(id => id !== w.wave_id) : [...ids, w.wave_id])} />
          {w.concept_name}</label></td>
        <td><span className={"wave-phase " + w.status}>{phases[w.status] ?? "待核"}</span></td>
        <td>{iso(w.launch_date)}</td><td>{iso(w.end_date)}</td><td>{w.duration_days}</td>
        <td>{w.sustained_3d === 1 ? "已确认" : "观察"}</td>
        <td>{w.has_launch_resonance === 1 ? <span className="amber">共振</span> : "—"}</td>
        <td>{fixed(w.launch_score, "", 1)}</td><td>{w.peak_zt_count}</td>
        <td>{w.peak_max_height} 板</td><td>{w.divergence_count ?? "待核"}</td>
      </tr>;
    })}</tbody>
  </table></div>;
}

function Catalog({ data }: { data: RadarCatalog }) {
  const [confirmed, setConfirmed] = useState(true);
  const [resonance, setResonance] = useState(false);
  const [limit, setLimit] = useState(40);
  const [picked, pick] = useState<string[]>();
  const [preferred, prefer] = useState("");
  // Preserve the original order of operations: confirmation, most recent N, then resonance.
  const waves = useMemo(() => data.waves.filter(w => !confirmed || w.sustained_3d === 1).slice(0, limit)
    .filter(w => !resonance || w.has_launch_resonance === 1), [data, confirmed, resonance, limit]);
  const selected = useMemo(() => {
    const keep = waves.filter(w => picked?.includes(w.wave_id));
    return keep.length || picked?.length === 0 ? keep : waves.slice(0, 1);
  }, [waves, picked]);
  const ids = selected.map(w => w.wave_id);
  const selection = JSON.stringify(ids);
  const days = new Map<string, boolean>();
  selected.forEach(w => w.days.forEach(([date, divergence]) => days.set(date, divergence || !!days.get(date))));
  const dates = [...days.keys()].sort().reverse();
  const day = days.has(preferred) ? preferred : dates[0];
  return <>
    <section className="panel radar-waves">
      <div className="panel-head"><ChartTitle chart="waves"><span className="tag">{waves.length} 个波段</span></ChartTitle>
        <div className="controls">
          <label><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />仅看 3 日确认</label>
          <label><input type="checkbox" checked={resonance} onChange={e => setResonance(e.target.checked)} />仅看启动共振</label>
          <select aria-label="展示最近波段数" value={limit} onChange={e => setLimit(Number(e.target.value))}>
            {Array.from({ length: 12 }, (_, i) => (i + 1) * 10).map(n => <option key={n} value={n}>最近 {n} 个</option>)}
          </select>
        </div>
      </div>
      <p className="hint">可查波段截至 <strong>{iso(data.waves[0].end_date)}</strong>。仅列出最新或结束日不晚于交易日的记录，波段状态与峰值按存档回顾。</p>
      {waves.length ? <WaveTable waves={waves} ids={ids} change={pick} /> :
        <div className="empty">当前筛选无匹配波段，请放宽条件。</div>}
      {!!waves.length && <div className="radar-selection">
        <span>已选 <b>{ids.length}</b> 个波段</span>
        <button onClick={() => pick(ids.length === waves.length ? [] : waves.map(w => w.wave_id))}>
          {ids.length === waves.length ? "清空选择" : "全部题材龙头"}</button>
        {day && <label>候选日<select value={day} aria-label="候选日" onChange={e => prefer(e.target.value)}>
          {dates.map(d => <option key={d} value={d}>{iso(d)}{days.get(d) ? " · 分歧日" : " · 发酵 / 延续"}</option>)}
        </select></label>}
      </div>}
    </section>
    {!!waves.length && (!ids.length ? <div className="panel empty">请勾选一个或多个主线波段。</div> :
      !data.dates_available ? <div className="panel empty">波段可查，候选日期暂不可读。</div> :
      !day ? <div className="panel empty">选中的波段暂无候选记录。原引擎从第 2 天开始计算。</div> :
      <Evidence key={selection + day} selection={selection} day={day} date={data.trade_date} />)}
  </>;
}

export default function RadarPage({ date }: { date: string }) {
  const request = useCallback((signal: AbortSignal) => fetchRadar(date, signal), [date]);
  const { result, notice } = useRadarResource(request, "主线波段");
  if (!result) return notice;
  if (!result.waves.length) return <div className="panel empty">截至 {iso(date)} 暂无可核对的波段存档。<a className="accent" href="#sync">检查波段重算进度</a></div>;
  return <Catalog data={result} />;
}
