"""Call quality of one session, from its content-free turn events (SPEC section 8.4).

The one place that decides what a model turn's outcome was. The session
counts its turns live with `TurnCounter` (so a timeline cut off at its cap
still counts every turn) and writes the counts into its `session_summary`
line; `watchtalk-latency` and the MLflow run logger read them back with
`turn_counts`, which replays the timeline for summaries written before the
counts existed.

A model turn is the window from one `llm_started` to the next:

```text
[llm_started] -> bot_started first ---------------------> answered
                   -> interrupted before bot_stopped ---> also cut off (barge-in, or nearby voices)
              -> interrupted first ---------------------> false cancel (nearby voices)
              -> neither, session ended < 2 s after it -> unfinished (hang-up; not counted)
              -> neither -----------------------------> unanswered
```

Answer rate and false-cancel rate are over answered + false cancels +
unanswered. A cut-off reply counts as answered: it reached the speaker. Reads only event names and times: no audio, transcripts, or
prompts.
"""

import math
from dataclasses import asdict, dataclass

# An unanswered turn this close to the session's end was cut off by the hang-up
# (or the pipeline's flush at shutdown), not missed: in the background-voices calls the last
# `llm_started` came 3-11 ms before the session ended.
UNFINISHED_MS = 2000

# MARK: - TurnCounts


@dataclass(frozen=True)
class TurnCounts:
    model_turns: int = 0
    answered: int = 0
    # Answered, then interrupted while it was playing.
    cut_off: int = 0
    false_cancels: int = 0
    unanswered: int = 0
    unfinished: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    agent_errors: int = 0

    @property
    def answer_rate(self) -> float | None:
        return self.answered / self.model_turns if self.model_turns else None

    @property
    def false_cancel_rate(self) -> float | None:
        return self.false_cancels / self.model_turns if self.model_turns else None

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    def __add__(self, other: "TurnCounts") -> "TurnCounts":
        return TurnCounts(**{key: value + getattr(other, key) for key, value in asdict(self).items()})


# MARK: - TurnCounter


class TurnCounter:
    """Classifies model turns as their events arrive, `[ms, event]` at a time."""

    def __init__(self):
        self._answered = self._false_cancels = self._unanswered = self._cut_off = 0
        self._playing = False
        self._tool_calls = self._tool_errors = self._agent_errors = 0
        self._open_at: int | None = None  # `llm_started` time of the turn still open
        self._open_outcome: str | None = None

    def add(self, ms: int, event: str):
        if event == "llm_started":
            self._close()
            self._open_at, self._open_outcome, self._playing = ms, None, False
        elif self._open_at is not None and self._open_outcome is None:
            if event == "bot_started":
                self._open_outcome = "answered"
                self._playing = True
            elif event == "interrupted":
                self._open_outcome = "false_cancel"
        elif self._playing and event in ("interrupted", "bot_stopped"):
            self._playing = False
            if event == "interrupted":
                self._cut_off += 1
        if event.startswith("tool:"):
            # `tool:<name>:<outcome>:<ms>ms` (SPEC 8.4); anything but `ok` failed.
            parts = event.split(":")
            self._tool_calls += 1
            if len(parts) < 3 or parts[2] != "ok":
                self._tool_errors += 1
        elif event.startswith("agent_error:"):
            self._agent_errors += 1

    def _close(self):
        if self._open_at is None:
            return
        if self._open_outcome == "answered":
            self._answered += 1
        elif self._open_outcome == "false_cancel":
            self._false_cancels += 1
        else:
            self._unanswered += 1
        self._open_at = None

    def counts(self, ended_ms: int | None = None) -> TurnCounts:
        """The counts so far; the open turn is judged as if the session ended at `ended_ms`."""
        answered, false_cancels, unanswered, unfinished = (
            self._answered, self._false_cancels, self._unanswered, 0
        )
        if self._open_at is not None:
            if self._open_outcome == "answered":
                answered += 1
            elif self._open_outcome == "false_cancel":
                false_cancels += 1
            elif ended_ms is not None and ended_ms - self._open_at < UNFINISHED_MS:
                unfinished += 1
            else:
                unanswered += 1
        return TurnCounts(
            model_turns=answered + false_cancels + unanswered,
            answered=answered,
            cut_off=self._cut_off,
            false_cancels=false_cancels,
            unanswered=unanswered,
            unfinished=unfinished,
            tool_calls=self._tool_calls,
            tool_errors=self._tool_errors,
            agent_errors=self._agent_errors,
        )


# MARK: - Reading summaries


def counts_from_timeline(timeline: list, ended_ms: int | None = None) -> TurnCounts:
    counter = TurnCounter()
    for entry in timeline or []:
        if isinstance(entry, list | tuple) and len(entry) == 2 and isinstance(entry[1], str):
            counter.add(int(entry[0]), entry[1])
    return counter.counts(ended_ms)


def turn_counts(summary: dict) -> TurnCounts:
    """A summary's turn counts: its `quality` field, else replayed from its timeline."""
    stored = summary.get("quality")
    if isinstance(stored, dict):
        fields = TurnCounts.__dataclass_fields__
        return TurnCounts(**{key: int(value) for key, value in stored.items() if key in fields})
    duration = summary.get("duration_s")
    ended_ms = round(float(duration) * 1000) if isinstance(duration, int | float) else None
    return counts_from_timeline(summary.get("timeline") or [], ended_ms)


# MARK: - Percentiles


def percentile(values: list[int], p: float) -> int:
    """Nearest-rank percentile: the value at rank ceil(p/100 * n) of the sorted list."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]
