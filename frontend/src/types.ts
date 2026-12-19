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
  relay: { ladder: Record<string, unknown>[]; first_board: Record<string, unknown>[]; funnel: Record<string, unknown>[] };
  theme_observation: { status: string; reason: string; rows: ThemeObservation[] };
  anomaly_space: { status: string; reason: string; rows: AnomalySpaceRow[]; groups: Record<string, AnomalySpaceRow[]> };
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
  triggered_10d: boolean;
  triggered_30d: boolean;
  distance: { intraday_pct: number | null; close_pct: number | null };
  pullback: { intraday_pct: number | null; close_pct: number | null };
  status: string;
  missing: string[];
  first_board_untriggered: boolean;
  two_board_untriggered: boolean;
};
