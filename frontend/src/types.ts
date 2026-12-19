export type Filters = {
  min_lianban: number;
  concept: string;
  industry: string;
  board_shape: string;
  show_first_board: boolean;
};

export type ThemeObservation = {
  concept_code: string;
  concept_name: string;
  active: boolean;
  activity: { zt_count: number; lianban_count: number; max_height: number; avg_pct: number | null; rank_by_zt: number };
  funds: { direction: string; status: string; net: number | null; source: string };
  stage: string;
  divergence: boolean;
  alerts: string[];
  evidence: string[];
  missing: string[];
};

export type HomeRelayPayload = {
  schema_version: number;
  kind: string;
  trade_date: string;
  status: "ready" | "missing";
  reason: string;
  read_only: boolean;
  filters: Filters;
  home: Record<string, string | number | null>;
  relay: {
    ladder: LadderRow[]; first_board: LadderRow[]; funnel: Tier[]; risk: RiskPools;
    broken_summary: { count: number; positive: number; down_8_or_more: number } | null;
  };
  theme_observation: { status: string; reason: string; rows: ThemeObservation[] };
  anomaly_space: { schema_version: number; status: string; reason: string; rows: AnomalySpaceRow[]; groups: Record<string, { code: string }[]> };
  cycle_observation: CycleObservation;
};

export type CycleLayer = {
  phase?: string;
  confirmed?: boolean;
  candidate?: string;
  small_phase?: string;
  support?: string[];
  counter_evidence?: string[];
  unmet?: string[];
  missing?: string[];
  status?: string;
};

export type CycleObservation = {
  status: string;
  reason: string;
  rows: Record<string, unknown>[];
  cycles: {
    market?: CycleLayer;
    old_cycle?: Record<string, unknown>[];
    new_cycle_candidates?: Record<string, unknown>[];
    unknown?: Record<string, unknown>[];
  };
};

export type AnomalySpaceRow = {
  code: string;
  name: string;
  lianban_count: number;
  raw_deviation_10d_pct: number | null;
  raw_deviation_30d_pct: number | null;
  trigger_line_headroom_pct: number | null;
  triggered_10d: boolean | null;
  triggered_30d: boolean | null;
  first_start: number | null;
  pair_start: number | null;
  limit_pct: number | null;
  paths: { start: number; first: Board; second: Board | null; both_below: boolean | null; release_pp: number }[];
  evidence: string[];
  distance: { intraday_pct: number | null; close_pct: number | null };
  pullback: { intraday_pct: number | null; close_pct: number | null };
  status: string;
  missing: string[];
  first_board_untriggered: boolean;
  two_board_untriggered: boolean;
};


export type Board = {
  preclose: number; limit_price: number; line_10: number; line_30: number; below: boolean; headroom_pct: number;
};
export type LadderRow = {
  code: string; name: string; industry: string; lianban_count?: number; first_seal_time: string;
  concept_tags: string[]; daily_attribution: string[]; board_shape: string; anomaly_badge?: string;
  seal_yi: number | null; limit_stat: string | null; bomb_count: number | null; last_seal_time: string | null;
  float_mv_yi: number | null; seal_ratio_pct: number | null;
};
export type Stock = Pick<LadderRow, "code" | "name"> &
  Partial<Omit<LadderRow, "industry">> & { industry?: string | null };
export type OpenStock = (stock: Stock) => void;
export type Tier = {
  tier_label: string; from_count: number; promoted_count: number;
  promotion_rate: number | null; avg_pct: number | null; win_rate: number | null;
  promoted_stocks: Stock[];
};
export type RiskRow = Stock & {
  industry: string | null; pct_chg: number | null; amount_yi?: number | null;
  yesterday_lianban?: number; turnover_rate?: number | null; concept_tags?: string[];
  bomb_count?: number | null; first_seal_time?: string; limit_stat?: string;
  continuous_dt?: number; open_count?: number; seal_yi?: number | null; last_seal_time?: string;
};
export type RiskPools = Record<"broken_high" | "limit_up_failed" | "limit_down", RiskRow[]>;

export const averages = ["MA3", "MA5", "MA7", "MA20", "MA30", "MA250"] as const;
export type DailyBar = Record<typeof averages[number], number | null> & {
  trade_date: string; qfq_open: number; qfq_close: number; qfq_high: number; qfq_low: number;
  pct_chg: number | null; amount_yi: number | null; turnover: number | null;
};
export type StockHistory = {
  code: string; trade_date: string; data_date: string | null; truncated: boolean;
  status: "ready" | "partial" | "missing"; reason: string; bars: DailyBar[];
};
