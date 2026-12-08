import type { ChatMessage, ChatStep, ChatThread, ChatTurn, ThreadOrigin } from "./chat-api.ts";
import { formatCount, formatSeconds, words } from "./format.ts";

// MARK: - Dates

/** An instant's local date as `2026-12-04`, in the owner's zone or else the browser's. */
export function localDay(instant: string, timeZone?: string | null): string {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-US", { timeZone: timeZone ?? undefined, year: "numeric", month: "2-digit", day: "2-digit" })
      .formatToParts(new Date(instant))
      .map((part) => [part.type, part.value]),
  );
  return `${parts["year"]}-${parts["month"]}-${parts["day"]}`;
}

const dayDate = (day: string) => new Date(`${day}T12:00:00Z`);

/** `Today`, `Yesterday`, `Thursday, December 3`, with the year when it is not `today`'s. */
export function dayLabel(day: string, today: string): string {
  if (day === today) return "Today";
  const yesterday = new Date(dayDate(today).getTime() - 86_400_000).toISOString().slice(0, 10);
  if (day === yesterday) return "Yesterday";
  const sameYear = day.slice(0, 4) === today.slice(0, 4);
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "UTC",
    weekday: "long",
    month: "long",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
  }).format(dayDate(day));
}

export function timeLabel(instant: string, timeZone?: string | null): string {
  return new Intl.DateTimeFormat("en-US", { timeZone: timeZone ?? undefined, hour: "numeric", minute: "2-digit" }).format(new Date(instant));
}

/** `2026-12` as `December 2026`. */
export function monthLabel(month: string): string {
  return new Intl.DateTimeFormat("en-US", { timeZone: "UTC", month: "long", year: "numeric" }).format(dayDate(`${month}-01`));
}

/** A week's Monday as `Week of Nov 30`. */
export function weekLabel(monday: string): string {
  return `Week of ${new Intl.DateTimeFormat("en-US", { timeZone: "UTC", month: "short", day: "numeric" }).format(dayDate(monday))}`;
}

/** `Dec 3`, or `Today` and `Yesterday`, for a thread in the list. */
export function threadDay(thread: ChatThread, today: string, timeZone?: string | null): string {
  const day = localDay(thread.updated, timeZone);
  if (day === today) return timeLabel(thread.updated, timeZone);
  const label = dayLabel(day, today);
  if (label === "Yesterday") return label;
  return new Intl.DateTimeFormat("en-US", { timeZone: "UTC", month: "short", day: "numeric" }).format(dayDate(day));
}

// MARK: - Thread

export type ThreadItem = { kind: "day"; key: string; label: string } | { kind: "message"; key: string; message: ChatMessage };

/** The messages with a day line where the date changes. */
export function threadItems(messages: ChatMessage[], today: string, timeZone?: string | null): ThreadItem[] {
  const items: ThreadItem[] = [];
  let day: string | null = null;
  for (const message of messages) {
    const messageDay = localDay(message.at, timeZone);
    if (messageDay !== day) {
      items.push({ kind: "day", key: `day-${messageDay}-${message.id}`, label: dayLabel(messageDay, today) });
      day = messageDay;
    }
    items.push({ kind: "message", key: `message-${message.id}`, message });
  }
  return items;
}

const TITLE_WORDS = 7;

/** A thread's name: its title, else the ring's title, else the start of its first message. */
export function threadTitle(thread: ChatThread | undefined): string {
  if (!thread) return "New chat";
  if (thread.title) return thread.title;
  if (thread.caller) return thread.caller;
  const words = (thread.opening ?? "").split(/\s+/).filter(Boolean);
  if (!words.length) return ORIGINS[thread.origin];
  return words.length > TITLE_WORDS ? `${words.slice(0, TITLE_WORDS).join(" ")}…` : words.join(" ");
}

const ORIGINS: Record<ThreadOrigin, string> = {
  chat: "Chat",
  watch: "You called",
  ring: "WatchTalk called",
  voicemail: "Voicemail",
};

/** How a thread started, as the list says it. */
export const originLabel = (origin: ThreadOrigin) => ORIGINS[origin];

/** `3 min`, `45 s`, `1 h 5 min`. */
export function durationLabel(seconds: number): string {
  if (seconds < 60) return `${Math.max(Math.round(seconds), 0)} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

/** What an event line in a thread says. */
export function eventText(message: ChatMessage): string {
  const meta = message.meta ?? {};
  switch (message.text) {
    case "call_started": {
      const caller = typeof meta["caller"] === "string" && meta["caller"] ? `: ${meta["caller"]}` : "";
      if (meta["origin"] === "ring") return `WatchTalk called${caller}`;
      if (meta["origin"] === "callback") return "You called back";
      if (meta["origin"] === "thread") return "WatchTalk called you from this chat";
      return "You called WatchTalk";
    }
    case "call_ended":
      return typeof meta["duration_s"] === "number" ? `Call ended after ${durationLabel(meta["duration_s"])}` : "Call ended";
    case "missed_call":
      return meta["from"] === "thread" ? "Missed call" : "Missed call. WatchTalk left a voicemail";
    default:
      return message.text;
  }
}

// MARK: - Search

const MATCH_START = "\u0002";
const MATCH_END = "\u0003";

/** A snippet as plain and matched pieces; the server marks a match with \u0002 and \u0003. */
export function snippetParts(snippet: string): { text: string; match: boolean }[] {
  const parts: { text: string; match: boolean }[] = [];
  let match = false;
  let text = "";
  for (const char of snippet) {
    if (char === MATCH_START || char === MATCH_END) {
      if (text) parts.push({ text, match });
      text = "";
      match = char === MATCH_START;
    } else {
      text += char;
    }
  }
  if (text) parts.push({ text, match });
  return parts;
}

// MARK: - Turns

/** Replaces the step with the same number, or adds it. */
export function withStep(steps: ChatStep[], step: ChatStep): ChatStep[] {
  const index = steps.findIndex((s) => s.seq === step.seq);
  if (index < 0) return [...steps, step].sort((a, b) => a.seq - b.seq);
  return steps.map((s, i) => (i === index ? step : s));
}

/** A step as the page names it. */
export function stepName(step: ChatStep): string {
  return step.kind === "model" ? "Model" : words(step.name);
}

const OUTCOMES: Record<string, string> = {
  ok: "Done",
  invalid_args: "Wrong arguments",
  input_error: "Refused",
  unavailable: "Unavailable",
  error: "Failed",
  timeout: "Timed out",
  stopped: "Stopped",
};

export function stepOutcome(step: ChatStep): string {
  if (step.outcome === null) return "Running";
  return OUTCOMES[step.outcome] ?? step.outcome;
}

export const stepFailed = (step: ChatStep) => step.outcome !== null && step.outcome !== "ok";

/** Each step's share of the turn's time, for the bar under a reply; a step still running gets none. */
export function stepShares(steps: ChatStep[]): { step: ChatStep; share: number }[] {
  const total = steps.reduce((sum, step) => sum + (step.ms ?? 0), 0);
  return steps.map((step) => ({ step, share: total > 0 ? (step.ms ?? 0) / total : 0 }));
}

/** How a turn ended, when it is worth saying. */
export function turnNote(turn: ChatTurn): string | null {
  const outcome = turn.outcome ?? "";
  if (outcome === "stopped") return "Stopped";
  if (outcome === "interrupted") return "Cut off by a server restart";
  if (outcome === "barge_in") return "You spoke over it";
  if (outcome === "no_answer") return "No answer";
  if (outcome.startsWith("error:")) return `Failed (${outcome.slice(6)})`;
  return null;
}

/** The numbers shown under a reply, in reading order. */
export function turnFacts(turn: ChatTurn): { label: string; value: string }[] {
  const stats = turn.stats;
  const facts: { label: string; value: string }[] = [];
  if (stats.first_text_ms !== undefined) facts.push({ label: "First word", value: formatSeconds(stats.first_text_ms) });
  const total = stats.ms ?? turn.ms;
  if (total !== undefined && total !== null) facts.push({ label: "Total", value: formatSeconds(total) });
  if (stats.model_calls !== undefined) facts.push({ label: "Model calls", value: formatCount(stats.model_calls) });
  if (stats.tool_calls) facts.push({ label: "Tools", value: formatCount(stats.tool_calls) });
  if (stats.input_tokens !== undefined || stats.output_tokens !== undefined) {
    facts.push({ label: "Tokens", value: `${formatCount(stats.input_tokens ?? 0)} in, ${formatCount(stats.output_tokens ?? 0)} out` });
  }
  if (stats.tokens_per_s !== undefined) facts.push({ label: "Speed", value: `${stats.tokens_per_s} tokens/s` });
  return facts;
}

/** A model call's numbers, for its row in the details. */
export function modelFacts(stats: Record<string, number> | null): { label: string; value: string }[] {
  if (!stats) return [];
  const facts: { label: string; value: string }[] = [];
  const add = (key: string, label: string, format: (value: number) => string) => {
    const value = stats[key];
    if (value !== undefined) facts.push({ label, value: format(value) });
  };
  add("ttft_ms", "First token", formatSeconds);
  add("input_tokens", "Prompt", (v) => `${formatCount(v)} tokens`);
  add("output_tokens", "Reply", (v) => `${formatCount(v)} tokens`);
  add("prompt_eval_ms", "Reading prompt", formatSeconds);
  add("eval_ms", "Writing", formatSeconds);
  add("load_ms", "Loading model", formatSeconds);
  add("tool_calls", "Tool calls", formatCount);
  return facts;
}

/** A tool's arguments, pretty-printed. */
export function argsText(args: unknown): string {
  if (args === null || args === undefined) return "";
  if (typeof args === "object" && Object.keys(args).length === 0) return "No arguments";
  return JSON.stringify(args, null, 2);
}
