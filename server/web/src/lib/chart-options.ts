import type { Batch, Release, Targets, Week, WeeksData } from "./api.ts";
import { commitTitle } from "./commits.ts";
import { fixtureName, formatDate, formatDateTime, formatRate, formatSeconds, formatWeek } from "./format.ts";
import { isNewCommit, releaseDays, releaseItem, releaseName, releaseTitle, weekReleases } from "./releases.ts";
import { OUTCOME_LABELS, outcome } from "./verdict.ts";

// MARK: - Theme

export interface ChartTheme {
  mode: "light" | "dark";
  text: string;
  muted: string;
  grid: string;
  axis: string;
  surface: string;
  border: string;
  danger: string;
  over: string;
}

/**
 * Series hues, validated with the dataviz palette checker against this app's
 * surfaces (light #ffffff, dark #1d1d1b), every pair. The light green is under
 * 3:1, so every chart has its numbers in a table next to it. A hue belongs to
 * one measure or fixture and never moves.
 */
export const HUES = {
  light: { blue: "#2a78d6", green: "#1baf7a", orange: "#eb6834" },
  dark: { blue: "#3987e5", green: "#199e70", orange: "#d95926" },
} as const;

const FIXTURE_HUES: Record<string, keyof (typeof HUES)["light"]> = {
  "quiet-question": "blue",
  "tool-question": "green",
  "barge-in": "orange",
};

const FONT = "Inter Variable, Inter, ui-sans-serif, system-ui, sans-serif";

// MARK: - Parts

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => `&#${char.charCodeAt(0)};`);
}

interface TipRow {
  color?: string;
  name: string;
  value: string;
}

/** Tooltip HTML; every text in it is escaped. */
export function tooltipHtml(head: string, rows: TipRow[]): string {
  const body = rows.map(
    (row) =>
      `<div class="tip-row"><span class="tip-key" style="background:${row.color ?? "transparent"}"></span>` +
      `<span class="tip-value">${escapeHtml(row.value)}</span><span class="tip-name">${escapeHtml(row.name)}</span></div>`,
  );
  return `<div class="tip"><div class="tip-head">${escapeHtml(head)}</div>${body.join("")}</div>`;
}

function base(theme: ChartTheme, legend: boolean) {
  return {
    backgroundColor: "transparent",
    animation: false,
    textStyle: { fontFamily: FONT, color: theme.text },
    // Room over the plot for a release's rocket, under the legend.
    grid: { top: legend ? 60 : 32, bottom: 4, left: 4, right: 16, containLabel: true },
    ...(legend
      ? { legend: { top: 0, left: 0, icon: "roundRect", itemWidth: 14, itemHeight: 3, textStyle: { color: theme.text, fontSize: 12 } } }
      : {}),
    tooltip: {
      trigger: "axis" as const,
      confine: true,
      axisPointer: { type: "line" as const, lineStyle: { color: theme.muted, width: 1 } },
      backgroundColor: theme.surface,
      borderColor: theme.border,
      borderWidth: 1,
      padding: 0,
      extraCssText: "border-radius:7px;box-shadow:0 8px 24px rgb(0 0 0 / 14%);",
      textStyle: { color: theme.text, fontSize: 12 },
    },
  };
}

const valueAxis = (theme: ChartTheme, extra: object) => ({
  type: "value" as const,
  axisLine: { show: false },
  axisTick: { show: false },
  axisLabel: { color: theme.muted, fontSize: 11, ...(("format" in extra ? { formatter: extra.format } : {}) as object) },
  splitLine: { lineStyle: { color: theme.grid } },
  ...extra,
});

const STEPS = [250, 500, 1000, 2000, 5000, 10_000, 20_000];

/** A time axis from 0 in at most six even steps that covers `top` ms. */
export function msScale(top: number): { min: number; max: number; interval: number } {
  const interval = STEPS.find((step) => top / step <= 5) ?? Math.ceil(top / 5 / 10_000) * 10_000;
  return { min: 0, max: Math.ceil((top * 1.02) / interval) * interval, interval };
}

/** A dashed line at a limit, named in the panel's note: a label in the plot would cover points. */
const limitLine = (value: number, theme: ChartTheme) => ({
  silent: true,
  symbol: "none",
  lineStyle: { color: theme.text, width: 1.25, type: "dashed" as const },
  label: { show: false },
  data: [{ yAxis: value }],
});

/** Solid for a judged point, hollow for one that is not; a red triangle marks a flag. */
function point(color: string, judged: boolean, flagged: boolean, theme: ChartTheme) {
  if (flagged) return { symbol: "triangle", symbolSize: 13, itemStyle: { color: theme.danger, borderColor: theme.surface, borderWidth: 2 } };
  return judged
    ? { symbol: "circle", symbolSize: 10, itemStyle: { color, borderColor: theme.surface, borderWidth: 2 } }
    : { symbol: "circle", symbolSize: 8, itemStyle: { color: theme.surface, borderColor: color, borderWidth: 2 } };
}

const line = (name: string, color: string) => ({
  type: "line" as const,
  name,
  color,
  lineStyle: { width: 2, color, cap: "round" as const, join: "round" as const },
  connectNulls: true,
  showSymbol: true,
});

// MARK: - Weeks

const DAY = 86_400_000;
const dayTime = (day: string) => Date.parse(`${day}T00:00:00Z`);
/** A week's point sits in its middle, so a release on its Wednesday is drawn inside it, not after it. */
const weekTime = (week: string) => dayTime(week) + 3.5 * DAY;

/** The time axis runs from the first week's Monday to the last week's end: never a week without calls at either end. */
export function weekBounds(weeks: readonly Week[]): { min: number; max: number } {
  const days = weeks.map((week) => dayTime(week.week));
  return { min: Math.min(...days), max: Math.max(...days) + 7 * DAY };
}

/** Whole weeks between axis labels, so that at most about six fit. */
function weekAxis(weeks: readonly Week[], theme: ChartTheme) {
  const { min, max } = weekBounds(weeks);
  const last = Math.max(...weeks.map((week) => dayTime(week.week)));
  const step = Math.max(1, Math.ceil((max - min) / (7 * DAY) / 6));
  const ticks: number[] = [];
  for (let time = last; time >= min; time -= step * 7 * DAY) ticks.unshift(time);
  return {
    type: "time" as const,
    min,
    max,
    axisLine: { lineStyle: { color: theme.axis } },
    axisTick: { show: false },
    splitLine: { show: false },
    axisLabel: {
      customValues: ticks,
      color: theme.muted,
      fontSize: 11,
      hideOverlap: true,
      formatter: (value: number) => formatDate(new Date(value).toISOString().slice(0, 10)).slice(0, 5),
    },
  };
}

function weekTip(week: Week, releases: readonly Release[]): TipRow[] {
  return [
    { name: "turns", value: String(week.turns.model_turns) },
    ...weekReleases(releases, week.week).map((release) => ({ name: releaseTitle(release) ?? "", value: releaseName(release) })),
  ];
}

export interface ChartMark {
  /** Where the line stands on the x axis: a time, or a batch's index. */
  x: number;
  title: string;
  items: { title: string; text: string }[];
}

/** A mark for each day with a release that the weeks on the chart cover. */
export function releaseMarks(data: WeeksData): ChartMark[] {
  const { min, max } = weekBounds(data.weeks);
  return releaseDays(data.releases)
    .map((day) => ({
      x: dayTime(day) + DAY / 2,
      title: `Release, ${formatDate(day)}`,
      items: data.releases.filter((release) => release.day === day).map((release) => releaseItem(release, data.time_zone)),
    }))
    .filter((mark) => mark.x >= min && mark.x <= max);
}

/** A mark for each batch on another commit than the one before. */
export function batchMarks(batches: readonly Batch[], timeZone: string | null): ChartMark[] {
  return batches.flatMap((batch, index) =>
    isNewCommit(batches, index)
      ? [{
          x: index,
          title: "New commit",
          items: batch.server_sha.map((sha) => ({
            title: commitTitle(sha) ?? `Server ${sha}`,
            text: `${commitTitle(sha) ? `Server ${sha}. ` : ""}First batch ${formatDateTime(batch.started, timeZone)}`,
          })),
        }]
      : [],
  );
}

const verdictText = (verdict: Week["p90_verdict"]) =>
  OUTCOME_LABELS[outcome(verdict)] + (verdict.flagged ? ", worse than baseline" : "");

const tipIndex = (params: unknown) => {
  const first = (Array.isArray(params) ? params[0] : params) as { dataIndex?: number } | undefined;
  return first?.dataIndex ?? -1;
};

/** First-audio p90 and p50 by week, with the p90 target. */
export function replyTimeOption(data: WeeksData, theme: ChartTheme) {
  const { weeks, targets } = data;
  const hues = HUES[theme.mode];
  const top = Math.max(targets.watch.p90_ms, ...weeks.map((week) => week.p90_ms ?? 0));
  return {
    ...base(theme, true),
    tooltip: {
      ...base(theme, true).tooltip,
      dangerousHtmlFormatter: (params: unknown) => {
        const week = weeks[tipIndex(params)];
        if (!week) return "";
        return tooltipHtml(formatWeek(week.week, week.end), [
          { color: hues.blue, name: `9 in 10 replies start within, ${verdictText(week.p90_verdict).toLowerCase()}`, value: formatSeconds(week.p90_ms) },
          { color: hues.green, name: "typical wait", value: formatSeconds(week.p50_ms) },
          ...weekTip(week, data.releases),
        ]);
      },
    },
    xAxis: weekAxis(weeks, theme),
    yAxis: valueAxis(theme, { ...msScale(top), format: (value: number) => formatSeconds(value) }),
    series: [
      {
        ...line("9 in 10 replies", hues.blue),
        data: weeks.map((week) => ({
          value: [weekTime(week.week), week.p90_ms],
          ...point(hues.blue, week.p90_verdict.judged, week.p90_verdict.flagged === true, theme),
        })),
        markLine: limitLine(targets.watch.p90_ms, theme),
      },
      {
        ...line("Typical reply", hues.green),
        data: weeks.map((week) => ({ value: [weekTime(week.week), week.p50_ms], ...point(hues.green, week.p90_verdict.judged, false, theme) })),
      },
    ],
  };
}

/** Answer rate by week, with its target. The axis starts at a round percent under the lowest week. */
export function answerRateOption(data: WeeksData, theme: ChartTheme) {
  const { weeks, targets } = data;
  const color = HUES[theme.mode].blue;
  const lowest = Math.min(targets.watch.answer_pct, ...weeks.map((week) => (week.answer_rate ?? 1) * 100));
  return {
    ...base(theme, false),
    tooltip: {
      ...base(theme, false).tooltip,
      dangerousHtmlFormatter: (params: unknown) => {
        const week = weeks[tipIndex(params)];
        if (!week) return "";
        return tooltipHtml(formatWeek(week.week, week.end), [
          { color, name: `answered, ${verdictText(week.answer_verdict).toLowerCase()}`, value: formatRate(week.answer_rate) },
          ...weekTip(week, data.releases),
          { name: "stopped before answering", value: String(week.turns.false_cancels) },
        ]);
      },
    },
    xAxis: weekAxis(weeks, theme),
    yAxis: valueAxis(theme, { min: Math.max(0, Math.floor((lowest - 5) / 10) * 10), max: 100, format: (value: number) => `${value}%` }),
    series: [
      {
        ...line("Answer rate", color),
        clip: false,
        data: weeks.map((week) => ({
          value: [weekTime(week.week), week.answer_rate === null ? null : week.answer_rate * 100],
          ...point(color, week.answer_verdict.judged, week.answer_verdict.flagged === true, theme),
        })),
        markLine: limitLine(targets.watch.answer_pct, theme),
      },
    ],
  };
}

// MARK: - One call

/** One column per reply, against the weekly target's time. */
export function repliesOption(replies: readonly number[], inOrder: boolean, targets: Targets, theme: ChartTheme) {
  const color = HUES[theme.mode].green;
  const limit = targets.watch.p90_ms;
  const top = Math.max(limit, ...replies);
  return {
    ...base(theme, false),
    tooltip: {
      ...base(theme, false).tooltip,
      axisPointer: { type: "shadow" as const },
      dangerousHtmlFormatter: (params: unknown) => {
        const index = tipIndex(params);
        const ms = replies[index];
        if (ms === undefined) return "";
        return tooltipHtml(inOrder ? `Reply ${index + 1}` : "One of the replies", [
          { color: ms < limit ? color : theme.over, name: ms < limit ? "under the goal" : "over the goal", value: formatSeconds(ms) },
        ]);
      },
    },
    xAxis: {
      type: "category" as const,
      data: replies.map((_, index) => (inOrder ? String(index + 1) : "")),
      axisLine: { lineStyle: { color: theme.axis } },
      axisTick: { show: false },
      axisLabel: { color: theme.muted, fontSize: 11 },
    },
    yAxis: valueAxis(theme, { ...msScale(top), format: (value: number) => formatSeconds(value) }),
    series: [
      {
        type: "bar" as const,
        name: "First audio",
        barMaxWidth: 24,
        barCategoryGap: "30%",
        data: replies.map((ms) => ({ value: ms, itemStyle: { color: ms < limit ? color : theme.over, borderRadius: [4, 4, 0, 0] } })),
        markLine: limitLine(limit, theme),
      },
    ],
  };
}

// MARK: - Benchmark

function batchAxis(batches: readonly Batch[], timeZone: string | null, theme: ChartTheme) {
  return {
    type: "category" as const,
    data: batches.map((batch) => formatDateTime(batch.started, timeZone)),
    axisLine: { lineStyle: { color: theme.axis } },
    axisTick: { show: false },
    axisLabel: { color: theme.muted, fontSize: 11, hideOverlap: true, formatter: (value: string) => value.slice(0, 5) },
  };
}

const batchHead = (batch: Batch, timeZone: string | null) =>
  `${formatDateTime(batch.started, timeZone)}, ${batch.server_sha.map((sha) => [sha, commitTitle(sha)].filter(Boolean).join(" ")).join(", ")}`;

/** p90 of each fixture with a target, by batch, oldest first. */
export function fixtureP90Option(batches: readonly Batch[], targets: Targets, timeZone: string | null, theme: ChartTheme) {
  const { fixtures, p90_ms: limit } = targets.benchmark;
  const value = (batch: Batch, name: string) => batch.fixtures.find((entry) => entry.fixture === name);
  const color = (name: string) => HUES[theme.mode][FIXTURE_HUES[name] ?? "blue"];
  const top = Math.max(limit, ...batches.flatMap((batch) => fixtures.map((name) => value(batch, name)?.p90_ms ?? 0)));
  return {
    ...base(theme, true),
    tooltip: {
      ...base(theme, true).tooltip,
      dangerousHtmlFormatter: (params: unknown) => {
        const batch = batches[tipIndex(params)];
        if (!batch) return "";
        return tooltipHtml(
          batchHead(batch, timeZone),
          fixtures.map((name) => ({ color: color(name), name: fixtureName(name), value: formatSeconds(value(batch, name)?.p90_ms) })),
        );
      },
    },
    xAxis: batchAxis(batches, timeZone, theme),
    yAxis: valueAxis(theme, { ...msScale(top), format: (ms: number) => formatSeconds(ms) }),
    series: fixtures.map((name, index) => ({
      ...line(fixtureName(name), color(name)),
      data: batches.map((batch) => {
        const entry = value(batch, name);
        return { value: entry?.p90_ms ?? null, ...point(color(name), true, entry?.p90_verdict.flagged === true, theme) };
      }),
      ...(index === 0 ? { markLine: limitLine(limit, theme) } : {}),
    })),
  };
}

/** Answer rate with nearby voices, by batch, with the line under which it is flagged. */
export function nearbyVoicesOption(batches: readonly Batch[], targets: Targets, timeZone: string | null, theme: ChartTheme) {
  const { nearby_voices_fixture: name, nearby_voices_flag_pct: flag } = targets.benchmark;
  const color = HUES[theme.mode].blue;
  const entry = (batch: Batch) => batch.fixtures.find((fixture) => fixture.fixture === name);
  return {
    ...base(theme, false),
    tooltip: {
      ...base(theme, false).tooltip,
      dangerousHtmlFormatter: (params: unknown) => {
        const batch = batches[tipIndex(params)];
        if (!batch) return "";
        const found = entry(batch);
        return tooltipHtml(batchHead(batch, timeZone), [
          { color, name: "answered", value: formatRate(found?.answer_rate) },
          { name: "stopped before answering", value: String(found?.turns.false_cancels ?? "–") },
        ]);
      },
    },
    xAxis: batchAxis(batches, timeZone, theme),
    yAxis: valueAxis(theme, { min: 0, max: 100, format: (percent: number) => `${percent}%` }),
    series: [
      {
        ...line("Answer rate", color),
        clip: false,
        data: batches.map((batch) => {
          const found = entry(batch);
          const rate = found?.answer_rate ?? null;
          return { value: rate === null ? null : rate * 100, ...point(color, true, found?.answer_verdict.flagged === true, theme) };
        }),
        markLine: limitLine(flag, theme),
      },
    ],
  };
}
