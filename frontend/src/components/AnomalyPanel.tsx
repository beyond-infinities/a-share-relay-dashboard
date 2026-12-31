import { ChartTitle } from "./ChartTitle";
import { useState } from "react";
import type { AnomalySpaceRow, Board, OpenStock } from "../types";
import { DeviationSpaceChart } from "./DeviationSpaceChart";
import { fixed } from "../format";

const pct = (value: number | null) => fixed(value, "%");
const labels: Record<string, string> = {
  history_snapshot_missing: "缺少历史库", history_snapshot_unavailable: "历史库暂不可读",
  anomaly_snapshot_unavailable: "日线或基准样本不可读",
};

function Steps({ step }: { step: Board | null }) {
  return step ? <><td>{step.preclose.toFixed(2)} → {step.limit_price.toFixed(2)}</td>
    <td title={step.line_10 + " / " + step.line_30}>{fixed(step.line_10, "", 4)} / {fixed(step.line_30, "", 4)}</td>
    <td>{step.below ? "未触" : "触线"}</td></> : <td colSpan={3}>观察期外 · 待核</td>;
}

function Scenario({ row, open }: { row: AnomalySpaceRow; open: OpenStock }) {
  const first = row.first_start;
  const pair = row.pair_start;
  const none = row.status === "ready" ? "完整路径未见" : "待核";
  return <div className="scenario">
    <div className="scenario-head"><button type="button" className="stock-link" onClick={() => open(row)}>
      <strong>{row.name} <small>{row.code} · 日 K ↗</small></strong></button>
      <div>首板未触线 <b>{first ? "T+" + first : none}</b></div>
      <div>连续两板未触线 <b>{pair ? `T+${pair} 至 T+${pair + 1}` : none}</b></div>
    </div>
    <div className="measure">
      <div><span>10 日 / 30 日原始偏离</span>{pct(row.raw_deviation_10d_pct)} / {pct(row.raw_deviation_30d_pct)}</div>
      <div><span>盘中最小距离 / 最大回落</span>{pct(row.distance.intraday_pct)} / {pct(row.pullback.intraday_pct)}</div>
      <div><span>收盘距离 / 高点至收盘回落</span>{pct(row.distance.close_pct)} / {pct(row.pullback.close_pct)}</div>
    </div>
    <p className="hint">{row.evidence.map(item => labels[item] ?? item).join(" · ")}
      {row.limit_pct != null && ` · 涨停幅度 ${row.limit_pct}%`}</p>
    {row.paths.length > 0 && <>
      <DeviationSpaceChart row={row} />
      <div className="table-wrap"><table>
        <thead><tr><th>起始日</th><th>空间变化</th><th>首板前收 → 涨停</th><th>10 日 / 30 日线</th>
          <th>首板</th><th>次日前收 → 涨停</th><th>10 日 / 30 日线</th><th>次日</th><th>两板均未触</th></tr></thead>
        <tbody>{row.paths.map(p => <tr key={p.start}><td>T+{p.start}</td><td title={String(p.release_pp)}>{fixed(p.release_pp, " pp")}</td>
          <Steps step={p.first} /><Steps step={p.second} />
          <td>{p.both_below == null ? "待核" : p.both_below ? "是" : "否"}</td></tr>)}</tbody>
      </table></div>
    </>}
  </div>;
}

export function AnomalyPanel({ rows, open }: { rows: AnomalySpaceRow[]; open: OpenStock }) {
  const [selected, select] = useState("");
  const row = rows.find(item => item.code === selected) ?? rows[0];
  return <section className="panel" id="space">
    <div className="panel-head"><ChartTitle chart="space" /><span className="muted">未来 5 个交易日 · 情景模拟</span></div>
    {row ? <>
      <div className="scenario-layout">
        <div className="symbols">
          {rows.map(r => <button key={r.code} aria-pressed={r.code === row.code} onClick={() => select(r.code)}>
            <span>{r.name || r.code}<small>{r.lianban_count} 板</small></span>
            <span>{pct(r.trigger_line_headroom_pct)}<small>T+1 空间</small></span></button>)}
        </div>
        <Scenario row={row} open={open} />
      </div>
      <p className="hint bottom">空间变化以今日收盘距离为基准，单位为百分点（pp）。盘中取收盘前完整 5 分钟线，距离须有同期基准。触线含等号，测算结果不代表监管认定。</p>
    </> : <div className="empty">当日没有可核对样本</div>}
  </section>;
}
