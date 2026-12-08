import type { RecordingsData, SettingsData, SettingsForm, SettingsPayload, TimingField } from "./api.ts";
import { formatBytes, formatCount } from "./format.ts";

// MARK: - Weather choices

/** The values the server accepts (`tool_settings.py`), in the words of the page. */
export const WEATHER_DAYS = [
  { value: "today_and_next_3_days", label: "Today and the next 3 days" },
  { value: "today", label: "Today only" },
  { value: "next_3_days", label: "The next 3 days only" },
];
export const WEATHER_UNITS = [
  { value: "fahrenheit", label: "Fahrenheit, mph" },
  { value: "celsius", label: "Celsius, km/h" },
];

export const ELUVIX_TIER_LABELS: Record<string, string> = {
  auto: "Auto ($0.00 local first)",
  "eluvix/fast-local": "Fast local ($0.00)",
  "eluvix/code-specialist": "Code specialist",
  "eluvix/heavy-reasoning": "Heavy reasoning",
  "eluvix/frontier-verified": "Frontier verified",
};

export function eluvixTierItems(tiers: string[]) {
  return tiers.map((value) => ({ value, label: ELUVIX_TIER_LABELS[value] ?? value }));
}

// MARK: - Settings form

/** The form as it opens: the saved values, an empty token field (which keeps the saved token). */
export function formFromSettings(data: SettingsData): SettingsForm {
  return {
    notes_file: data.notes_file ?? "",
    healthsync_url: data.healthsync_url ?? "",
    healthsync_token: "",
    clear_healthsync_token: false,
    time_zone: data.time_zone ?? "",
    weather_place: data.weather_place ?? "",
    weather_days: data.weather_days,
    weather_units: data.weather_units,
    tools: data.tools.filter((tool) => tool.enabled).map((tool) => tool.name),
    acknowledgment_on: data.acknowledgment_on,
    acknowledgment_phrase: data.acknowledgment_phrase,
    chores_sheet: data.chores_sheet ?? "",
    chores_list_range: data.chores_list_range ?? "",
    chores_log_range: data.chores_log_range ?? "",
    chores_cadence_range: data.chores_cadence_range ?? "",
    timing: {
      turn_wait_ms: secondsText(data.turn_wait_ms),
      cue_after_ms: secondsText(data.cue_after_ms),
      unheard_timeout_ms: secondsText(data.unheard_timeout_ms),
    },
    eluvix_url: data.eluvix_url ?? "",
    eluvix_api_key: "",
    clear_eluvix_api_key: false,
    eluvix_tier: data.eluvix_tier ?? "auto",
    eluvix_memory_on: data.eluvix_memory_on ?? true,
  };
}

// MARK: - Call timing

export const TIMING_FIELDS: TimingField[] = ["turn_wait_ms", "cue_after_ms", "unheard_timeout_ms"];

/** Milliseconds as the page shows them, in seconds; empty for the default. */
export function secondsText(ms: number | null | undefined): string {
  return ms == null ? "" : String(ms / 1000);
}

/** Seconds as typed, in whole milliseconds: null when empty (the default), undefined when not a number. */
export function msFromSeconds(typed: string): number | null | undefined {
  const text = typed.trim();
  if (!text) return null;
  if (!/^\d+(\.\d*)?$|^\.\d+$/.test(text)) return undefined;
  return Math.round(Number(text) * 1000);
}

/** Why a typed timing value cannot be saved, or null. The slow-turn line also takes 0 (off). */
export function timingError(field: TimingField, typed: string, range: [number, number]): string | null {
  const ms = msFromSeconds(typed);
  const [low, high] = range;
  const span = `${field === "cue_after_ms" ? "0 (off) or " : ""}${low / 1000} to ${high / 1000} seconds`;
  if (ms === undefined) return `A number of seconds: ${span}.`;
  if (ms === null || (field === "cue_after_ms" && ms === 0)) return null;
  return ms < low || ms > high ? `From ${span}.` : null;
}

/** The form as the server takes it. Call only when no timing field has an error. */
export function settingsPayload(form: SettingsForm): SettingsPayload {
  const { timing, ...rest } = form;
  return {
    ...rest,
    turn_wait_ms: msFromSeconds(timing.turn_wait_ms) ?? null,
    cue_after_ms: msFromSeconds(timing.cue_after_ms) ?? null,
    unheard_timeout_ms: msFromSeconds(timing.unheard_timeout_ms) ?? null,
  };
}

// MARK: - Voice recordings

const plural = (count: number, one: string, many: string) => `${formatCount(count)} ${count === 1 ? one : many}`;

/** What is stored, in one line. */
export function storedLine(data: RecordingsData): string {
  if (data.calls === 0) return "No recordings are stored.";
  return `${plural(data.calls, "call", "calls")}, ${plural(data.segments, "segment", "segments")}, ${formatBytes(data.bytes)}`;
}

/** The calls to record as typed, when it is a whole number the server accepts; else null. */
export function callsToRecord(typed: string, max: number): number | null {
  if (!/^\d+$/.test(typed.trim())) return null;
  const calls = Number(typed);
  return calls >= 1 && calls <= max ? calls : null;
}

export const callsLeft = (calls: number) => (calls ? `${plural(calls, "call", "calls")} left` : "Off");

export const watchCalls = (calls: number) => plural(calls, "Watch call", "Watch calls");
