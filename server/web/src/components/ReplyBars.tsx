import { formatSeconds } from "../lib/format.ts";

// MARK: - Reply bars

/** Replies slower than this reach the top of the strip. */
const FULL_MS = 4000;
const MAX_BARS = 40;

/**
 * A call as its replies: one bar each, as tall as the wait before it spoke,
 * across the target line. Bars past the line change color.
 */
export function ReplyBars({ replies, count, targetMs }: { replies: readonly number[] | null; count: number; targetMs: number }) {
  if (replies === null) return <span className="muted">{count} replies, not timed</span>;
  if (replies.length === 0) return <span className="muted">No replies</span>;
  const over = replies.filter((ms) => ms >= targetMs).length;
  const label = `${replies.length} ${replies.length === 1 ? "reply" : "replies"}: ${replies.map((ms) => formatSeconds(ms)).join(", ")}; ${over} over ${formatSeconds(targetMs)}`;
  return (
    <span className="reply-bars" role="img" aria-label={label} title={label} style={{ "--target": `${(targetMs / FULL_MS) * 100}%` } as React.CSSProperties}>
      {replies.slice(0, MAX_BARS).map((ms, index) => (
        <span
          key={index}
          className="reply-bar"
          data-over={ms >= targetMs || undefined}
          style={{ height: `${Math.max(6, Math.min(100, (ms / FULL_MS) * 100))}%` }}
        />
      ))}
    </span>
  );
}
