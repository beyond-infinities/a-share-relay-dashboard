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
};
