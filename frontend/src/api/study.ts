export type Mode = "paired" | "groups";
export type Study = {
  kind: "topic_study"; schema_version: 1; read_only: true; trade_date: string; mode: Mode; target: string;
  status: "missing" | "ready" | "unverified" | "changed" | "unavailable";
  next: string; missing: number; pairs: [string, string][];
  groups: { label: string; count: number; promoted: number; known: number; turnover?: number; measured?: number }[];
  rows: { code: string; tier: number | null; size: number | null; count: number | null;
    support: {labels: string[]; peers: string[]}[]; promoted: number | null; turnover?: number | null }[];
};

export async function fetchStudy(date: string, mode: Mode, target: string, signal: AbortSignal) {
  const params = new URLSearchParams({ date, mode, target });
  const response = await fetch("/api/v1/topic-study?" + params, { cache: "no-store", signal });
  if (!response.ok) throw new Error();
  const data: Study = await response.json();
  if (data.kind !== "topic_study" || data.schema_version !== 1 || data.read_only !== true ||
      data.trade_date !== date || data.mode !== mode || data.target !== target ||
      (data.next !== "" && (!/^\d{8}$/.test(data.next) || data.next <= date)) ||
      (target && data.status === "ready" && data.next !== target) ||
      !Array.isArray(data.groups) || !Array.isArray(data.pairs) || !Array.isArray(data.rows) ||
      data.rows.some(r => !Array.isArray(r.support) || r.support.some(s =>
        !Array.isArray(s.peers) || !Array.isArray(s.labels)))) throw new Error();
  return data;
}
