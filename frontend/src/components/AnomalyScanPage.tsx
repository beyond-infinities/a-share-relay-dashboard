import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { fetchAnomalyScan } from "../api/client";
import { fixed } from "../format";
import type { OpenStock, ScanPayload, ScanRow, ScanStep, Stock } from "../types";
import Chart from "./Chart";
import { Labels, StockButton } from "./RelayLadderTable";
import { StockChartDialog } from "./StockChartDialog";
import "./anomaly-scan.css";

const iso = (d: string) => d.slice(0, 4) + "-" + d.slice(4, 6) + "-" + d.slice(6);
const pct = (v: number) => (v > 0 ? "+" : "") + fixed(v, "%");
const tone = (step: ScanStep, limit: number) => step.pct <= 0 ? "up" : step.pct < limit ? "amber" : "down";

function Coverage({ data }: { data: ScanPayload }) {
  const c = data.coverage;
  if (!c) return null;
  const notes = [];
  if (c.changed) notes.push("扫描期间行情有更新，请刷新核对");
  if (c.pool_status === "missing") notes.push("所选日暂无涨停池记录");
  if (c.pool_status === "unavailable") notes.push("盘后股池读取不全，涨停筛选及补充行情待核");
  if (c.daily_date !== data.trade_date) notes.push("日线未覆盖所选日");
  if (c.window_days < 31) notes.push(`近 31 日仅有 ${c.window_days} 个日线日期`);
  if (c.missing_daily_dates.length) notes.push("日线缺 " + c.missing_daily_dates.map(iso).join("、"));
  if (c.missing_indices.length) notes.push("所选日缺 " + c.missing_indices.join("、"));
  if (c.incomplete_indices.length) notes.push("窗口内缺 " + c.incomplete_indices.join("、"));
  const earlier = data.rows.filter(r => r.data_date < data.trade_date).length;
  if (earlier) notes.push(earlier + " 只候选数据日早于所选日");
  const partial = data.rows.filter(r => r.observations < 31).length;
  if (partial) notes.push(partial + " 只候选不足 31 个有效收盘");
  return <div className="scan-coverage">
    <span>日线截至 {iso(c.daily_date)}</span>
    <span>候选前复权缓存 {c.qfq_date ? iso(c.qfq_date) : "暂无"}</span>
    {!!c.blended_dates.length && <span>叠加盘后行情 {c.blended_dates.map(iso).join("、")}</span>}
    {!!notes.length && <p className="amber">{notes.join(" · ")}。仅展示可计算样本。</p>}
  </div>;
}

function status(r: ScanRow) {
  if (r.triggered_10d && r.triggered_30d) return "双线已达";
  if (r.triggered_10d) return "已达 10 日线";
  if (r.triggered_30d) return "已达 30 日线";
  return r.zt_tomorrow_triggers ? "T+1 涨停触线" : "临近测算线";
}

function Detail({ row, open }: { row: ScanRow; open: OpenStock }) {
  const option = {
    grid: { top: 30, bottom: 34, left: 60, right: 20 },
    xAxis: { type: "category", data: row.steps.map((_, i) => "T+" + (i + 1)),
      axisTick: { show: false }, axisLine: { lineStyle: { color: "#adbbd0" } } },
    yAxis: { type: "value", splitNumber: 4, axisLabel: { formatter: "{value}%" },
      splitLine: { lineStyle: {color: "#eaf0f7"} } },
    series: [
      { type: "bar", name: "空间 (%)", barMaxWidth: 42,
        label: { show: true, position: "top", formatter: (p: {value: number}) => pct(p.value) },
        data: row.steps.map(s => ({value: s.pct, itemStyle: {
          color: s.pct <= 0 ? "#d94c49" : s.pct < row.limit_pct ? "#e29b33" : "#199a79" }})) },
      { type: "line", name: "单日涨停幅度 (%)", data: row.steps.map(() => row.limit_pct), showSymbol: false,
        lineStyle: { color: "#238ec7", type: "dashed", width: 1.6 }, itemStyle: { color: "#238ec7" } },
    ],
  };
  return <div className="scan-detail">
    <div>
      <div className="scan-legend"><span>单日涨停幅度 {fixed(row.limit_pct, "%")}</span>
        <button className="stock-link" onClick={() => open(row)}>查看日 K ↗</button></div>
      <Chart label={row.name + " 未来五日剩余空间"} option={option} />
    </div>
    <div className="table-wrap"><table aria-label="单股五日测算">
      <thead><tr><th>交易日</th><th>比值</th><th>剩余空间</th><th>测算价</th><th>约束</th></tr></thead>
      <tbody>{row.steps.map((s, i) => <tr key={i}><td>T+{i+1}</td>
        <td>{fixed(s.ratio, "", 3)}</td><td className={tone(s, row.limit_pct)}>{pct(s.pct)}</td>
        <td>¥{fixed(s.price)}</td><td>{s.rule}</td></tr>)}</tbody>
    </table></div>
  </div>;
}

function Results({ data, onlyPool }: { data: ScanPayload; onlyPool: boolean }) {
  const [selected, select] = useState("");
  const [stock, open] = useState<Stock | null>(null);
  const rows = onlyPool ? data.rows.filter(r => r.in_pool) : data.rows;
  const current = rows.find(r => r.code === selected) ?? rows[0];
  if (!current) {
    const message = onlyPool && data.coverage?.pool_status !== "ready" ? "所选日涨停池缺失或不可读，请取消筛选查看其他样本。" :
      onlyPool && data.rows.length ? `当前 ${data.rows.length} 只候选均不在所选日涨停池内。取消筛选可查看全部候选。` :
      "当前可计算样本中暂未发现达到入池阈值的股票。";
    return <div className="panel empty">{message}</div>;
  }
  return <>
    <section className="panel scan-table">
      <div className="panel-head"><ChartTitle chart="candidates"><span className="tag">{rows.length} 只</span></ChartTitle>
        <small>按实际数据日测算 · 比值 / 剩余空间 · 点股名看日 K</small></div>
      <div className="table-wrap"><table aria-label="异动候选">
        <thead><tr>{["股票", "状态 / 数据日", "前复权价", "10 日偏离", "30 日偏离",
          "T+1", "T+2", "T+3", "T+4", "T+5", "基准", "行业", "概念标签"].map(t => <th key={t}>{t}</th>)}</tr></thead>
        <tbody>{rows.map(r => <tr key={r.code} className={r === current ? "watching" : undefined}>
          <td><StockButton stock={r} open={open} /></td>
          <td><span className={r.triggered_10d || r.triggered_30d ? "up" : "amber"}>{status(r)}</span>
            <small className={r.data_date !== data.trade_date ? "amber" : undefined}>{iso(r.data_date)}</small></td>
          <td>¥{fixed(r.close)}{r.in_pool && <small>当日涨停</small>}</td>
          <td className={r.triggered_10d ? "up" : undefined}>{pct(r.dev_10d)}<small>{r.dev_10d_days} 日</small></td>
          <td className={r.triggered_30d ? "up" : undefined}>{pct(r.dev_30d)}<small>{r.dev_30d_days} 日</small></td>
          {r.steps.map((s, i) => <td key={i} title={s.rule + " · ¥" + fixed(s.price)}>
            {fixed(s.ratio, "", 3)}<small className={tone(s, r.limit_pct)}>{pct(s.pct)}</small></td>)}
          <td>{r.benchmark}</td><td>{r.industry || "—"}</td>
          <td className="label-cell"><Labels items={r.concept_tags} /></td>
        </tr>)}</tbody>
      </table></div>
    </section>
    <section className="panel scan-curve">
      <div className="panel-head"><ChartTitle chart="forecast" />
        <select aria-label="选择监控标的" value={current.code} onChange={e => select(e.target.value)}>
          {rows.map(r => <option key={r.code} value={r.code}>{r.code} {r.name} · ¥{fixed(r.close)}</option>)}
        </select>
        <small>数据日 {iso(current.data_date)} · {current.benchmark} 走平情景</small>
      </div>
      <Detail row={current} open={open} />
      <p className="hint bottom">比值为测算价除以当前前复权价。红色表示空间不大于零，橙色表示小于一个涨停幅度，绿色表示其余情况。以上测算不代表监管认定。</p>
    </section>
    {stock && <StockChartDialog stock={stock} date={data.trade_date} onClose={() => open(null)} />}
  </>;
}

export default function AnomalyScanPage({ date }: { date: string }) {
  const [query, apply] = useState({ min10: 65, min30: 150 });
  const [onlyPool, toggle] = useState(false);
  const [payload, update] = useState<ScanPayload>();
  const [error, fail] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    let active = true;
    fetchAnomalyScan(date, query.min10, query.min30, controller.signal)
      .then(result => { if (active) update(result); })
      .catch(() => { if (active) fail(true); }).finally(() => clearTimeout(timeout));
    return () => { active = false; clearTimeout(timeout); controller.abort(); };
  }, [date, query]);
  function load(min10: number, min30: number) {
    update(undefined);
    fail(false);
    apply({ min10, min30 });
  }
  const totals = payload?.totals;
  return <>
    <section className="panel scan-filter">
      <div className="panel-head">
        <ChartTitle chart="scan" />
        <form onSubmit={event => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          load(Number(fields.get("min10")), Number(fields.get("min30")));
        }}>
          <label>10 日入池<input type="number" name="min10" required min="40" max="100" step="any" defaultValue={65} />%</label>
          <label>30 日入池<input type="number" name="min30" required min="80" max="200" step="any" defaultValue={150} />%</label>
          <button type="submit" className="primary">应用阈值</button>
        </form>
        <label><input type="checkbox" checked={onlyPool} onChange={e => toggle(e.target.checked)} />仅看所选日涨停股</label>
      </div>
      {totals && <div className="scan-summary">
        <div>10 日偏离 ≥ {query.min10}%<strong>{totals.near10} 家</strong><small>达到 100% 测算线 {totals.hit10} 家</small></div>
        <div>30 日偏离 ≥ {query.min30}%<strong>{totals.near30} 家</strong><small>达到 200% 测算线 {totals.hit30} 家</small></div>
        <div>次日涨停触线<strong>{totals.next_limit} 家</strong><small>按候选数据日测算</small></div>
        <div>非 ST 日线样本<strong>{totals.scanned} 只</strong><small>涨停筛选仅影响明细</small></div>
      </div>}
      {payload && <Coverage data={payload} />}
    </section>
    {error ? <div className="notice" role="alert">暂时无法核对扫描结果
      <button onClick={() => load(query.min10, query.min30)}>重试</button></div> :
      !payload ? <div className="notice" role="status">正在核对日线和基准指数…</div> :
      payload.status === "missing" ? <div className="panel empty">截至所选日的日线或基准指数不足，无法扫描。<a className="accent" href="#sync">核对数据覆盖</a></div> :
      <Results data={payload} onlyPool={onlyPool} />}
  </>;
}
