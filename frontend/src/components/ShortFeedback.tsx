import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { fetchShortFeedback, type Feedback, type Group } from "../api/shortFeedback";
import "./shortFeedback.css";

const groups = [["sealed", "首板封住"], ["broken", "首板炸板"], ["relay", "昨日连板"]] as const;
const fields = [["opening", "今开 vs 板价"], ["tail", "今开 P10"], ["gap", "前收至今开"], ["intraday", "开盘至收盘"],
  ["closing", "今收 vs 板价"], ["revisited", "盘中回到板价"], ["recovered", "收盘站上或持平"]] as const;

function Measure({ value, rate }: { value: number | null; rate: boolean }) {
  if (value === null) return <span className="muted">待核</span>;
  return <b className={rate || value === 0 ? "" : value > 0 ? "up" : "down"}>
    {!rate && value > 0 && "+"}{value.toFixed(2)}%
  </b>;
}

function Cohort({ title, row }: { title: string; row: Group }) {
  return <article><h3>{title}<small>可比 {row.comparable} / {row.total ?? "待核"}</small></h3>
    <dl>{fields.map(([key, label]) => <div key={key}><dt>{label}</dt>
      <dd><Measure value={row[key]} rate={key === "revisited" || key === "recovered"} /></dd></div>)}</dl>
    <small>停牌 {row.suspended} · 缺行情或口径不符 {row.missing}</small>
    {row.locked_down !== null && row.locked_down > 0 && <p>今日一字跌停 {row.locked_down} 只，可能无法退出。</p>}
    {row.failed !== null && <p>断板 {row.failed} 只 · 跌停占比 <Measure value={row.limit_down} rate /></p>}
  </article>;
}

export function ShortFeedback({ date }: { date: string }) {
  const [result, set] = useState<Feedback>();
  const [error, fail] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timer = window.setTimeout(() => controller.abort(), 15000);
    fail(false);
    fetchShortFeedback(date, controller.signal)
      .then(data => { if (active) set(data); })
      .catch(() => { if (active) fail(true); })
      .finally(() => window.clearTimeout(timer));
    return () => { active = false; controller.abort(); window.clearTimeout(timer); };
  }, [date, attempt]);
  const data = result?.trade_date === date ? result : undefined;
  return <section className="panel short-feedback" aria-label="接力盈亏反馈">
    <div className="panel-head"><ChartTitle chart="profit" />
      <small>{data?.previous_date ?? "前日待核"} → {date} · 历史日线</small></div>
    {error ? <p role="alert">反馈暂不可读 <button onClick={() => retry(n => n + 1)}>重试</button></p> :
      !data ? <p role="status">正在核对前一交易日样本…</p> : !data.previous_date ?
        <p>缺连续市场日线，暂无法核对接力反馈。</p> : <>
        <div className="feedback-grid">{groups.map(([key, title]) =>
          <Cohort key={key} title={title} row={data.groups[key]!} />)}</div>
        <p>今开、今收相对昨日板价，价差取中位数。P10 是今开价差的第 10 百分位，反映较差一端。
          炸板含昨日回落，价格触及不代表实际能成交。</p>
        <small>首板仅看可核的普通主板非 ST 尝试，另列昨日一字 {data.excluded?.locked}、复牌触板 {data.excluded?.resumed}、
          历史或限价待核 {data.excluded?.unverified}。连板组含 ST。以上不参与原评分。</small>
      </>}
  </section>;
}
