import { ChartTitle } from "./ChartTitle";
import type { CycleObservation } from "../types";
import { EvidenceRows } from "./CycleEvidence";
import { CycleComparison } from "./CycleComparison";

const names: Record<string, string> = {
  prev_lb_avg_pct: "昨日连板溢价", prev_lb_win_rate: "昨日连板红盘率", emotion_score: "情绪分",
  emotion_phase: "阶段", max_height: "最高板", lianban_count: "连板家数", zt_count: "涨停数",
};

export function CycleObservationPanel({ observation, linkToHistory }: { observation: CycleObservation; linkToHistory?: boolean }) {
  const { market, old_cycle, new_cycle_candidates } = observation.cycles;
  const evidence = [
    ["支持证据", market?.support], ["反证", market?.counter_evidence],
    ["未满足条件", market?.unmet], ["缺项", market?.missing],
  ] as const;
  return <section className="panel">
    <div className="panel-head"><ChartTitle chart="cycle" />
      {observation.source === "daily_summary" && <small>依据盘后快照</small>}
      {observation.source === "hist_market_daily" && <small>历史重建</small>}
      {linkToHistory && <a className="accent cycle-link" href="#emotion">查看情绪走势 →</a>}</div>
    {observation.axes && observation.axes.as_of === observation.trade_date && <EvidenceRows axes={observation.axes} />}
    {observation.comparison?.as_of === observation.trade_date && observation.comparison &&
      <CycleComparison key={observation.trade_date} comparison={observation.comparison} />}
    <details open={!observation.axes}><summary>原模型同日对照 · {market?.confirmed ? "证据已满足" : "候选 · 待核"}</summary>
    {!market?.phase ? <div className="empty">当日市场周期样本待核</div> : <>
      <div className="phases">
        <div>大周期 <b>{market.phase}</b></div><div>小周期 <b>{market.small_phase ?? "待核"}</b></div>
        <div>旧周期题材 <b>{old_cycle?.length ?? 0}</b></div>
        <div>新周期候选 <b>{new_cycle_candidates?.length ?? 0}</b></div>
      </div>
      <div className="evidence">{evidence.map(([key, list]) => <div key={key}>
        <strong>{key}</strong><p>{list?.map(item => names[item] ?? item).join(" · ") || "—"}</p>
      </div>)}</div>
    </>}
    </details>
  </section>;
}
