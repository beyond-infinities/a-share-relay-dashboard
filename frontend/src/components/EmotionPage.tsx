import { BoardCharts, ChartTitle } from "./ChartTitle";
import { RelayComparison } from "./RelayComparison";
import { ShortFeedback } from "./ShortFeedback";
import { useEffect, useState } from "react";
import { fetchEmotion } from "../api/client";
import type { CycleObservation, EmotionDay, EmotionPayload, MarketBreadth } from "../types";
import { CycleObservationPanel } from "./CycleObservationPanel";
import { DistributionChart, TrendCharts } from "./EmotionCharts";
import "./emotion.css";

const dayLabel = (day: string) => day.replace(/^(....)(..)(..)$/, "$1-$2-$3");
const pct = (value: number | null) => value == null ? "待核" : value + "%";
const tone = (value: number | null) => !value ? "" : value > 0 ? "up" : "down";

function BreadthPanel({ day }: { day: MarketBreadth }) {
  const counts = day.rebuilt_counts;
  return <section className="panel breadth-panel">
    <div className="panel-head"><ChartTitle chart="breadth" /><span className="tag">{dayLabel(day.trade_date)}</span></div>
    {day.status === "unavailable" ? <div className="empty">本地日线暂不可读</div> :
      day.status === "missing" ? <div className="empty">{counts && "仅有重建汇总，"}缺少所选日的日线明细。</div> : <>
        <p className="hint">日线 {day.row_count} 条 · 排除交易状态非 1 的记录 {day.excluded_status_count} 条、涨跌幅无效 {day.invalid_pct_count} 条</p>
        {day.status === "empty" ? <div className="empty">所选日没有可计算的日线样本。</div> : <>
          <div className="breadth-counts">
            <div>可计算样本<strong>{day.sample_count}</strong></div>
            <div>下跌<strong className="down">{day.declines}</strong></div>
            <div>记录为零<strong>{day.zeros}</strong></div>
            <div>上涨<strong className="up">{day.advances}</strong></div>
          </div>
          <DistributionChart day={day} />
          <p className="hint">横轴按涨跌幅从低到高排列，每点一只。覆盖范围待核，记录为零可能来自缺值补零。</p>
          <p className={day.summary_matches === false ? "hint amber" : "hint"}>
            {!counts || day.summary_matches == null ? "缺少同日可核重建汇总。" : day.summary_matches ?
              "涨跌家数与同日重建汇总一致。" :
              `重建汇总为上涨 ${counts[0]} 家、下跌 ${counts[1]} 家，与明细不一致。图表按日线明细展示。`}
          </p>
        </>}
      </>}
  </section>;
}

function DailyTable({ rows, date }: { rows: EmotionDay[]; date: string }) {
  return <section className="panel emotion-table">
    <div className="panel-head"><ChartTitle chart="history" /><small>按日期倒序</small></div>
    <div className="table-wrap"><table>
      <thead><tr>{["日期", "情绪分", "评分阶段", "最高板", "涨停", "连板", "跌停", "炸板率",
        "昨连板均幅", "昨连板样本", "1 进 2", "2 进 3", "上证涨幅"].map(title => <th key={title}>{title}</th>)}</tr></thead>
      <tbody>{[...rows].reverse().map(row => <tr key={row.trade_date} aria-current={row.trade_date === date ? "date" : undefined}>
        <td>{dayLabel(row.trade_date)}</td><td><strong>{row.emotion_score ?? "待核"}</strong></td>
        <td>{row.emotion_phase || "待核"}</td>
        <td>{row.max_height ?? "待核"}</td><td>{row.zt_count ?? "待核"}</td>
        <td>{row.lianban_count ?? "待核"}</td><td>{row.dt_count ?? "待核"}</td><td>{pct(row.zb_rate)}</td>
        <td className={tone(row.prev_lb_avg_pct)}>{pct(row.prev_lb_avg_pct)}</td>
        <td>{row.prev_lb_sample_status === "ready" ? "有效" : row.prev_lb_sample_status === "missing" ? "缺样本" : "待核"}</td>
        <td>{pct(row.promo_1_to_2_rate)}</td><td>{pct(row.promo_2_to_3_rate)}</td>
        <td className={tone(row.sh_index_pct)}>{pct(row.sh_index_pct)}</td>
      </tr>)}</tbody>
    </table></div>
  </section>;
}

function History({ history, date }: { history: EmotionPayload["history"]; date: string }) {
  const { rows, status } = history;
  if (!rows.length) return <div className="panel empty">{status === "unavailable" ?
    "盘后汇总暂不可读" : "暂无可展示的情绪历史汇总"}</div>;
  return <>
    <div data-zoom-panel className="trend-panel">
      <div className="history-heading">
        <ChartTitle chart="trend"><span className="tag">最近入库 {rows.length} 日</span></ChartTitle>
        <span>{dayLabel(rows[0].trade_date)} 至 {dayLabel(rows[rows.length - 1].trade_date)}</span>
        {!rows.some(row => row.trade_date === date) && <span className="amber">所选日未包含在这段历史中</span>}
      </div>
      <TrendCharts rows={rows} />
    </div>
    <details className="panel score-guide"><summary>情绪评分公式与阶段</summary>
      <p>空间高度占 25%（8 板满分），昨连板溢价占 25%（−4% 至 +6%），涨跌停净广度占 20%（涨停数减去 1.5 倍跌停数），
        接力晋级率占 15%（60% 满分），封板稳定性占 15%（炸板率越高，得分越低）。</p>
      <p>低于 22 分为冰点期，从 22、40、60、78 分起依次为弱修复 / 试错期、震荡分歧期、主升发酵期、高潮过热期。
        评分阶段沿用盘后汇总，双层周期观察单独核对持续性和反证。</p>
    </details>
  </>;
}

export default function EmotionPage({ date, cycle, summary }: { summary: React.ReactNode; date: string; cycle?: CycleObservation }) {
  const [data, setData] = useState<EmotionPayload>();
  const [error, setError] = useState("");
  const [attempt, retry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let current = true;
    const timer = window.setTimeout(() => controller.abort(), 15000);
    setError("");
    fetchEmotion(date, controller.signal).then(result => {
      if (current) setData(result);
    }).catch(() => {
      if (current) setError(controller.signal.aborted ? "情绪数据读取超时" : "无法核对所选日期的情绪数据");
    }).finally(() => window.clearTimeout(timer));
    return () => { current = false; window.clearTimeout(timer); controller.abort(); };
  }, [date, attempt]);

  const selected = data?.trade_date === date ? data : undefined;
  return <BoardCharts board="emotion" slots={{
    summary,
    trend: selected && <History history={selected.history} date={date} />,
    breadth: selected ? <BreadthPanel day={selected.breadth} /> :
      error ? <div className="panel notice" role="alert">{error}<button onClick={() => retry(n => n + 1)}>重试</button></div> :
      <div className="panel notice" role="status">正在读取市场广度和情绪趋势…</div>,
    cycle: cycle && <CycleObservationPanel observation={cycle} />,
    comparison: <RelayComparison key={date} date={date} />,
    profit: <ShortFeedback date={date} />,
    history: selected && selected.history.rows.length > 0 && <DailyTable rows={selected.history.rows} date={date} />,
  }} />;
}
