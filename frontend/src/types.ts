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

export type MarketContext = Pick<HomeRelayPayload, "trade_date" | "status" | "home" | "navigation" | "pool_issues"> & {
  kind: "market_context_readonly";
};

export type HomeRelayPayload = {
  navigation: { previous: string; next: string; latest: string };
  pool_issues: string[];
  schema_version: number;
  kind: "home_relay_readonly";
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

export type CycleEvidence = {
  as_of: string; prior_date: string | null; background: string | null;
  environment: {index_pct: number | null; amount_change: number | null; advances: number | null; declines: number | null};
  feedback: {score: number | null; band: string; delta: number | null; change: string; strong_days: number;
    premium: number | null; red: number | null; risks: string[]; limit_down: number | null; broken: number | null};
  themes: {stages: {name: string; scope: string; stage: string}[];
    outcomes: {scope: string; total: number; comparable: number; negative: number; front: number; front_negative: number}[]};
};

type Count = number | null;
export type CycleSource = {
  source: "daily_summary" | "hist_market_daily"; score_version: string | null;
  score: Count; prior_score: Count; phase: string | null; direction: string; delta: Count;
  contributions: Record<"height" | "breadth" | "premium" | "promotion" | "seal", number> | null;
  residual: Count;
};
export type PoolComparison = {
  snapshot_total: Count; history_total: Count; snapshot_rows: Count; stored: Count; marked: number; comparable: number;
  before: Count; after: Count; added: string[]; removed: string[]; excluded_st: string[];
  non_st: Count; common: Count; snapshot_only: string[] | null; history_only: string[] | null;
  unknown: string[] | null;
};
export type SourceComparison = {
  version: number; as_of: string; prior_date: string | null; relation: string;
  snapshot: CycleSource; history: CycleSource;
  days: { date: string; bars: number; active: number; suspended: number; unresolved: number;
    pools: Record<"zt" | "dt" | "zb", PoolComparison> }[];
};

export type CycleObservation = {
  source?: "daily_summary" | "hist_market_daily";
  comparison?: SourceComparison;
  trade_date?: string;
  axes?: CycleEvidence | null;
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
  post_close_topics?: string[];
  code: string; name: string; industry: string; lianban_count?: number; first_seal_time: string;
  concept_tags: string[]; daily_attribution: string[]; board_shape: string; anomaly_badge?: string;
  seal_yi: number | null; limit_stat: string | null; bomb_count: number | null; last_seal_time: string | null;
  float_mv_yi: number | null; seal_ratio_pct: number | null;
};
export type Stock = Pick<LadderRow, "code" | "name"> &
  Partial<Omit<LadderRow, "industry">> & { industry?: string | null };
export type OpenStock = (stock: Stock) => void;

export type RotationSet = {
  groups: { name: string; count: number; boards: number; height: number; seal_yi: number | null; codes: string[] }[];
  dates: string[]; heat: { name: string; values: number[] }[];
};
export type RotationPayload = {
  schema_version: 1; kind: "rotation_readonly"; trade_date: string; read_only: true;
  status: "ready" | "missing" | "unavailable"; tagged_count: number;
  stocks: (Omit<LadderRow, "daily_attribution"> & { turnover_rate: number | null; amount_yi: number | null })[];
  concept: RotationSet; industry: RotationSet;
};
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

type ReadStatus = "ready" | "missing" | "unavailable";
export type ScanStep = { ratio: number; pct: number; price: number; rule: "10日" | "30日" };
export type ScanRow = {
  code: string; name: string; industry: string; concept_tags: string[]; in_pool: boolean;
  data_date: string; benchmark: string; close: number; limit_pct: number; observations: number;
  dev_10d: number; dev_30d: number; dev_10d_days: number; dev_30d_days: number;
  triggered_10d: boolean; triggered_30d: boolean; zt_tomorrow_triggers: boolean; steps: ScanStep[];
};
export type ScanPayload = {
  kind: "anomaly_readonly"; trade_date: string; read_only: true; schema_version: 1; status: ReadStatus;
  min10: number; min30: number; rows: ScanRow[];
  totals: null | { scanned: number; near10: number; near30: number; hit10: number; hit30: number; next_limit: number };
  coverage: null | {
    daily_date: string; window_days: number; qfq_date: string | null; blended_dates: string[];
    missing_indices: string[]; incomplete_indices: string[]; missing_daily_dates: string[];
    pool_status: ReadStatus; changed?: boolean;
  };
};
type RadarBase = { trade_date: string; read_only: true; schema_version: 1; status: ReadStatus };
export type Wave = {
  wave_id: string; concept_name: string; launch_date: string; end_date: string; status: string;
  duration_days: number; sustained_3d: number; launch_score: number | null; has_launch_resonance: number;
  peak_zt_count: number; peak_max_height: number; divergence_count: number | null; days: [string, boolean][];
};
export type RadarCatalog = RadarBase & { kind: "radar_readonly"; waves: Wave[]; dates_available: boolean };
export type RadarRow = {
  wave_id: string; trade_date: string; concept_name: string; code: string; name: string; concept_tags: string[];
  gain_rank_in_theme: number; cum_ret_since_launch: number | null; lianban_count: number; is_divergence_day: number;
  daily_initiative_score: number | null; intraday_5m_score: number | null; total_dragon_score: number | null;
  evidence_tags: string; close_above_vwap: number | null; above_vwap_ratio: number | null; first_mover_rank: number | null;
};
export type RadarPeer = {
  code: string; basis: "preclose" | "open" | "missing";
  prices: (number | null)[]; changes: (number | null)[]; vwap: (number | null)[];
};
export type RadarDay = RadarBase & {
  kind: "radar_day_readonly"; wave_ids: string[]; day: string; rows: RadarRow[];
  times: string[]; peers: RadarPeer[]; minutes_available: boolean;
};
export type MarketBreadth = {
  trade_date: string; status: ReadStatus | "empty"; row_count: number;
  sample_count: number; invalid_pct_count: number; excluded_status_count: number;
  advances: number; declines: number; zeros: number; samples: [string, number][];
  rebuilt_counts: [number, number] | null; summary_matches: boolean | null;
};
export type EmotionDay = {
  trade_date: string; emotion_score: number | null; emotion_phase: string;
  sh_index_close: number | null; sh_index_pct: number | null; max_height: number | null;
  zt_count: number | null; dt_count: number | null; lianban_count: number | null; zb_rate: number | null;
  prev_lb_avg_pct: number | null; promo_1_to_2_rate: number | null; promo_2_to_3_rate: number | null;
  prev_lb_sample_status: "ready" | "pending" | "missing"; prev_lb_sample_count: number | null;
};
export type EmotionPayload = {
  schema_version: 1; kind: "emotion_readonly"; read_only: true; trade_date: string;
  breadth: MarketBreadth; history: { status: ReadStatus; rows: EmotionDay[] };
};
