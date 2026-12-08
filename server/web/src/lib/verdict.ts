import type { Batch, Fixture, Targets, Verdict, Week } from "./api.ts";
import { formatCount } from "./format.ts";

// MARK: - Verdicts in words

export type Outcome = "met" | "missed" | "none" | "unjudged";

/** `none`: judged, but the measure has no goal. */
export function outcome(verdict: Verdict): Outcome {
  if (!verdict.judged) return "unjudged";
  if (verdict.met === null) return "none";
  return verdict.met ? "met" : "missed";
}

export const OUTCOME_LABELS: Record<Outcome, string> = { met: "Goal met", missed: "Goal missed", none: "No goal", unjudged: "Too few turns" };
export const SHORT_LABELS: Record<Outcome, string> = { met: "Met", missed: "Missed", none: "No goal", unjudged: "Too few" };

export type Tone = "good" | "bad" | "waiting";

export interface Headline {
  tone: Tone;
  text: string;
}

/** The week in one line: too early, or which goals were met. */
export function weekHeadline(week: Week, targets: Targets): Headline {
  const answers = outcome(week.answer_verdict);
  const speed = outcome(week.p90_verdict);
  if (answers === "unjudged" && speed === "unjudged") {
    const missing = Math.max(1, targets.min_week_turns - week.turns.model_turns);
    return { tone: "waiting", text: `Too early to judge: ${formatCount(missing)} more ${missing === 1 ? "turn" : "turns"} needed` };
  }
  const missed = [answers === "missed" ? "answering" : "", speed === "missed" ? "speed" : ""].filter(Boolean);
  if (missed.length === 2) return { tone: "bad", text: "Both goals missed" };
  if (missed.length === 1) return { tone: "bad", text: `Goal missed: ${missed[0]}` };
  if (answers === "unjudged" || speed === "unjudged") return { tone: "good", text: "The goal that can be judged is met" };
  return { tone: "good", text: "Both goals met" };
}

/** The newest week before the latest one that has a result, to show while the latest is still filling. */
export function lastJudged(weeks: readonly Week[]): Week | undefined {
  return weeks.slice(0, -1).reverse().find((week) => week.answer_verdict.judged || week.p90_verdict.judged);
}

export const fixtureFlagged = (entry: Fixture) => entry.answer_verdict.flagged === true || entry.p90_verdict.flagged === true;

/** The batch in one line. Nearby voices has no goal, so it never fails a batch, but it is named when flagged. */
export function batchHeadline(batch: Batch, targets: Targets): Headline {
  const withGoal = batch.fixtures.filter((entry) => targets.benchmark.fixtures.includes(entry.fixture));
  const failed = withGoal.filter(fixtureFlagged);
  const missing = targets.benchmark.fixtures.length - withGoal.length;
  if (failed.length) return { tone: "bad", text: `${failed.length} of ${withGoal.length} tests failed` };
  if (missing) return { tone: "waiting", text: `${withGoal.length} of ${targets.benchmark.fixtures.length} tests run, all passed` };
  return { tone: "good", text: "All tests passed" };
}
