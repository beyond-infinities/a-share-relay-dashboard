import type { HomeRelayPayload, Filters } from "../types";

export async function fetchHomeRelay(filters: Partial<Filters> & { date?: string } = {}): Promise<HomeRelayPayload> {
  const params = new URLSearchParams();
  if (filters.date) params.set("date", filters.date);
  if (filters.min_lianban) params.set("min_lianban", String(filters.min_lianban));
  if (filters.concept) params.set("concept", filters.concept);
  if (filters.industry) params.set("industry", filters.industry);
  if (filters.board_shape) params.set("board_shape", filters.board_shape);
  if (filters.show_first_board) params.set("show_first_board", "1");
  const response = await fetch(`/api/v1/home-relay?${params.toString()}`, { headers: { Accept: "application/json" } });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "读取只读接口失败");
  return payload as HomeRelayPayload;
}
