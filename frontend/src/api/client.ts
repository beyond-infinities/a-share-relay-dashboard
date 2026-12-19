import type { HomeRelayPayload, Filters } from "../types";

export async function fetchHomeRelay(filters: Filters & { date: string }, signal: AbortSignal): Promise<HomeRelayPayload> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value) params.set(key, value === true ? "1" : String(value).trim());
  }
  const response = await fetch(`/api/v1/home-relay?${params}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("无法读取本地行情，请检查数据服务。");
  const data = await response.json();
  if (data.kind !== "home_relay_readonly" || data.schema_version !== 1 ||
      !["ready", "missing"].includes(data.status) || (filters.date && data.trade_date !== filters.date) ||
      (data.status === "ready" && data.anomaly_space?.schema_version !== 2)) {
    throw new Error("日期或接口版本不匹配，请检查本地服务版本。");
  }
  return data;
}
