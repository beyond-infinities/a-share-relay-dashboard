import { ChartTitle } from "./ChartTitle";
import type { HomeRelayPayload } from "../types";

function format(value: string | number | null, suffix = "") {
  if (value == null || value === "") return "待核";
  return (typeof value === "number" ? Number(value.toFixed(2)) : value) + suffix;
}

export function MetricCards({ home: h }: { home: HomeRelayPayload["home"] }) {
  const market = Number(h.sh_index_pct);
  const cards = [
    ["上证指数", format(h.sh_index_close), format(h.sh_index_pct, "%"), market > 0 ? "up" : market < 0 ? "down" : ""],
    ["涨停家数", format(h.zt_count), "跌停 " + format(h.dt_count, " 家"), "up"],
    ["连板家数", format(h.lianban_count), "最高 " + format(h.max_height, " 板"), ""],
    ["连板晋级率", format(h.promo_lb_rate, "%"), "一进二 " + format(h.promo_1_to_2_rate, "%"), ""],
    ["炸板率", format(h.zb_rate, "%"), "炸板 " + format(h.zb_count, " 家"), ""],
    ["情绪分", format(h.emotion_score), format(h.emotion_phase), "accent"],
  ];
  return <section className="panel snapshot-panel">
    <div className="panel-head"><ChartTitle chart="summary" /></div>
    <div className="metrics">{cards.map(([name, value, note, tone]) =>
    <article key={name} className={name==="情绪分"?"sentiment":undefined}><span>{name}</span>
      <strong className={value === "待核" ? "unknown" : tone}>{value}</strong>
      <small>{note}</small></article>)}</div>
  </section>;
}
