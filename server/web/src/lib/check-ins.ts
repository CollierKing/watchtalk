import type { CallCondition, CheckInResult, CheckInsData, MealWindow, ScheduledCall } from "./api.ts";

// MARK: - Scheduled calls

/** Monday is 0, as the server counts. */
export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;

const CLOCK = /^([01]\d|2[0-3]):[0-5]\d$/;

/** The windows a call gets when it starts checking meals. */
export const DEFAULT_WINDOWS: MealWindow[] = [
  { meal: "breakfast", start: "07:00", end: "10:00" },
  { meal: "lunch", start: "11:30", end: "14:00" },
  { meal: "dinner", start: "17:30", end: "20:30" },
];

type Limits = Pick<CheckInsData, "max_times" | "max_name_length" | "max_text_length" | "workout_days_range" | "meals" | "max_calls">;

/** A new call: a reminder every day at 09:00, with its texts still to write. */
export function newCall(): ScheduledCall {
  return {
    id: null,
    name: "New call",
    enabled: true,
    weekdays: [0, 1, 2, 3, 4, 5, 6],
    condition: "always",
    times: ["09:00"],
    windows: [],
    days: 3,
    chore: "",
    caller: "Reminder",
    prompt: "",
    voicemail: "",
  };
}

/** The call checking something else: a meal call gets windows, any other call a time if it has none. */
export function withCondition(call: ScheduledCall, condition: CallCondition): ScheduledCall {
  if (condition === "meal_not_logged") return { ...call, condition, windows: call.windows.length ? call.windows : DEFAULT_WINDOWS };
  return { ...call, condition, times: call.times.length ? call.times : ["09:00"] };
}

/** Turns a weekday on or off, keeping the list in order. */
export function toggleWeekday(days: number[], day: number, on: boolean): number[] {
  const set = new Set(days);
  if (on) set.add(day);
  else set.delete(day);
  return [...set].sort((a, b) => a - b);
}

/** "Every day", "Weekdays", "Weekends", "No days", or the days by name. */
export function weekdaysText(days: number[]): string {
  const key = [...days].sort((a, b) => a - b).join(",");
  if (key === "0,1,2,3,4,5,6") return "Every day";
  if (key === "0,1,2,3,4") return "Weekdays";
  if (key === "5,6") return "Weekends";
  if (!days.length) return "No days";
  return [...days].sort((a, b) => a - b).map((d) => WEEKDAYS[d]).join(", ");
}

/** When and why a call rings, in one line: "Every day at 09:00 and 21:00", "Weekdays when a meal goes unlogged". */
export function summary(call: ScheduledCall): string {
  const days = weekdaysText(call.weekdays);
  switch (call.condition) {
    case "meal_not_logged":
      return `${days}, when ${listed(call.windows.map((w) => w.meal), "or")} goes unlogged`;
    case "no_workout":
      return `${days} at ${listed(call.times)}, after ${call.days} ${call.days === 1 ? "day" : "days"} with no workout`;
    case "chore_due":
      return `${days} at ${listed(call.times)}, when ${call.chore ? call.chore : "a chore"} is due`;
    default:
      return `${days} at ${listed(call.times)}`;
  }
}

/** The first problem with one call, said as the page shows it; `null` when it can be saved. */
export function callError(call: ScheduledCall, limits: Limits): string | null {
  const who = call.name.trim() ? `“${call.name.trim()}”` : "A call";
  if (!call.name.trim() || call.name.length > limits.max_name_length) return `Give each call a name of 1 to ${limits.max_name_length} characters.`;
  if (call.condition === "meal_not_logged") {
    if (!call.windows.length) return `${who}: add a meal window.`;
    for (const window of call.windows) {
      if (!CLOCK.test(window.start) || !CLOCK.test(window.end)) return `${who}: give ${window.meal}'s window as times such as 14:00.`;
      if (window.start >= window.end) return `${who}: ${window.meal}'s window must end after it starts.`;
    }
    if (new Set(call.windows.map((w) => w.meal)).size !== call.windows.length) return `${who}: one window per meal.`;
  } else {
    if (!call.times.length || call.times.length > limits.max_times) return `${who}: give it 1 to ${limits.max_times} times a day.`;
    if (call.times.some((t) => !CLOCK.test(t))) return `${who}: give each time as a time such as 09:00.`;
    if (new Set(call.times).size !== call.times.length) return `${who}: each time only once.`;
  }
  const [low, high] = limits.workout_days_range;
  if (call.condition === "no_workout" && (!Number.isInteger(call.days) || call.days < low || call.days > high)) {
    return `${who}: the days must be a whole number from ${low} to ${high}.`;
  }
  for (const [what, text, max] of [
    ["caller title", call.caller, limits.max_name_length],
    ["prompt", call.prompt, limits.max_text_length],
    ["voicemail", call.voicemail, limits.max_text_length],
  ] as const) {
    if (!text.trim() || text.length > max || /[\n\r]/.test(text)) return `${who}: the ${what} must be one line of 1 to ${max} characters.`;
  }
  return null;
}

/** The first problem with any call, or with the list. */
export function callsError(calls: ScheduledCall[], limits: Limits): string | null {
  if (calls.length > limits.max_calls) return `At most ${limits.max_calls} scheduled calls.`;
  for (const call of calls) {
    const error = callError(call, limits);
    if (error) return error;
  }
  return null;
}

/** Placeholders a text uses that its condition does not fill: they would be spoken as written. */
export function unknownPlaceholders(text: string, allowed: string[]): string[] {
  return [...new Set([...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]!))].filter((name) => !allowed.includes(name));
}

/** A result as one line: "Lunch: Rang", "09:00: Rang", or "HealthSync could not be read (…)". */
export function resultLine(entry: CheckInResult, results: Record<string, string>): string {
  const text = results[entry.result] ?? entry.result;
  const time = /^t(\d{2})(\d{2})$/.exec(entry.check);
  const what = time ? `${time[1]}:${time[2]}: ` : /^(breakfast|lunch|dinner|snack)$/.test(entry.check) ? `${capitalized(entry.check)}: ` : "";
  return `${what}${text}${entry.detail ? ` (${entry.detail})` : ""}`;
}

/** "Mon 14:00" for an ISO time with its offset, in that offset's own clock. */
export function checkTimeText(iso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(iso);
  if (!match) return iso;
  const [, y, m, d, hh, mm] = match;
  const weekday = (new Date(Date.UTC(Number(y), Number(m) - 1, Number(d))).getUTCDay() + 6) % 7;
  return `${WEEKDAYS[weekday]} ${hh}:${mm}`;
}

function listed(items: string[], last = "and"): string {
  if (items.length <= 1) return items[0] ?? "";
  return `${items.slice(0, -1).join(", ")} ${last} ${items.at(-1)}`;
}

function capitalized(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}
