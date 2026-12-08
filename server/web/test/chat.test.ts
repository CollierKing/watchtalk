import { describe, expect, it } from "vitest";
import { parseEvent, type ChatMessage, type ChatStep, type ChatThread, type ChatTurn } from "../src/lib/chat-api.ts";
import {
  argsText,
  dayLabel,
  durationLabel,
  eventText,
  localDay,
  modelFacts,
  monthLabel,
  snippetParts,
  threadTitle,
  stepShares,
  threadItems,
  turnFacts,
  turnNote,
  weekLabel,
  withStep,
} from "../src/lib/chat.ts";

// MARK: - Chat

const message = (id: number, at: string, thread: number, role: ChatMessage["role"] = "user"): ChatMessage => ({
  id, at, role, text: `m${id}`, thread_id: thread, source: "typed", meta: null, turn: null,
});

const event = (text: string, meta: ChatMessage["meta"]): ChatMessage => ({ ...message(1, "", 1, "event"), text, source: null, meta });

const thread = (changes: Partial<ChatThread>): ChatThread => ({
  id: 1, origin: "chat", caller: null, started: "", updated: "", count: 1, title: null, summary: null, opening: null,
  state: "done", call: null, ...changes,
});

const step = (seq: number, kind: ChatStep["kind"], ms: number | null, outcome: string | null = "ok"): ChatStep => ({
  seq, kind, name: kind === "model" ? "model" : "log_meal", args: {}, result: null, outcome, ms, stats: null,
});

const turn = (changes: Partial<ChatTurn>): ChatTurn => ({
  id: 1, started: "", ended: "", ms: 2300, outcome: "answered", stats: {}, trace: null, steps: [], ...changes,
});

describe("dates", () => {
  it("takes the day in the owner's zone", () => {
    expect(localDay("2026-12-04T03:00:00Z", "America/Chicago")).toBe("2026-12-03");
    expect(localDay("2026-12-04T03:00:00Z", "UTC")).toBe("2026-12-04");
  });

  it("names days near today and dates further away", () => {
    expect(dayLabel("2026-12-04", "2026-12-04")).toBe("Today");
    expect(dayLabel("2026-12-03", "2026-12-04")).toBe("Yesterday");
    expect(dayLabel("2026-11-30", "2026-12-04")).toBe("Monday, November 30");
    expect(dayLabel("2025-11-30", "2026-12-04")).toBe("Sunday, November 30, 2025");
    expect(dayLabel("2026-12-31", "2027-01-01")).toBe("Yesterday");
  });

  it("names months and weeks", () => {
    expect(monthLabel("2026-12")).toBe("December 2026");
    expect(weekLabel("2026-11-30")).toBe("Week of Nov 30");
  });
});

describe("thread", () => {
  it("puts a day line where the date changes", () => {
    const items = threadItems(
      [message(1, "2026-12-03T15:00:00Z", 1), message(2, "2026-12-03T15:01:00Z", 1, "assistant"), message(3, "2026-12-04T15:00:00Z", 1)],
      "2026-12-04",
      "UTC",
    );
    expect(items.map((item) => (item.kind === "day" ? item.label : `m${item.message.id}`))).toEqual(["Yesterday", "m1", "m2", "Today", "m3"]);
  });

  it("names a thread by its title, the ring's title, or its first words", () => {
    expect(threadTitle(thread({ title: "Breakfast", caller: "Lunch check-in" }))).toBe("Breakfast");
    expect(threadTitle(thread({ caller: "Lunch check-in", opening: "Hi" }))).toBe("Lunch check-in");
    expect(threadTitle(thread({ opening: "What did I have for breakfast on Tuesday morning?" }))).toBe("What did I have for breakfast on…");
    expect(threadTitle(thread({ origin: "watch" }))).toBe("You called");
    expect(threadTitle(undefined)).toBe("New chat");
  });

  it("says what happened on a call", () => {
    expect(eventText(event("call_started", { origin: "ring", caller: "Lunch check-in" }))).toBe("WatchTalk called: Lunch check-in");
    expect(eventText(event("call_started", { origin: "watch" }))).toBe("You called WatchTalk");
    expect(eventText(event("call_started", { origin: "thread" }))).toBe("WatchTalk called you from this chat");
    expect(eventText(event("call_ended", { duration_s: 185 }))).toBe("Call ended after 3 min");
    expect(eventText(event("missed_call", { from: "thread" }))).toBe("Missed call");
    expect(eventText(event("missed_call", { voicemail_id: "V" }))).toBe("Missed call. WatchTalk left a voicemail");
    expect(durationLabel(42)).toBe("42 s");
    expect(durationLabel(3900)).toBe("1 h 5 min");
  });
});

describe("search", () => {
  it("splits a snippet into plain and matched pieces", () => {
    expect(snippetParts("I had \u0002oats\u0003 and \u0002oat\u0003milk")).toEqual([
      { text: "I had ", match: false },
      { text: "oats", match: true },
      { text: " and ", match: false },
      { text: "oat", match: true },
      { text: "milk", match: false },
    ]);
  });
});

describe("turns", () => {
  it("replaces a step by its number and keeps the order", () => {
    const running = [step(1, "model", 900), step(2, "tool", null, null)];
    expect(withStep(running, step(2, "tool", 80)).map((s) => s.outcome)).toEqual(["ok", "ok"]);
    expect(withStep([step(2, "tool", 80)], step(1, "model", 900)).map((s) => s.seq)).toEqual([1, 2]);
  });

  it("shares the bar by time", () => {
    expect(stepShares([step(1, "model", 300), step(2, "tool", 100)]).map((s) => s.share)).toEqual([0.75, 0.25]);
    expect(stepShares([step(1, "model", null, null)]).map((s) => s.share)).toEqual([0]);
  });

  it("lists a turn's numbers", () => {
    const facts = turnFacts(turn({ stats: { ms: 2300, first_text_ms: 420, model_calls: 2, tool_calls: 1, input_tokens: 1240, output_tokens: 86, tokens_per_s: 38.2, model_ms: 2000, tool_ms: 80 } }));
    expect(facts).toEqual([
      { label: "First word", value: "0.42 s" },
      { label: "Total", value: "2.3 s" },
      { label: "Model calls", value: "2" },
      { label: "Tools", value: "1" },
      { label: "Tokens", value: "1,240 in, 86 out" },
      { label: "Speed", value: "38.2 tokens/s" },
    ]);
    expect(modelFacts({ ttft_ms: 400, input_tokens: 900 })).toEqual([
      { label: "First token", value: "0.4 s" },
      { label: "Prompt", value: "900 tokens" },
    ]);
  });

  it("says how a turn ended only when it did not answer", () => {
    expect(turnNote(turn({}))).toBeNull();
    expect(turnNote(turn({ outcome: "stopped" }))).toBe("Stopped");
    expect(turnNote(turn({ outcome: "barge_in" }))).toBe("You spoke over it");
    expect(turnNote(turn({ outcome: "error:TimeoutError" }))).toBe("Failed (TimeoutError)");
  });

  it("shows arguments", () => {
    expect(argsText({})).toBe("No arguments");
    expect(argsText({ items: ["oats"] })).toBe('{\n  "items": [\n    "oats"\n  ]\n}');
  });
});

describe("events", () => {
  it("parses a server-sent event and skips pings", () => {
    expect(parseEvent('event: text\ndata: {"text":"Hi"}')).toEqual({ event: "text", data: { text: "Hi" } });
    expect(parseEvent(": ping")).toBeNull();
  });
});
