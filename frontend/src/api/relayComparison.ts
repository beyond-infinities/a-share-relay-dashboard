export type Figures = { avg_pct: number | null; win_rate: number | null; promo_rate: number | null };
type Counts = "raw_count" | "comparable" | "suspended" | "missing" | "resumed";
export type Comparison = {
  schema_version: 1; read_only: true; trade_date: string; kind: "relay_comparison";
  legacy: Figures & { count: number | null };
  sample: Figures & Record<Counts, number | null> & {
    previous_date: string | null; status: "ready" | "empty" | "pending";
    source: "daily_bars" | "snapshot" | "unknown";
  };
  delta: Figures;
};

export async function fetchComparison(date: string, signal: AbortSignal): Promise<Comparison> {
  const response = await fetch("/api/v1/relay-comparison?" + new URLSearchParams({ date }), {
    signal, cache: "no-store",
  });
  if (!response.ok) throw new Error("无法读取昨日连板对照");
  const data: Comparison = await response.json();
  const { sample: s, legacy, delta } = data;
  const counts = [legacy?.count, s?.raw_count, s?.comparable, s?.suspended, s?.missing, s?.resumed];
  const figures = [legacy, s, delta].flatMap(v => [v?.avg_pct, v?.win_rate, v?.promo_rate]);
  if (data.schema_version !== 1 || data.kind !== "relay_comparison" || data.read_only !== true ||
      data.trade_date !== date || !s || !["ready", "empty", "pending"].includes(s.status) ||
      !["snapshot", "daily_bars", "unknown"].includes(s.source) ||
      counts.some(n => n !== null && (!Number.isInteger(n) || n < 0)) ||
      figures.some(n => n !== null && !Number.isFinite(n)) ||
      (s.previous_date !== null && (!/^\d{8}$/.test(s.previous_date) || s.previous_date >= date)) ||
      (s.status === "ready" && (!s.previous_date || !s.comparable || s.suspended === null ||
        s.missing === null || s.raw_count !== s.comparable + s.suspended + s.missing))) {
    throw new Error("昨日连板对照日期或样本不符");
  }
  return data;
}
