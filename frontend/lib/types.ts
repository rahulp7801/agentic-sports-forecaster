export type Sport = 'nba' | 'nfl' | 'cfb';
export type ModelSport = Sport;
export type PropType = 'points' | 'rebounds' | 'assists' | 'threes' | 'pra' | 'steals' | 'blocks' |
  'pass_yds' | 'pass_tds' | 'rush_yds' | 'rec_yds' | 'receptions';

export type SignalStrength = 'high' | 'medium' | 'low' | 'unrated';
export type Direction = 'over' | 'under';

export interface ContextDateRange {oldest:string;newest:string}

export interface AvailabilityContextSplit {
  player: string;
  status: string;
  position: string;
  team: string;
  relationship: 'teammate' | 'opponent';
  unit: 'offense' | 'defense';
  source: 'nflverse_snap_counts' | 'nba_final_box_scores';
  participation: 'recorded unit snaps' | 'recorded minutes';
  evidence_version: 'recorded-participation-v2' | 'recorded-participation-v3';
  unknown_games: number;
  sample_window?: {cutoff:string;active:ContextDateRange|null;absent:ContextDateRange|null;unknown:ContextDateRange|null};
  recent_window?: {version:'participation-recent-30d-v1';since:string;cutoff:string;
    active:{games:number;mean:number|null;hit_rate:number|null};
    absent:{games:number;mean:number|null;hit_rate:number|null};unknown_games:number;
    sample_window:NonNullable<AvailabilityContextSplit['sample_window']>};
  active: {games:number; mean:number|null; hit_rate:number|null};
  absent: {games:number; mean:number|null; hit_rate:number|null};
}

export interface AvailabilityEvidence {
  status: 'observed' | 'unavailable';
  roster_confirmed: boolean;
  subject_status: string;
  subject_reported_at?: string | null;
  probability_adjusted: false;
  captured_at?: string;
  source_url?: string;
  source_sha256?: string;
  roster_source_url?: string;
  roster_source_sha256?: string;
  team?: string;
  opponent_team?: string;
  opponent_injury_coverage?: 'observed' | 'unavailable';
  player_id?: string;
  player_image_url?: string;
  roster_player_name?: string;
  identity_source_url?: string;
  identity_source_sha256?: string;
  teammates: Array<{player:string; status:string; position:string; reported_at:string;
    team?:string; relationship?:'teammate'|'opponent'; unit?:'offense'|'defense';
    source_url?:string; source_sha256?:string}>;
  context_splits?: AvailabilityContextSplit[];
}

export type NextGenMetric = 'avg_time_to_throw' | 'avg_completed_air_yards' |
  'avg_intended_air_yards' | 'aggressiveness' | 'avg_separation' | 'avg_cushion' |
  'avg_yac_above_expectation' | 'efficiency' |
  'percent_attempts_gte_eight_defenders' | 'rush_yards_over_expected' | 'avg_time_to_los';

export interface NextGenStatsEvidence {
  status: 'observed';
  evidence_version?: 'ngs-row-commitment-v2';
  stat_type: 'passing' | 'receiving' | 'rushing';
  sample_weeks: number;
  sample_periods?: Array<{season:number;week:number;team:string|null}>;
  roster_team?: string;
  cutoff_season: number;
  cutoff_week: number;
  cutoff_exclusive: true;
  metrics: Partial<Record<NextGenMetric,number>>;
  source_provider: 'nflverse_ngs';
  source_url: string;
  source_sha256: string;
  source_observed_at: string;
  observed_before?: string;
  probability_adjusted: false;
}

export interface EVSignal {
  player_id?: string;
  player_profile?: PlayerProfile;
  id: string;
  player: string;
  team: string;
  opponent: string;
  home_team?: string;
  away_team?: string;
  sport: ModelSport;
  prop_type: PropType;
  line: number;
  direction: Direction;
  true_prob: number;         // 0–1
  implied_prob: number;      // 0–1
  ev_pct: number;            // 0–1 (positive only)
  expected_return?: number | null;
  push_probability?: number;
  confidence_interval?: [number, number] | null;
  gate_reason?: string;
  data_source?: string;
  model_version?: string;
  history_policy_version?: string;
  history_observed_before?: string;
  history_source_admission_policy?: string;
  history_source_verified?: boolean;
  game_start_time?: string;
  kelly_fraction: number;    // 0–0.25
  american_odds: number;
  pp_odds_tier?: 'standard' | 'demon'; // goblin (-110) filtered out at scan time
  sportsbook: string;
  trade_plan: string[]; // always 3 bullets from pipeline, string[] for flexibility
  injury_flags: Record<string, string>;
  market_type: string;
  snapped_at: string;
  captured_at?: string;
  strength: SignalStrength;
  // Extended fields from cache (not in EVSignal base type)
  gated?: boolean;
  sample_size?: number;
  mean_stat?: number | null;
  // Context signals from nba_context_producer
  opponent_def_rating?: number; // league avg = 115.0; higher = weaker defense
  rest_days?: number;           // 0 = back-to-back; 1+ = rest
  is_home?: boolean;
  // Multi-game cache field — set by scan_game_ev.py
  game_id?: string;
  availability?: AvailabilityEvidence;
  next_gen_stats?: NextGenStatsEvidence;
  forecast_cutoff?: string;
}

export interface PlayerProfile {
  player: string;
  name: string;
  team: string;
  player_id: string;
  image_url: string;
  captured_at: string;
  source_url: string;
  source_sha256: string;
  jersey?: string;
  position?: string;
  identity_source_url?: string;
  identity_source_sha256?: string;
}

export interface GameLog {
  player_id?: string;
  id: string;
  player: string;
  team: string;
  opponent: string;
  sport: ModelSport;
  date: string;
  home_away?: 'home' | 'away';
  result?: 'W' | 'L';
  // NBA
  points?: number;
  rebounds?: number;
  assists?: number;
  threes?: number;
  steals?: number;
  blocks?: number;
  minutes?: number;
  // NFL
  pass_yds?: number;
  pass_tds?: number;
  rush_yds?: number;
  rec_yds?: number;
  receptions?: number;
}

export interface PropAnalysis {
  id: string;
  player: string;
  player_id: string;
  team: string;
  opponent: string;
  sport: ModelSport;
  prop_type: PropType;
  line: number;
  direction: Direction;
  model_prob: number;
  implied_prob: number;
  ev_pct: number;
  kelly_fraction: number;
  mean_stat: number;
  sample_size: number;
  confidence_interval: [number, number];
  sportsbook: string;
  american_odds: number;
}

export interface ArbitrageAlert {
  id: string;
  player: string;
  sport: ModelSport;
  prop_type: PropType;
  line: number;
  book_a: string;
  book_b: string;
  odds_a: number;
  odds_b: number;
  arb_pct: number;
  profit_per_100: number;
  detected_at: string;
  expires_estimate: string;
}

export interface MarketTicker {
  label: string;
  value: string;
  change: number; // + or -
  sport: Sport;
}
