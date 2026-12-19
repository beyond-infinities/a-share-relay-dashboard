import { useEffect, useState } from "react";
import { fetchSnapshot } from "../api/client";
import type { Filters, HomeRelayPayload, MarketContext } from "../types";

export const initial: Filters & { date: string } = {
  date: "", min_lianban: 2, concept: "", industry: "", board_shape: "", show_first_board: false,
};

export function useMarketSnapshot(mode: "off" | "full" | "compact") {
  const [query, setQuery] = useState(initial);
  const [data, setData] = useState<HomeRelayPayload | MarketContext>();
  const [failure, fail] = useState({ mode, message: "" });
  const payload = mode === "off" || (mode === "full" && data?.kind === "market_context_readonly")
    ? undefined : data;
  const date = data?.trade_date || query.date;
  const error = mode === failure.mode && !payload ? failure.message : "";

  useEffect(() => {
    if (mode === "off") {
      if (data) {
        setQuery(previous => ({ ...previous, date }));
        setData(undefined);
      }
      fail({ mode, message: "" });
      return;
    }
    if (payload) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 30000);
    let current = true;
    fail({ mode, message: "" });
    fetchSnapshot({ ...query, date }, controller.signal, mode === "compact").then(result => {
      if (current) setData(result);
    }).catch(exc => {
      if (current) fail({ mode, message: controller.signal.aborted ? "读取超时，请稍后重试。" :
        exc instanceof Error && exc.name === "Error" ? exc.message : "无法连接本地服务。" });
    }).finally(() => window.clearTimeout(timeout));
    return () => { current = false; window.clearTimeout(timeout); controller.abort(); };
  }, [query, date, mode, data, payload]);

  function reload(next: typeof initial) {
    fail({ mode, message: "" });
    setData(undefined);
    setQuery(next);
  }
  return { query, date, payload, error, reload };
}
