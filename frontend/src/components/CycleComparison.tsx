import type { CycleSource, PoolComparison, SourceComparison } from "../types";
import { fixed } from "../format";
import "./CycleComparison.css";

const factors = [
  ["height", "最高板"], ["breadth", "涨跌停"], ["premium", "昨连溢价"],
  ["promotion", "晋级率"], ["seal", "封板表现"],
] as const;
const pools = [["zt", "涨停"], ["dt", "跌停"], ["zb", "炸板"]] as const;

function points(n: number | null | undefined, digits = 1) {
  return (n != null && n > 0 ? "+" : "") + fixed(n, "", digits);
}

function Source({ side }: { side: CycleSource }) {
  return <div>
    <strong>{side.source === "daily_summary" ? "盘后快照" : "日线重建"}</strong>
    <p>{fixed(side.prior_score, "", 1)} → {fixed(side.score, "", 1)}　{side.direction} {side.delta !== null && points(side.delta)}</p>
    <small>{side.phase || "阶段待核"} · 评分版本{side.score_version ?? "待核"}</small>
  </div>;
}

function Members({ title, pool: p }: { title: string; pool: PoolComparison }) {
  const lists = [
    ["重算新增", p.added], ["重算移除", p.removed], ["重算后 ST", p.excluded_st],
    ["仅快照", p.snapshot_only], ["仅日线", p.history_only], ["快照中缺可比日线", p.unknown],
  ] as const;
  const mismatch = (p.snapshot_rows != null && p.snapshot_total != null && p.snapshot_rows !== p.snapshot_total)
    || (p.stored != null && p.history_total != null && p.stored !== p.history_total);
  return <details className="pool-comparison">
    <summary>{title} · 快照 {p.snapshot_total ?? "待核"} / 日线 {p.history_total ?? "待核"}
      {p.common === null ? "　成员待核" : "　共同 " + p.common + "　仅快照 " + p.snapshot_only?.length + "　仅日线 " + p.history_only?.length}
      {mismatch && "　汇总与明细不符"}
    </summary>
    <p>快照明细 {p.snapshot_rows ?? "待核"} 家。日线有原标记的 {p.marked} 家中，标为{title}的有 {p.stored ?? "待核"} 家。</p>
    {p.comparable > 0 ? <>
      <p>可比日线 {p.comparable} 家中，原标记 {p.before} → 重算 {p.after} → 剔除 ST 后 {p.non_st}。</p>
      {lists.map(([label, codes]) => codes && codes.length > 0 && <p key={label}>
        <strong>{label} {codes.length} 家</strong>　{codes.join("、")}
      </p>)}
    </> : <p>缺可核的交易状态、价格、限幅或原标记，重算待核。</p>}
    {p.snapshot_rows === null && <p>快照明细缺失、日期或代码异常，暂不计算成员差。</p>}
    {p.common === null && p.comparable > 0 && p.snapshot_rows !== null &&
      <p>汇总缺失或与明细不一致，暂不计算成员差。</p>}
  </details>;
}

export function CycleComparison({ comparison: c }: { comparison: SourceComparison }) {
  const a = c.snapshot, b = c.history;
  return <details className="cycle-comparison" data-conflict={c.relation === "方向相反"}>
    <summary>两源对照 · {c.relation}　快照 {points(a.delta)} / 日线 {points(b.delta)}</summary>
    <p>{c.prior_date || "前日待核"} → {c.as_of} · 仅按各自相邻日期计算。方向差异不判定哪侧准确，也不单独确认修复。</p>
    <div className="cycle-sources"><Source side={a} /><Source side={b} /></div>
    <h4>分数变化来自哪里</h4>
    <div className="cycle-factors">
      <strong>分项贡献</strong><strong>快照</strong><strong>日线</strong>
      {[...factors, ["residual", "取整余差"] as const].map(([key, title]) => <div key={key}>
        <span>{title}</span>
        {[a, b].map(s => <span key={s.source}>
          {points(key === "residual" ? s.residual : s.contributions?.[key], 3)}
        </span>)}
      </div>)}
    </div>
    <small>用现行五项公式逐日核对。两日都能还原原分才列贡献，缺项或无法还原时留待核。封板表现由炸板率换算。</small>
    <h4>核对股票池</h4>
    <small>对照 v{c.version} · 按普通限幅四舍五入到分，特殊交易日的实际限幅待核。先核原标记，再单列 ST。其余成员差仍待解释，不能据此确定原数据的筛选规则或分差成因。</small>
    {c.days.map(day => <div key={day.date} className="cycle-pools">
      <strong>{day.date}</strong>
      <small>{day.bars ? "日线 " + day.bars + " 家 · 交易 " + day.active + " · 停牌 " + day.suspended +
        " · 代码或状态待核 " + day.unresolved : "缺当日日线，标记与成员待核"}</small>
      {pools.map(([key, label]) => <Members key={key} title={label} pool={day.pools[key]} />)}
    </div>)}
  </details>;
}
