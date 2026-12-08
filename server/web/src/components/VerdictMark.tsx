import { Badge } from "@cloudflare/kumo/components/badge";
import type { Verdict } from "../lib/api.ts";
import { OUTCOME_LABELS, outcome, type Outcome } from "../lib/verdict.ts";

// MARK: - Verdict

const VARIANTS = { met: "success", missed: "error", none: "outline", unjudged: "outline" } as const satisfies Record<Outcome, string>;

/** The goal's result in words, and a second badge when the measure is worse than its baseline. */
export function VerdictMark({ verdict, flagLabel = "Worse than baseline", labels = OUTCOME_LABELS }: {
  verdict: Verdict;
  flagLabel?: string;
  labels?: Record<Outcome, string>;
}) {
  const result = outcome(verdict);
  return (
    <span className="verdict">
      <Badge variant={VARIANTS[result]}>{labels[result]}</Badge>
      {verdict.flagged ? <Badge variant="warning">{flagLabel}</Badge> : null}
    </span>
  );
}
