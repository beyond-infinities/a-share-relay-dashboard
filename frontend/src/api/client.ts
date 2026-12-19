import type { EmotionPayload, HomeRelayPayload, Filters, RotationPayload, StockHistory } from "../types";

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

export async function fetchRotation(date: string, signal: AbortSignal): Promise<RotationPayload> {
  const response = await fetch(`/api/v1/rotation?${new URLSearchParams({ date })}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("轮动数据暂不可用");
  const data: RotationPayload = await response.json();
  if (data.kind !== "rotation_readonly" || data.schema_version !== 1 || data.read_only !== true ||
      data.trade_date !== date || !Array.isArray(data.stocks) || !["ready", "missing", "unavailable"].includes(data.status) ||
      (data.status === "ready") !== (data.stocks.length > 0) ||
      [data.concept, data.industry].some(group => !Array.isArray(group.groups) ||
        !Array.isArray(group.dates) || !Array.isArray(group.heat) ||
        group.dates.length > 10 || group.dates.some((d, i) => !/^\d{8}$/.test(d) || d > date ||
          (i > 0 && group.dates[i - 1] >= d)) ||
        group.heat.some(row => row.values.length !== group.dates.length))) {
    throw new Error("轮动数据与所选日期不匹配");
  }
  return data;
}

export async function fetchEmotion(date: string, signal: AbortSignal): Promise<EmotionPayload> {
  const response = await fetch(`/api/v1/emotion?${new URLSearchParams({ date })}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("情绪数据暂不可用");
  const data: EmotionPayload = await response.json();
  const day = data.breadth, history = data.history;
  if (data.kind !== "emotion_readonly" || data.schema_version !== 1 || data.read_only !== true ||
      data.trade_date !== date || day?.trade_date !== date ||
      !["ready", "empty", "missing", "unavailable"].includes(day.status) ||
      !Array.isArray(day.samples) || day.samples.length !== day.sample_count ||
      (day.status === "ready") !== (day.sample_count > 0) ||
      day.samples.some(([code, value]) => typeof code !== "string" || !Number.isFinite(value)) ||
      !["ready", "missing", "unavailable"].includes(history?.status) || !Array.isArray(history.rows) ||
      history.rows.length > 60 || (history.status === "ready") !== (history.rows.length > 0) ||
      history.rows.some((row, index) => !/^\d{8}$/.test(row.trade_date) ||
        (index > 0 && row.trade_date <= history.rows[index - 1].trade_date))) {
    throw new Error("情绪接口日期或格式不匹配");
  }
  return data;
}

export async function fetchStockHistory(code: string, date: string, signal: AbortSignal): Promise<StockHistory> {
  const params = new URLSearchParams({ code, date });
  const response = await fetch(`/api/v1/stock-kline?${params}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("日线接口暂不可用。");
  const data = await response.json();
  if (data.kind !== "stock_kline_readonly" || data.schema_version !== 1 || data.read_only !== true ||
      data.code !== code || data.trade_date !== date || !Array.isArray(data.bars) ||
      !["ready", "partial", "missing"].includes(data.status) ||
      (data.status === "ready" && data.data_date !== date) ||
      (data.status === "partial" && !(data.data_date && data.data_date < date)) ||
      (data.status !== "missing" && (!data.bars.length || data.data_date > date ||
        data.bars[data.bars.length - 1].trade_date !== data.data_date ||
        data.bars.some((bar: {trade_date: string}, index: number) =>
          !/^[0-9]{8}$/.test(bar.trade_date) || bar.trade_date > date ||
          (index > 0 && bar.trade_date <= data.bars[index - 1].trade_date))))) {
    throw new Error("日线与所选股票或日期不匹配。");
  }
  return data;
}
