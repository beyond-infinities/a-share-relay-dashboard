type Props = { home: Record<string, string | number | null> };

const cards = [
  ["涨停", "zt_count"], ["连板", "lianban_count"], ["最高板", "max_height"],
  ["晋级率", "promo_lb_rate"], ["情绪分", "emotion_score"], ["情绪阶段", "emotion_phase"],
] as const;

export function MetricCards({ home }: Props) {
  return <div className="metric-grid">{cards.map(([label, key]) => (
    <article className="metric-card" key={key}><span>{label}</span><strong>{home[key] ?? "待核"}</strong></article>
  ))}</div>;
}
