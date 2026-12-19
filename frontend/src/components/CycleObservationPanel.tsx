import type { CycleObservation } from "../types";

function list(values: string[] | undefined) {
  return values && values.length ? values.join("；") : "—";
}

export function CycleObservationPanel({ observation }: { observation: CycleObservation }) {
  const market = observation?.cycles?.market ?? {};
  const confirmed = market.confirmed ? "已满足" : "候选 / 待核";
  const oldCount = observation?.cycles?.old_cycle?.length ?? 0;
  const newCount = observation?.cycles?.new_cycle_candidates?.length ?? 0;
  return <section className="panel">
    <div className="panel-head"><div><p className="eyebrow">D16d</p><h2>双层周期观察</h2></div><span className="subtle">主升需要持续性证据</span></div>
    <div className="cycle-grid">
      <article><span className="subtle">市场大周期</span><strong>{market.phase ?? "待核"}</strong><span>{confirmed}</span></article>
      <article><span className="subtle">市场小周期</span><strong>{market.small_phase ?? "待核"}</strong><span>旧周期题材 {oldCount} · 新周期候选 {newCount}</span></article>
    </div>
    <div className="cycle-evidence"><div><b>支持证据</b><p>{list(market.support)}</p></div><div><b>反证</b><p>{list(market.counter_evidence)}</p></div><div><b>未满足条件</b><p>{list(market.unmet)}</p></div><div><b>缺项</b><p>{list(market.missing)}</p></div></div>
  </section>;
}
