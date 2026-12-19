import type { EmotionPayload, HomeRelayPayload, MarketContext, Filters, RadarCatalog, RadarDay, RotationPayload, ScanPayload, StockHistory } from "../types";

export async function fetchAnomalyScan(date: string, min10: number, min30: number, signal: AbortSignal) {
  const params = new URLSearchParams({ date, min10: String(min10), min30: String(min30) });
  const response = await fetch(`/api/v1/anomaly?${params}`, { cache: "no-store", signal });
  if (!response.ok) throw new Error("无法读取异动扫描");
  const data: ScanPayload = await response.json();
  const valid = (d: string) => typeof d === "string" && /^\d{8}$/.test(d) && d <= date;
  if (data.status === "unavailable") throw new Error("异动行情暂不可读，请稍后重试。");
  const c = data.coverage;
  if (data.kind !== "anomaly_readonly" || data.schema_version !== 1 || data.read_only !== true ||
      data.trade_date !== date || data.min10 !== min10 || data.min30 !== min30 ||
      !["ready", "missing"].includes(data.status) || (data.status === "ready" && (!c || !data.totals)) ||
      (c && (!valid(c.daily_date) || (c.qfq_date !== null && !valid(c.qfq_date)) || !c.blended_dates.every(valid) ||
        !["ready", "missing", "unavailable"].includes(c.pool_status) ||
        !Array.isArray(c.missing_indices) || !Array.isArray(c.incomplete_indices) || !c.missing_daily_dates.every(valid))) ||
      !Array.isArray(data.rows) || data.rows.some(r => !valid(r.data_date) || !Array.isArray(r.concept_tags) ||
        ![r.limit_pct, r.close, r.dev_10d, r.dev_30d].every(Number.isFinite) ||
        !Array.isArray(r.steps) || r.steps.length !== 5 || r.steps.some(s =>
          ![s.pct, s.price, s.ratio].every(Number.isFinite) || !["10日", "30日"].includes(s.rule)))) {
    throw new Error("异动扫描日期或格式不匹配");
  }
  return data;
}

export async function fetchSnapshot(filters: Filters & { date: string }, signal: AbortSignal,
  compact: boolean): Promise<HomeRelayPayload | MarketContext> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(compact ? {date: filters.date} : filters)) {
    if (value) params.set(key, value === true ? "1" : String(value).trim());
  }
  const path = compact ? "/api/v1/market-context" : "/api/v1/home-relay";
  const response = await fetch(`${path}?${params}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("无法读取本地行情，请检查数据服务。");
  const data = await response.json();
  const validDay = (day: unknown) => typeof day === "string" && (!day || /^\d{8}$/.test(day));
  if (data.kind !== (compact ? "market_context_readonly" : "home_relay_readonly") ||
      data.schema_version !== 1 || !data.read_only || !validDay(data.trade_date) ||
      (data.status === "ready" && (!data.trade_date || !data.home)) ||
      ![data.navigation?.previous, data.navigation?.next, data.navigation?.latest].every(validDay) ||
      !Array.isArray(data.pool_issues) || data.pool_issues.some((s: unknown) => typeof s !== "string") ||
      !["ready", "missing"].includes(data.status) || (filters.date && data.trade_date !== filters.date) ||
      (!compact && data.status === "ready" && data.anomaly_space?.schema_version !== 2)) {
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

async function readRadar<T extends RadarCatalog | RadarDay>(path: string, params: URLSearchParams, signal: AbortSignal) {
  const response = await fetch(path + "?" + params, { cache: "no-store", signal });
  if (!response.ok) throw new Error("读取雷达失败");
  const data: T = await response.json();
  if (data.status === "unavailable") throw new Error("波段存档暂不可读，请稍后重试。");
  if (data.schema_version !== 1 || data.read_only !== true || data.trade_date !== params.get("date") ||
      !["ready", "missing"].includes(data.status)) throw new Error("雷达日期或状态不可核");
  return data;
}

export async function fetchRadar(date: string, signal: AbortSignal) {
  const data = await readRadar<RadarCatalog>("/api/v1/radar", new URLSearchParams({ date }), signal);
  if (data.kind !== "radar_readonly" || !Array.isArray(data.waves) || data.waves.length > 240 ||
      (data.status === "ready") !== (data.waves.length > 0) ||
      data.waves.some(w => w.end_date > date || w.launch_date > w.end_date ||
        !Array.isArray(w.days) || w.days.some(([d]) => d < w.launch_date || d > w.end_date))) {
    throw new Error("波段日期或格式不匹配");
  }
  return data;
}

export async function fetchRadarDay(date: string, day: string, ids: string[], signal: AbortSignal) {
  const params = new URLSearchParams({ date, day });
  ids.forEach(id => params.append("wave", id));
  const data = await readRadar<RadarDay>("/api/v1/radar-day", params, signal);
  if (data.kind !== "radar_day_readonly" || data.day !== day || day > date ||
      JSON.stringify(data.wave_ids) !== JSON.stringify(ids) || !Array.isArray(data.rows) ||
      (data.status === "ready") !== (data.rows.length > 0) ||
      data.rows.some(r => r.trade_date !== day || !ids.includes(r.wave_id) || !Array.isArray(r.concept_tags)) ||
      !Array.isArray(data.times) || data.times.length !== 48 || !Array.isArray(data.peers) ||
      data.peers.some(p => !data.rows.some(r => r.code === p.code) ||
        [p.prices, p.changes, p.vwap].some(series => !Array.isArray(series) || series.length !== data.times.length))) {
    throw new Error("候选日、波段或分时序列不匹配");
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
