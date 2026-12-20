const categories = ["sealed", "broken", "relay"] as const;
const values = ["opening", "tail", "gap", "intraday", "closing", "revisited", "recovered", "limit_down"] as const;
export type Group = Record<typeof values[number], number | null> & {
  locked_down: number | null; comparable: number; total: number | null; missing: number; suspended: number; failed: number | null;
};
export type Feedback = {
  schema_version: 1; read_only: true; kind: "short_feedback";
  trade_date: string; previous_date: string | null; status: "pending" | "ready";
  groups: Partial<Record<typeof categories[number], Group>>;
  excluded: { locked: number; resumed: number; unverified: number } | null;
};

function validCount(n: number | null) {
  return n !== null && Number.isInteger(n) && n >= 0;
}

function validGroup(item?: Group) {
  if (!item || ![item.comparable, item.missing, item.suspended].every(validCount)) return false;
  const count = item.comparable + item.missing + item.suspended;
  return (item.total === null ? count === 0 : validCount(item.total) && item.total === count)
    && (item.locked_down === null ? !item.comparable : validCount(item.locked_down) && item.locked_down <= item.comparable)
    && (item.failed === null || (validCount(item.failed) && item.failed <= item.comparable))
    && values.every(k => item[k] === null ? !item.comparable || k === "limit_down" : item.comparable > 0 && Number.isFinite(item[k]));
}

export async function fetchShortFeedback(date: string, signal: AbortSignal): Promise<Feedback> {
  const r = await fetch("/api/v1/short-feedback?" + new URLSearchParams({date}), { signal, cache: "no-store" });
  if (!r.ok) throw new Error("反馈读取失败");
  const data: Feedback = await r.json();
  const ex = data.excluded;
  if (data.schema_version !== 1 || data.read_only !== true || data.kind !== "short_feedback" ||
      data.trade_date !== date || !["pending", "ready"].includes(data.status) ||
      (data.previous_date === null ? data.status !== "pending" :
        (!/^\d{8}$/.test(data.previous_date) || data.previous_date >= date ||
        !categories.every(k => validGroup(data.groups?.[k])) ||
        !ex || ![ex.locked, ex.resumed, ex.unverified].every(validCount)))) {
    throw new Error("反馈日期或口径不符");
  }
  return data;
}
