import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { fetchComparison, type Comparison, type Figures } from "../api/relayComparison";
import "./relayComparison.css";

const measures: [keyof Figures, string][] = [
  ["avg_pct", "均幅"], ["win_rate", "红盘率"], ["promo_rate", "晋级率"],
];
const sources = { snapshot: "前日涨停池", daily_bars: "前日日线", unknown: "来源待核" };
const count = (n: number | null) => n === null ? "待核" : n + " 家";
const format = (n: number | null, diff = false) =>
  n === null ? "待核" : (diff && n > 0 ? "+" : "") + n.toFixed(2) + (diff ? "" : "%");

function ComparisonBody({ value }: { value: Comparison }) {
  const { legacy, sample: s, delta } = value;
  const ready = s.status === "ready";
  return <div className="comparison-body">
    <div>
      <div className="comparison-period">
        {s.previous_date || "前一交易日待核"} → {value.trade_date} · {sources[s.source]}
      </div>
      <p>前日连板 <b>{count(s.raw_count)}</b>，其中可比 <b>{count(s.comparable)}</b></p>
      <p>当日停牌 {count(s.suspended)}　缺行情或待核 {count(s.missing)}</p>
      <p>全市场可核复牌 {count(s.resumed)}（单列）</p>
      <small>仅统计本地可核样本。缺行情不视为停牌，复牌不沿用停牌前板数。</small>
    </div>
    <div>
      <table aria-label="昨日连板统计口径对照">
        <thead><tr><th>样本</th><th>原口径<br/>{count(legacy.count)}</th>
          <th>共同样本<br/>{count(s.comparable)}</th><th>差值<br/>百分点</th></tr></thead>
        <tbody>{measures.map(([key, label]) => {
          const change = ready ? delta[key] : null;
          return <tr key={key}>
            <th scope="row">{label}</th><td>{format(legacy[key])}</td>
            <td>{format(ready ? s[key] : null)}</td>
            <td className={change === null || change === 0 ? "" : change > 0 ? "up" : "down"}>
              {format(change, true)}
            </td>
          </tr>;
        })}</tbody>
      </table>
      <small>{ready ? "三项共用可交易、涨幅与晋级状态都可核的样本。差值为共同样本减原口径。"
        : s.status === "empty" ? "暂无可比样本，结果待核。" : "交易日、样本或行情证据不足，结果待核。"}</small>
    </div>
  </div>;
}

export function RelayComparison({ date }: { date: string }) {
  const [data, setData] = useState<Comparison>();
  const [error, fail] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timer = window.setTimeout(() => controller.abort(), 15000);
    fail(false);
    fetchComparison(date, controller.signal)
      .then(value => { if (active) setData(value); })
      .catch(() => { if (active) fail(true); })
      .finally(() => window.clearTimeout(timer));
    return () => { active = false; controller.abort(); window.clearTimeout(timer); };
  }, [date, attempt]);

  return <section className="panel relay-comparison">
    <div className="panel-head"><ChartTitle chart="comparison" /><small>按前一市场交易日 · 不参与评分</small></div>
    {error ? <p role="alert">对照数据暂不可读 <button onClick={() => retry(n => n + 1)}>重试</button></p>
      : data?.trade_date === date ? <ComparisonBody value={data} /> : <p role="status">正在核对昨日连板样本…</p>}
  </section>;
}
