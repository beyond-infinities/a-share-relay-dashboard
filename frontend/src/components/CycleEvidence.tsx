import type { CycleEvidence } from "../types";
import "./cycleEvidence.css";

const signed = (n: number | null, unit = "%") => n === null ? "待核" : (n > 0 ? "+" : "") + n + unit;
const fraction = (n: number, total: number) => total ? n + "/" + total : "待核";

export function EvidenceRows({ axes }: { axes: CycleEvidence }) {
  const { environment: env, feedback: f, themes } = axes;
  const activity = themes.stages.filter(t => t.scope !== "阶段待核");
  return <div className="cycle-axes">
    <header><b>{axes.as_of} · {f.band} / {f.change}</b>
      <small>{axes.background ? axes.prior_date + " 原大周期 " + axes.background : "前日背景待核"}</small></header>
    <article><strong>市场环境</strong>
      <p>上证 {signed(env.index_pct)}　成交额较前日 {signed(env.amount_change)}　日线上涨 {env.advances ?? "待核"} / 下跌 {env.declines ?? "待核"}</p>
    </article>
    <article><strong>短线盈亏</strong>
      <p>{f.score ?? "待核"} 分（{signed(f.delta, " 分")}）　{f.band === "待核" ? "连续性待核" : "强势及以上连续可见 " + f.strong_days + " 日"}</p>
      <p>昨日连板均幅 {signed(f.premium)}　红盘率 {f.red === null ? "待核" : f.red + "%"}</p>
      {f.risks.length > 0 && <p className="cycle-warning">当日风险 · {f.risks.join("　")}</p>}
      {(f.limit_down === null || f.broken === null) && <small>跌停数或炸板率缺证</small>}
    </article>
    <article><strong>题材演变</strong>
      {activity.length === 0 ? <p>当日题材阶段待核</p> : <p>{["老方向", "新候选"].map(label =>
        <span key={label}>{label} · {activity.filter(t => t.scope === label).slice(0, 3).map(t => t.name + "（" + t.stage + "）").join("、") || "待核"}　</span>)}</p>}
      <details><summary>核对昨涨停股的亏损分布</summary>
        {!themes.outcomes.some(g => ["老方向", "新候选"].includes(g.scope) && g.comparable > 0) &&
          <p>新老方向亏损传导待核，缺少可匹配的昨日归因或今日行情。</p>}
        {themes.outcomes.map(g => <p key={g.scope}>{g.scope} · 可比 {g.comparable}/{g.total}，
          下跌 {fraction(g.negative, g.comparable)}，其中昨连板下跌 {fraction(g.front_negative, g.front)}</p>)}
        <small>昨日原始归因与今天的题材名称精确匹配。重叠单列，不用现有成分回填。同步下跌不能证明因果。</small>
      </details>
    </article>
    <small>再看分歧后承接、跟随股反馈和亏损是否扩散。强势延续按可见连续日统计，遇缺口中断。分数回升需有正溢价支持才标修复观察。</small>
  </div>;
}
