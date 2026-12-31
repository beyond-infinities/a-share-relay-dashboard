import { ChartTitle } from "./ChartTitle";
import { ActivityStageChart } from "./ActivityStageChart";
import type { ThemeObservation } from "../types";

const direction: Record<string, string> = { outflow: "净流出", inflow: "净流入", flat: "持平" };

export function ThemePanel({ rows }: { rows: ThemeObservation[] }) {
  return <section className="panel themes" id="themes">
    <div className="panel-head"><ChartTitle chart="themes" />
      <a className="accent cycle-link" href="#rotation">题材轮动 →</a>
      <div className="legend"><span style={{color:"#6187be"}}>涨停</span><span>连板</span></div>
    </div>
    {!rows.length ? <div className="empty">当日题材样本待核</div> : <>
      <ActivityStageChart rows={rows} />
      {rows.every(row => row.funds.status === "pending") &&
        <p className="hint funds-gap">题材日表缺少可核净流向，资金方向待核。</p>}
      <details className="chart-data"><summary>查看题材明细</summary>
      <div className="table-wrap"><table><thead><tr>
        <th>题材</th><th>涨停 / 连板</th><th>资金方向</th><th>阶段</th>
      </tr></thead><tbody>{rows.map(r => <tr key={r.concept_code}>
        <td>{r.concept_name}</td><td>{r.activity.zt_count} / {r.activity.lianban_count}</td>
        <td className={r.divergence ? "amber" : ""}>{direction[r.funds.direction] ?? "待核"}{r.divergence && " · 分歧"}</td>
        <td>{r.stage || "待核"}</td>
      </tr>)}</tbody></table></div></details>
    </>}
  </section>;
}
