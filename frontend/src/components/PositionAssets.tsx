type Basis = { version: string; target: number | null; cap: number | null };
type Metrics = {
  actual: number; target_delta: number | null; cap_delta: number | null;
  excess: number | null; over_cap: boolean | null; change: number | null; unassigned: number;
  stocks: {code: string; pct: number; groups: string[]}[];
  groups: {label: string; equity_pct: number; stock_pct: number | null; change: number | null}[];
};
export type Snapshot = {
  at: string; kind: string; event_at: string | null; plan: Basis | null;
  source: string; metrics: Metrics | null;
};

const pct = (n?: number | null) => n == null ? "待核" : n + "%";
const points = (n: number | null) => n === null ? "待核" : (n > 0 ? "+" : "") + n + " 个百分点";

export function PositionAssets({ snapshots }: { snapshots: Snapshot[] }) {
  if (!snapshots.length) return <p>缺资产证据，实际仓位与偏差待核。</p>;
  return <>
    {snapshots.every(s => s.kind === "收盘") && <p>只有收盘快照，成交时仓位待核。</p>}
    {snapshots.map(({ at, kind, event_at, plan, source, metrics: m }) => <section key={at} className="position-snapshot">
      <small>{at} · {kind}{event_at && "（成交 " + event_at + "）"} · 来源 {source}</small>
      {!m ? <p>资产范围、完整性、净资产或持仓合计未通过核对，比例待核。</p> : <>
        <header><b>总仓 {pct(m.actual)}</b>
          <span>计划 {pct(plan?.target)}　上限 {pct(plan?.cap)}　{plan?.version || "事前版本待核"}</span></header>
        <p>与计划相差 {points(m.target_delta)}　与上限相差 {points(m.cap_delta)}</p>
        {m.over_cap !== null && <p>{m.over_cap ?
          "超出当时上限 " + (m.excess === 0 ? "不足 0.01 个百分点" : points(m.excess)) : "未超当时上限"}</p>}
        {m.change !== null && <p>较上一快照净变化 {points(m.change)}，未拆分成交与价格影响。</p>}
        <div className="position-grid">
          <article><strong>单股占净资产</strong>
            {!m.stocks.length && <p>完整快照无持股</p>}
            {m.stocks.map(s => <p key={s.code}>{s.code}　{pct(s.pct)} · {s.groups.join("、") || "归属待核"}</p>)}
          </article>
          <article><strong>共同判断下的持仓</strong>
            {!m.groups.length && <p>{!m.stocks.length ? "无持股，占持仓比例无定义" : "尚无可核的交易理由分组"}</p>}
            {m.groups.map(g => <p key={g.label}>{g.label} · 占净资产 {pct(g.equity_pct)}，
              占持仓 {g.stock_pct === null ? "无定义" : pct(g.stock_pct)}
              {g.change !== null && "，净资产占比变化 " + points(g.change)}</p>)}
            {!!m.unassigned && <p>{m.unassigned} 只归属待核，仅列已确认部分。</p>}
          </article>
        </div>
      </>}
    </section>)}
    <small>同一持股在各判断下各计一次。不同组可能重叠，不能相加。比例依据提供的普通股票多头快照，未向券商核实。</small>
  </>;
}
