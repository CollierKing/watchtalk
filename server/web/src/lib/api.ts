// MARK: - Types (the Python server's JSON: call_quality.py, targets.py, dashboard.py)

export const FILTER_NAMES = ["profile", "server_sha", "model", "route"] as const;
export type FilterName = (typeof FILTER_NAMES)[number];
export type Filters = Partial<Record<FilterName, string>>;

export interface Verdict {
  judged: boolean;
  /** Null without a target, or when not judged. */
  met: boolean | null;
  /** Null without a baseline to compare with. */
  flagged: boolean | null;
}

export interface TurnCounts {
  model_turns: number;
  answered: number;
  cut_off: number;
  false_cancels: number;
  unanswered: number;
  unfinished: number;
  tool_calls: number;
  tool_errors: number;
  agent_errors: number;
}

export interface Totals {
  sessions: number;
  turns: TurnCounts;
  answer_rate: number | null;
  reply_count: number;
  replies_missing: number;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
}

export interface Judged {
  answer_verdict: Verdict;
  p90_verdict: Verdict;
}

export interface Week extends Totals, Judged {
  week: string;
  end: string;
}

export interface Targets {
  min_week_turns: number;
  watch: { p90_ms: number; p90_flag_ms: number; answer_pct: number; answer_flag_points: number };
  benchmark: {
    fixtures: string[];
    answer_pct: number;
    p90_ms: number;
    p90_flag_ms: number;
    baseline_batch: string;
    baseline_p90_ms: Record<string, number>;
    nearby_voices_fixture: string;
    nearby_voices_flag_pct: number;
  };
}

/** The running server: `version` from its pyproject.toml, `commit` as in the `server_sha` filter. */
export interface ServerAbout {
  version: string;
  commit: string;
}

interface Shared {
  targets: Targets;
  /** The owner's zone from the settings; null: the server's own. */
  time_zone: string | null;
}

/** The first Watch call on another server commit or Watch app version. */
export interface Release {
  kind: "server" | "watch";
  value: string;
  session_id: string;
  started: string;
  /** Local date and Monday of the week, in the owner's zone. */
  day: string;
  week: string;
}

export interface WeeksData extends Shared {
  weeks: Week[];
  releases: Release[];
  baseline: {
    answer: { week: string; answer_rate: number } | null;
    p90: { week: string; p90_ms: number } | null;
  };
}

export interface CallRow {
  session_id: string;
  started: string;
  source: string;
  duration_s: number | null;
  turns: TurnCounts;
  answer_rate: number | null;
  reply_count: number;
  /** Null when the run does not hold every reply's time. */
  replies_ms: number[] | null;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
  end_reason: string | null;
  ended_by: string | null;
  imported: boolean;
  profile: string;
  server_sha: string;
  model: string;
  route: string;
}

export interface CallsData extends Shared {
  calls: CallRow[];
  total: number;
  filters: Record<FilterName, string[]>;
}

/** Where the time went: p50 and p90 of each stage value over the turns, in report order. */
export type Stages = Record<string, { p50: number; p90: number }>;

export interface CallDetail extends CallRow {
  replies_in_order: boolean;
  tags: Record<string, string>;
  metrics: Record<string, number>;
  watch: Record<string, number | string>;
  /** Empty for older calls. */
  stages: Stages;
}

export interface CallData extends Shared {
  call: CallDetail;
}

export interface Fixture extends Totals, Judged {
  fixture: string;
  sessions_without_turns: number;
  /** Pooled over the fixture's turns; empty for older batches. */
  stages: Stages;
}

export interface Batch {
  batch: string;
  started: string;
  sessions: number;
  server_sha: string[];
  model: string[];
  profile: string[];
  fixtures: Fixture[];
}

export interface BenchmarkData extends Shared {
  batches: Batch[];
}

export interface SettingsData {
  notes_file: string | null;
  notes_file_gone: boolean;
  healthsync_url: string | null;
  healthsync_token_set: boolean;
  time_zone: string | null;
  time_zones: string[];
  weather_place: string | null;
  weather_days: string;
  weather_units: string;
  tools: { name: string; enabled: boolean }[];
  /** The phrase spoken as soon as a call connects, and whether this profile speaks one. */
  acknowledgment_on: boolean;
  acknowledgment_phrase: string;
  acknowledgment_default: string;
  acknowledgment_max_length: number;
  acknowledgment_available: boolean;
  /** The chore sheet: spreadsheet ID and A1 ranges; whether `.env` has the Google sign-in. */
  chores_sheet: string | null;
  chores_list_range: string | null;
  chores_log_range: string | null;
  chores_cadence_range: string | null;
  chores_sign_in_set: boolean;
  /** Call timing in ms: saved values (null: the default), the defaults (empty: no turn detection), the ranges. */
  turn_wait_ms: number | null;
  cue_after_ms: number | null;
  unheard_timeout_ms: number | null;
  timing_defaults: Partial<Record<TimingField, number>>;
  timing_ranges: Record<TimingField, [number, number]>;
  eluvix_url: string | null;
  eluvix_key_set: boolean;
  eluvix_env_set: boolean;
  eluvix_tier: string;
  eluvix_tiers: string[];
  eluvix_memory_on: boolean;
}

export interface EluvixStatusData {
  configured: boolean;
  reachable: boolean;
  url: string;
  tier: string;
  memory_on: boolean;
  model_count: number;
  chosen_upstream: string | null;
  chosen_model: string | null;
  local_zero_cost: boolean | null;
  memory_provider: string | null;
  error: string | null;
}

export type TimingField = "turn_wait_ms" | "cue_after_ms" | "unheard_timeout_ms";

/** The voice recordings panel: calls left to record and what is stored. */
export interface RecordingsData {
  record_calls: number;
  max_record_calls: number;
  recording_now: boolean;
  folder: string;
  calls: number;
  segments: number;
  bytes: number;
}

/** One meal's window: local HH:MM; its check runs at `end`. */
export interface MealWindow {
  meal: string;
  start: string;
  end: string;
}

/** What a scheduled call rings for; the server decides it from your data. */
export type CallCondition = "always" | "meal_not_logged" | "no_workout" | "chore_due";

/**
 * One scheduled call. `times` drive every condition but `meal_not_logged`, whose checks run at the
 * end of each of its `windows`. `{meal}`, `{days}` and `{chore}` in the texts are filled in when WatchTalk rings.
 * A new call has no `id` until it is saved.
 */
export interface ScheduledCall {
  id: string | null;
  name: string;
  enabled: boolean;
  weekdays: number[];
  condition: CallCondition;
  times: string[];
  windows: MealWindow[];
  days: number;
  chore: string;
  caller: string;
  prompt: string;
  voicemail: string;
}

/** One check's result, newest first in the history; `rule` is the call's id. */
export interface CheckInResult {
  at: string;
  rule: string;
  check: string;
  day: string;
  result: string;
  detail?: string;
}

/** The scheduled calls panel: the calls, each one's last result and next check, and recent results. */
export interface CheckInsData {
  calls: ScheduledCall[];
  status: Record<string, { last: CheckInResult | null; next: string | null }>;
  history: CheckInResult[];
  /** Each result code in the page's words. */
  results: Record<string, string>;
  conditions: { id: CallCondition; label: string; placeholders: string[] }[];
  meals: string[];
  healthsync: boolean;
  chores: boolean;
  time_zone: string;
  max_calls: number;
  max_times: number;
  max_name_length: number;
  max_text_length: number;
  workout_days_range: [number, number];
  /** Only in the answer to Ring now. */
  result?: string;
}

export interface SettingsForm {
  notes_file: string;
  healthsync_url: string;
  healthsync_token: string;
  clear_healthsync_token: boolean;
  time_zone: string;
  weather_place: string;
  weather_days: string;
  weather_units: string;
  tools: string[];
  acknowledgment_on: boolean;
  acknowledgment_phrase: string;
  chores_sheet: string;
  chores_list_range: string;
  chores_log_range: string;
  chores_cadence_range: string;
  /** Call timing in seconds, as typed; empty for the default. */
  timing: Record<TimingField, string>;
  eluvix_url: string;
  eluvix_api_key: string;
  clear_eluvix_api_key: boolean;
  eluvix_tier: string;
  eluvix_memory_on: boolean;
}

/** What the page saves: the form, with the timing in whole milliseconds (null: the default). */
export type SettingsPayload = Omit<SettingsForm, "timing"> & Record<TimingField, number | null>;

// MARK: - Client

const BASE = "/api/dashboard";

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      ...init,
      headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}) },
    });
  } catch {
    throw new ApiError(0, "The WatchTalk server is not answering.");
  }
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { error?: string } | null;
    throw new ApiError(response.status, body?.error ?? `The server answered with HTTP ${response.status}.`);
  }
  return (await response.json()) as T;
}

/** Only a request that got no answer is worth sending again at once. */
export function mayRetry(error: unknown): boolean {
  return !(error instanceof ApiError) || error.status === 0;
}

const query = (values: Record<string, string | number | undefined>) => {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value !== undefined && value !== "") params.set(key, String(value));
  const text = params.toString();
  return text ? `?${text}` : "";
};

export const api = {
  server: () => request<ServerAbout>("/server"),
  weeks: (filters: Filters) => request<WeeksData>(`/weeks${query(filters)}`),
  calls: (filters: Filters, limit: number) => request<CallsData>(`/calls${query({ ...filters, limit })}`),
  call: (id: string) => request<CallData>(`/calls/${encodeURIComponent(id)}`),
  benchmark: () => request<BenchmarkData>("/benchmark"),
  settings: () => request<SettingsData>("/settings"),
  saveSettings: (payload: SettingsPayload) => request<SettingsData>("/settings", { method: "PUT", body: JSON.stringify(payload) }),
  recordings: () => request<RecordingsData>("/recordings"),
  setRecordCalls: (calls: number) => request<RecordingsData>("/recordings", { method: "PUT", body: JSON.stringify({ record_calls: calls }) }),
  deleteRecordings: () => request<RecordingsData>("/recordings", { method: "DELETE" }),
  checkIns: () => request<CheckInsData>("/check-ins"),
  saveCheckIns: (calls: ScheduledCall[]) =>
    request<CheckInsData>("/check-ins", { method: "PUT", body: JSON.stringify({ version: 2, calls }) }),
  ringCheckIn: (callId: string) => request<CheckInsData>(`/check-ins/${encodeURIComponent(callId)}/ring`, { method: "POST" }),
  eluvixStatus: () => request<EluvixStatusData>("/eluvix/status"),
};
