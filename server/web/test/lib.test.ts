import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { ApiError, api, mayRetry, type Batch, type Fixture, type Release, type SettingsData, type Targets, type Verdict, type Week, type WeeksData } from "../src/lib/api.ts";
import { answerRateOption, msScale, releaseMarks, replyTimeOption, tooltipHtml, weekBounds, type ChartTheme } from "../src/lib/chart-options.ts";
import { filterLabel, formatBytes, formatDate, formatDateTime, formatDuration, formatMs, formatRate, formatSeconds, formatWeek, watchValue, words } from "../src/lib/format.ts";
import { queryKeys } from "../src/lib/query-keys.ts";
import {
  callsLeft,
  callsToRecord,
  formFromSettings,
  msFromSeconds,
  settingsPayload,
  storedLine,
  timingError,
  watchCalls,
} from "../src/lib/settings-form.ts";
import { batchHeadline, lastJudged, outcome, weekHeadline } from "../src/lib/verdict.ts";
import { callReleases, isNewCommit, releaseDays, releaseName, weekReleases } from "../src/lib/releases.ts";
import { glossary } from "../src/lib/glossary.ts";
import { segments, stageName, stageRows, stageUnit } from "../src/lib/stages.ts";
import { activeSection } from "../src/lib/scrollspy.ts";
import { callError, callsError, checkTimeText, newCall, resultLine, summary, toggleWeekday, unknownPlaceholders, weekdaysText, withCondition } from "../src/lib/check-ins.ts";
import type { ScheduledCall } from "../src/lib/api.ts";

// MARK: - Samples

const targets: Targets = {
  min_week_turns: 20,
  watch: { p90_ms: 2000, p90_flag_ms: 500, answer_pct: 95, answer_flag_points: 5 },
  benchmark: {
    fixtures: ["barge-in", "quiet-question", "tool-question"],
    answer_pct: 100,
    p90_ms: 2000,
    p90_flag_ms: 300,
    baseline_batch: "B",
    baseline_p90_ms: {},
    nearby_voices_fixture: "background-voices",
    nearby_voices_flag_pct: 70,
  },
};
const unjudged: Verdict = { judged: false, met: null, flagged: null };
const good: Verdict = { judged: true, met: true, flagged: false };
const bad: Verdict = { judged: true, met: false, flagged: true };

function week(start: string, more: Partial<Week> = {}): Week {
  return {
    week: start,
    end: start,
    sessions: 2,
    turns: { model_turns: 24, answered: 23, cut_off: 0, false_cancels: 1, unanswered: 0, unfinished: 0, tool_calls: 0, tool_errors: 0, agent_errors: 0 },
    answer_rate: 23 / 24,
    reply_count: 23,
    replies_missing: 0,
    p50_ms: 1200,
    p90_ms: 2600,
    max_ms: 4000,
    answer_verdict: good,
    p90_verdict: bad,
    ...more,
  };
}

const weeksData = (weeks: Week[]): WeeksData => ({ weeks, targets, releases: [], time_zone: null, baseline: { answer: null, p90: null } });
const theme: ChartTheme = { mode: "light", text: "#111", muted: "#666", grid: "#eee", axis: "#ccc", surface: "#fff", border: "#ddd", danger: "#a00", over: "#c60" };

// MARK: - Format

describe("format", () => {
  it("never rounds a miss away", () => {
    expect(formatRate(1)).toBe("100%");
    expect(formatRate(0.998)).toBe("99%");
    expect(formatRate(0.001)).toBe("1%");
    expect(formatRate(0)).toBe("0%");
    expect(formatRate(null)).toBe("–");
  });

  it("shows times, weeks and lengths", () => {
    expect(formatMs(2292)).toBe("2,292 ms");
    expect(formatMs(null)).toBe("–");
    expect(formatSeconds(2000)).toBe("2 s");
    expect(formatSeconds(1999)).toBe("1.99 s");
    expect(formatSeconds(1250)).toBe("1.25 s");
    expect(formatSeconds(100_000)).toBe("100 s");
    expect(formatSeconds(null)).toBe("–");
    expect(formatDate("2026-11-09")).toBe("11/09/26");
    expect(formatWeek("2026-12-28", "2027-01-03")).toBe("12/28 to 01/03/27");
    expect(formatDuration(59.4)).toBe("59 s");
    expect(formatDuration(152.4)).toBe("2 min 32 s");
    expect(formatDateTime("2026-11-24T20:05:00Z", "America/Chicago")).toBe("11/24/26 2:05 PM");
  });

  it("names values in plain words", () => {
    expect(words("stall_rebuilds")).toBe("Stall rebuilds");
    expect(words("ready_ms")).toBe("Ready (ms)");
    expect(watchValue("net_cellular", 0)).toBe("No");
    expect(watchValue("app_active_at_end", 1)).toBe("Yes");
    expect(watchValue("downlink_packets", 1800)).toBe("1,800");
    expect(filterLabel("route", "cloudflare_tunnel")).toBe("Cloudflare Tunnel");
    expect(filterLabel("server_sha", "unknown")).toBe("Not recorded");
  });
});

// MARK: - Verdicts

describe("verdicts", () => {
  it("has one outcome per verdict", () => {
    expect(outcome(unjudged)).toBe("unjudged");
    expect(outcome(good)).toBe("met");
    expect(outcome(bad)).toBe("missed");
    expect(outcome({ judged: true, met: null, flagged: true })).toBe("none");
  });

  it("says in one line how the week went", () => {
    const line = (more: Partial<Week>) => weekHeadline(week("2026-11-23", more), targets);
    expect(line({ p90_verdict: good })).toEqual({ tone: "good", text: "Both goals met" });
    expect(line({})).toEqual({ tone: "bad", text: "Goal missed: speed" });
    expect(line({ answer_verdict: bad, p90_verdict: good })).toEqual({ tone: "bad", text: "Goal missed: answering" });
    expect(line({ answer_verdict: bad })).toEqual({ tone: "bad", text: "Both goals missed" });
    expect(line({ p90_verdict: unjudged })).toEqual({ tone: "good", text: "The goal that can be judged is met" });
    const few = { answer_verdict: unjudged, p90_verdict: unjudged, turns: { ...week("x").turns, model_turns: 19 } };
    expect(line(few)).toEqual({ tone: "waiting", text: "Too early to judge: 1 more turn needed" });
  });

  it("finds the last week with a result", () => {
    const few = { answer_verdict: unjudged, p90_verdict: unjudged };
    const weeks = [week("2026-11-09"), week("2026-11-16", few), week("2026-11-23", few)];
    expect(lastJudged(weeks)?.week).toBe("2026-11-09");
    expect(lastJudged([week("2026-11-23", few)])).toBeUndefined();
  });

  it("says in one line how a batch went; nearby voices never fails it", () => {
    const entry = (fixture: string, more: Partial<Fixture> = {}): Fixture => ({ ...week("x"), fixture, sessions_without_turns: 0, stages: {}, p90_verdict: good, ...more });
    const batch = (fixtures: Fixture[]): Batch => ({ batch: "B", started: "", sessions: 1, server_sha: [], model: [], profile: [], fixtures });
    const all = targets.benchmark.fixtures.map((name) => entry(name));
    expect(batchHeadline(batch([...all, entry("background-voices", { answer_verdict: bad })]), targets)).toEqual({ tone: "good", text: "All tests passed" });
    expect(batchHeadline(batch([entry("barge-in", { p90_verdict: bad }), ...all.slice(1)]), targets)).toEqual({ tone: "bad", text: "1 of 3 tests failed" });
    // Goal met, but slower than the baseline: the owner's rule flags it, so it fails.
    const slower = entry("barge-in", { p90_verdict: { judged: true, met: true, flagged: true } });
    expect(batchHeadline(batch([slower, ...all.slice(1)]), targets).tone).toBe("bad");
    expect(batchHeadline(batch(all.slice(1)), targets)).toEqual({ tone: "waiting", text: "2 of 3 tests run, all passed" });
  });
});

describe("glossary", () => {
  it("takes its numbers from the targets", () => {
    const words = glossary({ ...targets, min_week_turns: 33, watch: { ...targets.watch, p90_ms: 1500, answer_pct: 91 } });
    expect(words.speed.text).toContain("under 1.5 s");
    expect(words.answered.text).toContain("91% or more");
    expect(words.judged.title).toContain("33 turns");
    for (const entry of Object.values(words)) expect(entry.title && entry.text).toBeTruthy();
  });
});

// MARK: - Charts

describe("charts", () => {
  it("scales milliseconds in even steps that cover the top", () => {
    for (const top of [300, 1999, 2000, 4000, 15_400, 98_000, 600_000]) {
      const { max, interval } = msScale(top);
      expect(max).toBeGreaterThan(top);
      expect(max % interval).toBe(0);
      expect(max / interval).toBeLessThanOrEqual(6);
    }
  });

  it("shows no week before the first call or after the last", () => {
    const { min, max } = weekBounds([week("2026-11-16"), week("2026-11-23")]);
    expect([new Date(min).toISOString().slice(0, 10), new Date(max).toISOString().slice(0, 10)]).toEqual(["2026-11-16", "2026-11-30"]);
  });

  it("draws the target and marks judged, unjudged and flagged weeks", () => {
    const data = weeksData([week("2026-11-09", { p90_verdict: good }), week("2026-11-16", { p90_verdict: unjudged }), week("2026-11-23")]);
    const p90 = replyTimeOption(data, theme).series[0]!;
    expect(p90).toMatchObject({ name: "9 in 10 replies", markLine: { data: [{ yAxis: 2000 }] } });
    expect(p90.data.map((point) => [point.symbol, point.itemStyle.color])).toEqual([["circle", "#2a78d6"], ["circle", "#fff"], ["triangle", "#a00"]]);
    const answers = answerRateOption(data, theme).series[0]!;
    expect(answers.markLine.data).toEqual([{ yAxis: 95 }]);
  });

  it("marks each day with a release inside its week, once", () => {
    const releases = [release("2026-11-18", "2026-11-16", "a"), release("2026-11-18", "2026-11-16", "b"), release("2020-01-01", "2019-12-30", "old")];
    const data = { ...weeksData([week("2026-11-09"), week("2026-11-16")]), releases };
    const marks = releaseMarks(data);
    expect(marks).toHaveLength(1);
    const points = answerRateOption(data, theme).series[0]!.data.map((point) => (point.value as number[])[0]!);
    // After the earlier week's point, before the next week would start.
    expect(marks[0]!.x).toBeGreaterThan(points[0]!);
    expect(Math.abs(marks[0]!.x - points[1]!)).toBeLessThan(3.5 * 86_400_000);
  });

  it("leaves a week without turns out of the line", () => {
    const data = weeksData([week("2026-11-23", { answer_rate: null, p90_ms: null, p50_ms: null })]);
    expect((answerRateOption(data, theme).series[0]!.data[0]!.value as unknown[])[1]).toBeNull();
  });

  it("escapes every text in a tooltip", () => {
    const html = tooltipHtml("<b>", [{ name: '"><script>', value: "&" }]);
    expect(html).not.toMatch(/<b>|<script>/);
    expect(html).toContain("&#60;b&#62;");
  });
});

// MARK: - Releases

function release(day: string, start: string, value: string, kind: Release["kind"] = "server"): Release {
  return { kind, value, session_id: `call-${value}`, started: `${day}T12:00:00Z`, day, week: start };
}

describe("releases", () => {
  const all = [release("2026-11-18", "2026-11-16", "a"), release("2026-11-18", "2026-11-16", "b"), release("2026-11-25", "2026-11-23", "0.2.0", "watch")];

  it("belong to a week and to the first call that had them", () => {
    expect(weekReleases(all, "2026-11-16")).toHaveLength(2);
    expect(callReleases(all, "call-b").map((item) => item.value)).toEqual(["b"]);
    expect(releaseDays(all)).toEqual(["2026-11-18", "2026-11-25"]);
  });

  it("say on a chart's line what they changed", () => {
    const data = { ...weeksData([week("2026-11-16")]), releases: all, time_zone: "UTC" };
    expect(releaseMarks(data)).toEqual([
      {
        x: Date.parse("2026-11-18T12:00:00Z"),
        title: "Release, 11/18/26",
        items: [
          { title: "Server a", text: "First call 11/18/26 12:00 PM" },
          { title: "Server b", text: "First call 11/18/26 12:00 PM" },
        ],
      },
    ]);
  });

  it("are named in words", () => {
    expect(releaseName(all[0]!)).toBe("Server a");
    expect(releaseName({ kind: "server", value: "abc1234-dirty" })).toBe("Server abc1234 (edited)");
    expect(releaseName(all[2]!)).toBe("Watch app 0.2.0");
  });

  it("mark a batch on another commit than the one before", () => {
    const on = (...server_sha: string[]): Batch => ({ batch: "", started: "", sessions: 1, server_sha, model: [], profile: [], fixtures: [] });
    const batches = [on("a"), on("a"), on("b"), on("a")];
    expect(batches.map((_, index) => isNewCommit(batches, index))).toEqual([false, false, true, true]);
  });
});

// MARK: - Query keys

describe("query keys", () => {
  it("separate every filter and the list length", () => {
    const keys = [
      queryKeys.weeks.list({}),
      queryKeys.weeks.list({ profile: "local" }),
      queryKeys.weeks.list({ route: "local" }),
      queryKeys.calls.list({}, 50),
      queryKeys.calls.list({}, 100),
      queryKeys.calls.detail("a"),
      queryKeys.benchmark.all,
      queryKeys.settings.all,
    ].map((key) => JSON.stringify(key));
    expect(new Set(keys).size).toBe(keys.length);
    expect(queryKeys.weeks.list({ profile: "a", route: "b" })).toEqual(queryKeys.weeks.list({ route: "b", profile: "a" }));
  });

  it("are invalidated by their prefix", () => {
    const client = new QueryClient();
    client.setQueryData(queryKeys.calls.list({}, 50), 1);
    client.setQueryData(queryKeys.calls.detail("a"), 1);
    expect(client.getQueryCache().findAll({ queryKey: queryKeys.calls.all })).toHaveLength(2);
    expect(client.getQueryCache().findAll({ queryKey: queryKeys.weeks.all })).toHaveLength(0);
  });
});

// MARK: - API client

describe("api", () => {
  const answer = (status: number, body: string) => vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status })));

  it("shows the server's own message, and a plain one without it", async () => {
    answer(503, '{"error":"MLflow is not answering."}');
    await expect(api.weeks({})).rejects.toThrow("MLflow is not answering.");
    answer(500, "");
    await expect(api.weeks({})).rejects.toThrow("The server answered with HTTP 500.");
  });

  it("sends a request again only when it got no answer", () => {
    for (const status of [400, 403, 404, 503]) expect(mayRetry(new ApiError(status, ""))).toBe(false);
    expect(mayRetry(new ApiError(0, ""))).toBe(true);
  });

  it("sends only the filters that are set", async () => {
    answer(200, "{}");
    await api.calls({ route: "a b", profile: "" }, 50);
    expect(vi.mocked(fetch).mock.calls[0]![0]).toBe("/api/dashboard/calls?route=a+b&limit=50");
  });
});

// MARK: - Settings form

describe("settings form", () => {
  it("opens with the saved values and an empty token", () => {
    const data: SettingsData = {
      notes_file: null,
      notes_file_gone: false,
      healthsync_url: "http://127.0.0.1:8765",
      healthsync_token_set: true,
      time_zone: "Asia/Tokyo",
      time_zones: [],
      weather_place: null,
      weather_days: "today",
      weather_units: "celsius",
      tools: [{ name: "a", enabled: true }, { name: "b", enabled: false }],
      acknowledgment_on: false,
      acknowledgment_phrase: "At your service",
      acknowledgment_default: "Hail, my lord",
      acknowledgment_max_length: 60,
      acknowledgment_available: true,
      chores_sheet: "1AbC",
      chores_list_range: "chores!B:B",
      chores_log_range: null,
      chores_cadence_range: null,
      chores_sign_in_set: false,
      turn_wait_ms: 1500,
      cue_after_ms: 0,
      unheard_timeout_ms: null,
      timing_defaults: { turn_wait_ms: 2000, cue_after_ms: 1500, unheard_timeout_ms: 3000 },
      timing_ranges: { turn_wait_ms: [500, 3000], cue_after_ms: [500, 5000], unheard_timeout_ms: [2000, 5000] },
      eluvix_url: null,
      eluvix_key_set: false,
      eluvix_env_set: false,
      eluvix_tier: "auto",
      eluvix_tiers: ["auto", "eluvix/fast-local"],
      eluvix_memory_on: true,
    };
    expect(formFromSettings(data)).toEqual({
      notes_file: "",
      healthsync_url: "http://127.0.0.1:8765",
      healthsync_token: "",
      clear_healthsync_token: false,
      time_zone: "Asia/Tokyo",
      weather_place: "",
      weather_days: "today",
      weather_units: "celsius",
      tools: ["a"],
      acknowledgment_on: false,
      acknowledgment_phrase: "At your service",
      chores_sheet: "1AbC",
      chores_list_range: "chores!B:B",
      chores_log_range: "",
      chores_cadence_range: "",
      timing: { turn_wait_ms: "1.5", cue_after_ms: "0", unheard_timeout_ms: "" },
      eluvix_url: "",
      eluvix_api_key: "",
      clear_eluvix_api_key: false,
      eluvix_tier: "auto",
      eluvix_memory_on: true,
    });
  });

  it("reads typed seconds as whole milliseconds, empty as the default", () => {
    expect(msFromSeconds("")).toBeNull();
    expect(msFromSeconds(" 2 ")).toBe(2000);
    expect(msFromSeconds("1.25")).toBe(1250);
    expect(msFromSeconds(".5")).toBe(500);
    expect(msFromSeconds("1,5")).toBeUndefined();
    expect(msFromSeconds("-1")).toBeUndefined();
  });

  it("says why a timing value cannot be saved", () => {
    expect(timingError("turn_wait_ms", "", [500, 3000])).toBeNull();
    expect(timingError("turn_wait_ms", "2", [500, 3000])).toBeNull();
    expect(timingError("turn_wait_ms", "4", [500, 3000])).toBe("From 0.5 to 3 seconds.");
    expect(timingError("turn_wait_ms", "abc", [500, 3000])).toBe("A number of seconds: 0.5 to 3 seconds.");
    expect(timingError("cue_after_ms", "0", [500, 5000])).toBeNull();
    expect(timingError("cue_after_ms", "0.2", [500, 5000])).toBe("From 0 (off) or 0.5 to 5 seconds.");
  });

  it("saves the timing in milliseconds, null for the default", () => {
    const form = {
      notes_file: "", healthsync_url: "", healthsync_token: "", clear_healthsync_token: false, time_zone: "",
      weather_place: "", weather_days: "today", weather_units: "celsius", tools: [], acknowledgment_on: true,
      acknowledgment_phrase: "", chores_sheet: "", chores_list_range: "", chores_log_range: "", chores_cadence_range: "",
      timing: { turn_wait_ms: "1.5", cue_after_ms: "", unheard_timeout_ms: "3" },
      eluvix_url: "https://127.0.0.1:3588",
      eluvix_api_key: "",
      clear_eluvix_api_key: false,
      eluvix_tier: "auto",
      eluvix_memory_on: true,
    };
    const payload = settingsPayload(form);
    expect(payload).toMatchObject({ turn_wait_ms: 1500, cue_after_ms: null, unheard_timeout_ms: 3000 });
    expect("timing" in payload).toBe(false);
  });
});

// MARK: - Stages

describe("stages", () => {
  const stages = {
    reply_ms: { p50: 1842, p90: 2237 },
    endpointing_wait_ms: { p50: 200, p90: 200 },
    transcription_ms: { p50: 279, p90: 307 },
    turn_detection_ms: { p50: 1, p90: 16 },
    llm_inference_ms: { p50: 785, p90: 849 },
    llm_tool_call_ms: { p50: 0, p90: 0 },
    speech_synthesis_ms: { p50: 574, p90: 864 },
    pipeline_ms: { p50: 3, p90: 3 },
    llm_ttft_ms: { p50: 433, p90: 511 },
    tool_ms: { p50: 5, p90: 14 },
    tokens_per_s: { p50: 74.1, p90: 74.1 },
  };

  it("splits the typical wait in the order things happen, without the agent's own values", () => {
    expect(segments(stages).map((s) => [s.key, s.ms])).toEqual([["silence", 200], ["stt", 279], ["turn", 1], ["model", 785], ["tts", 574], ["other", 3]]);
    expect(segments({})).toEqual([]);
    expect(segments(undefined)).toEqual([]);
  });

  it("names and units", () => {
    expect(stageName("transcription_ms")).toBe("Speech to text");
    expect(stageName("brand_new_ms")).toBe("brand new");
    expect([stageUnit("eval_ms"), stageUnit("tokens_per_s"), stageUnit("model_calls")]).toEqual(["ms", "rate", "count"]);
  });

  it("leaves out parts that never took a millisecond", () => {
    expect(stageRows(stages).map(([name]) => name)).not.toContain("llm_tool_call_ms");
    expect(stageRows({ reply_ms: { p50: 0, p90: 0 } }).length).toBe(1);
  });
});

// MARK: - Voice recordings

describe("voice recordings panel", () => {
  const stored = { record_calls: 0, max_record_calls: 50, recording_now: false, folder: "/r", calls: 2, segments: 37, bytes: 4_300_000 };

  it("says what is stored in one line", () => {
    expect(storedLine(stored)).toBe("2 calls, 37 segments, 4.1 MB");
    expect(storedLine({ ...stored, calls: 1, segments: 1, bytes: 900 })).toBe("1 call, 1 segment, 900 B");
    expect(storedLine({ ...stored, calls: 0, segments: 0, bytes: 0 })).toBe("No recordings are stored.");
  });

  it("accepts only whole numbers the server takes", () => {
    expect(callsToRecord("5", 50)).toBe(5);
    expect(callsToRecord(" 50 ", 50)).toBe(50);
    for (const typed of ["0", "51", "2.5", "-1", "", "five", "1e1"]) expect(callsToRecord(typed, 50)).toBeNull();
  });

  it("names the calls left", () => {
    expect(callsLeft(0)).toBe("Off");
    expect(callsLeft(1)).toBe("1 call left");
    expect(watchCalls(3)).toBe("3 Watch calls");
  });

  it("formats bytes", () => {
    expect([formatBytes(0), formatBytes(2048), formatBytes(5 * 1024 ** 2), formatBytes(3 * 1024 ** 3)]).toEqual(["0 B", "2 KB", "5.0 MB", "3.0 GB"]);
  });
});

// MARK: - Settings contents

describe("activeSection", () => {
  it("marks the last section whose top reached the header", () => {
    expect(activeSection([70, 400, 900], 70, false)).toBe(0);
    expect(activeSection([-500, 71, 600], 70, false)).toBe(1);
    expect(activeSection([-900, -300, 60], 70, false)).toBe(2);
  });

  it("marks the first while none has, and the last at the page bottom", () => {
    expect(activeSection([300, 800], 70, false)).toBe(0);
    expect(activeSection([-900, 200, 500], 70, true)).toBe(2);
    expect(activeSection([], 70, false)).toBe(-1);
  });
});

// MARK: - Scheduled calls

describe("scheduled calls", () => {
  const meals: ScheduledCall = {
    id: "meals",
    name: "Meals",
    enabled: true,
    weekdays: [0, 1, 2, 3, 4, 5, 6],
    condition: "meal_not_logged",
    times: [],
    windows: [
      { meal: "breakfast", start: "07:00", end: "10:00" },
      { meal: "lunch", start: "11:30", end: "14:00" },
      { meal: "dinner", start: "17:30", end: "20:30" },
    ],
    days: 3,
    chore: "",
    caller: "{meal} check-in",
    prompt: "Ask about {meal}.",
    voicemail: "Log {meal}.",
  };
  const pills: ScheduledCall = { ...newCall(), name: "Pills", times: ["09:00", "21:00"], prompt: "Pills.", voicemail: "Pills." };
  const limits = { max_calls: 20, max_times: 6, max_name_length: 40, max_text_length: 500, workout_days_range: [1, 14] as [number, number], meals: ["breakfast", "lunch", "dinner", "snack"] };

  it("checks each call as the server does", () => {
    expect(callError(meals, limits)).toBeNull();
    expect(callError(pills, limits)).toBeNull();
    const late = { ...meals, windows: meals.windows.map((w) => (w.meal === "lunch" ? { ...w, end: "11:00" } : w)) };
    expect(callError(late, limits)).toBe("“Meals”: lunch's window must end after it starts.");
    expect(callError({ ...meals, windows: [meals.windows[0]!, meals.windows[0]!] }, limits)).toBe("“Meals”: one window per meal.");
    expect(callError({ ...pills, times: [] }, limits)).toBe("“Pills”: give it 1 to 6 times a day.");
    expect(callError({ ...pills, times: ["09:00", "09:00"] }, limits)).toBe("“Pills”: each time only once.");
    expect(callError({ ...pills, condition: "no_workout", days: 15 }, limits)).toBe("“Pills”: the days must be a whole number from 1 to 14.");
    expect(callError({ ...pills, name: " " }, limits)).toBe("Give each call a name of 1 to 40 characters.");
    expect(callError({ ...pills, voicemail: " " }, limits)).toBe("“Pills”: the voicemail must be one line of 1 to 500 characters.");
    expect(callError({ ...pills, prompt: "a\nb" }, limits)).toContain("prompt");
    // A new call has its texts still to write.
    expect(callError(newCall(), limits)).toContain("prompt");
    expect(callsError([meals, pills], limits)).toBeNull();
    expect(callsError(Array(21).fill(pills), limits)).toBe("At most 20 scheduled calls.");
  });

  it("says what a call does in one line", () => {
    expect(summary(meals)).toBe("Every day, when breakfast, lunch or dinner goes unlogged");
    expect(summary(pills)).toBe("Every day at 09:00 and 21:00");
    expect(summary({ ...pills, weekdays: [0, 1, 2, 3, 4], condition: "no_workout", times: ["18:00"], days: 3 })).toBe(
      "Weekdays at 18:00, after 3 days with no workout",
    );
    expect(summary({ ...pills, condition: "chore_due", times: ["10:00"], chore: "Vacuum" })).toBe("Every day at 10:00, when Vacuum is due");
    expect(summary({ ...pills, condition: "chore_due", times: ["10:00"] })).toBe("Every day at 10:00, when a chore is due");
  });

  it("gives a call what its new condition needs", () => {
    expect(withCondition(pills, "meal_not_logged").windows.map((w) => w.meal)).toEqual(["breakfast", "lunch", "dinner"]);
    expect(withCondition({ ...meals, times: [] }, "always").times).toEqual(["09:00"]);
    expect(withCondition(meals, "always").windows).toEqual(meals.windows);
  });

  it("warns about placeholders the call does not fill", () => {
    expect(unknownPlaceholders("Ask about {meal} and {chore}.", ["meal"])).toEqual(["chore"]);
    expect(unknownPlaceholders("No placeholders.", [])).toEqual([]);
  });

  it("names the days", () => {
    expect(weekdaysText([0, 1, 2, 3, 4, 5, 6])).toBe("Every day");
    expect(weekdaysText([4, 3, 2, 1, 0])).toBe("Weekdays");
    expect(weekdaysText([5, 6])).toBe("Weekends");
    expect(weekdaysText([])).toBe("No days");
    expect(weekdaysText([2, 0])).toBe("Mon, Wed");
    expect(toggleWeekday([0, 2], 1, true)).toEqual([0, 1, 2]);
    expect(toggleWeekday([0, 2], 2, false)).toEqual([0]);
  });

  it("says each result and its check", () => {
    const results = { rang: "Rang", healthsync: "HealthSync could not be read" };
    expect(resultLine({ at: "", rule: "meals", check: "lunch", day: "", result: "rang" }, results)).toBe("Lunch: Rang");
    expect(resultLine({ at: "", rule: "pills", check: "t0900", day: "", result: "rang" }, results)).toBe("09:00: Rang");
    expect(resultLine({ at: "", rule: "workouts", check: "daily", day: "", result: "healthsync", detail: "not set up" }, results)).toBe(
      "HealthSync could not be read (not set up)",
    );
    expect(resultLine({ at: "", rule: "workouts", check: "daily", day: "", result: "new" }, results)).toBe("new");
  });

  it("shows the next check in the server's clock", () => {
    expect(checkTimeText("2027-01-18T14:00+09:00")).toBe("Mon 14:00");
    expect(checkTimeText("2027-01-24T07:30+09:00")).toBe("Sun 07:30");
  });

  it("has its own query key and endpoints", async () => {
    expect(queryKeys.checkIns.all).toEqual(["check-ins"]);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
    await api.ringCheckIn("meals");
    expect(vi.mocked(fetch).mock.calls[0]![0]).toBe("/api/dashboard/check-ins/meals/ring");
    expect(vi.mocked(fetch).mock.calls[0]![1]).toMatchObject({ method: "POST" });
  });
});
