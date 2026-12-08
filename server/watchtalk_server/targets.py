"""The owner's call-quality targets and how a week or a benchmark batch is judged.

The one place in code for the numbers; `docs/DEVICE_TESTING.md`
("Call-quality baseline") records the decision and wins if they differ.

```text
[week or fixture totals] -> judge -> target met? (a fixed bar)
                                  -> flagged?    (worse than the baseline by more than the threshold)
```

A week's answer rate is judged with at least `MIN_WEEK_TURNS` model turns and
its p90 with at least that many reply times; with fewer, p90 is close to the
single slowest reply. The Watch baseline is the first such week.
"""

from dataclasses import asdict, dataclass

# MARK: - Targets (owner decision 2026-11-24)

MIN_WEEK_TURNS = 20

WATCH_P90_TARGET_MS = 2000  # under
WATCH_P90_FLAG_MS = 500  # up more than this on the baseline
WATCH_ANSWER_TARGET_PCT = 95  # at least
WATCH_ANSWER_FLAG_POINTS = 5  # down more than this on the baseline

BENCHMARK_ANSWER_TARGET_PCT = 100
BENCHMARK_P90_TARGET_MS = 2000  # under
BENCHMARK_P90_FLAG_MS = 300  # up more than this on the baseline
# The baseline batch's p90 per fixture with a target (2026-11-23, server f32ec36).
BENCHMARK_BASELINE_BATCH = "20261124T031803Z"
BENCHMARK_BASELINE_P90_MS = {"quiet-question": 1687, "tool-question": 1666, "barge-in": 1319}
# No target yet; flagged below the baseline's answer rate.
NEARBY_VOICES_FIXTURE = "background-voices"
NEARBY_VOICES_FLAG_PCT = 70


def as_dict() -> dict:
    """The targets for the pages, so they draw and name the same numbers."""
    return {
        "min_week_turns": MIN_WEEK_TURNS,
        "watch": {
            "p90_ms": WATCH_P90_TARGET_MS,
            "p90_flag_ms": WATCH_P90_FLAG_MS,
            "answer_pct": WATCH_ANSWER_TARGET_PCT,
            "answer_flag_points": WATCH_ANSWER_FLAG_POINTS,
        },
        "benchmark": {
            "fixtures": sorted(BENCHMARK_BASELINE_P90_MS),
            "answer_pct": BENCHMARK_ANSWER_TARGET_PCT,
            "p90_ms": BENCHMARK_P90_TARGET_MS,
            "p90_flag_ms": BENCHMARK_P90_FLAG_MS,
            "baseline_batch": BENCHMARK_BASELINE_BATCH,
            "baseline_p90_ms": BENCHMARK_BASELINE_P90_MS,
            "nearby_voices_fixture": NEARBY_VOICES_FIXTURE,
            "nearby_voices_flag_pct": NEARBY_VOICES_FLAG_PCT,
        },
    }


# MARK: - Verdict


@dataclass(frozen=True)
class Verdict:
    """One measure's judgement. `met` is None without a target or when not judged; `flagged` without a baseline."""

    judged: bool = False
    met: bool | None = None
    flagged: bool | None = None

    def as_dict(self) -> dict:
        return asdict(self)


NOT_JUDGED = Verdict()


@dataclass(frozen=True)
class AnswerBaseline:
    """The baseline week's counts; rates are compared as whole numbers, not rounded floats."""

    week: str
    answered: int
    turns: int


@dataclass(frozen=True)
class P90Baseline:
    week: str
    p90_ms: int


# MARK: - Watch weeks


def judge_week_answers(answered: int, turns: int, baseline: AnswerBaseline | None, week: str) -> Verdict:
    if turns < MIN_WEEK_TURNS:
        return NOT_JUDGED
    flagged = None
    if baseline is not None and baseline.week != week:
        # answered/turns < baseline - points, multiplied out.
        drop = baseline.answered * 100 * turns - answered * 100 * baseline.turns
        flagged = drop > WATCH_ANSWER_FLAG_POINTS * turns * baseline.turns
    return Verdict(True, answered * 100 >= WATCH_ANSWER_TARGET_PCT * turns, flagged)


def judge_week_p90(p90_ms: int | None, replies: int, baseline: P90Baseline | None, week: str) -> Verdict:
    if p90_ms is None or replies < MIN_WEEK_TURNS:
        return NOT_JUDGED
    flagged = None
    if baseline is not None and baseline.week != week:
        flagged = p90_ms > baseline.p90_ms + WATCH_P90_FLAG_MS
    return Verdict(True, p90_ms < WATCH_P90_TARGET_MS, flagged)


# MARK: - Benchmark fixtures


def judge_fixture_answers(fixture: str, answered: int, turns: int, sessions_without_turns: int) -> Verdict:
    """A session with no model turn asked its question and got nothing, so it is a miss too."""
    if fixture == NEARBY_VOICES_FIXTURE:
        return Verdict(turns > 0, None, answered * 100 < NEARBY_VOICES_FLAG_PCT * turns if turns else None)
    if fixture not in BENCHMARK_BASELINE_P90_MS:
        return NOT_JUDGED
    met = turns > 0 and not sessions_without_turns and answered * 100 >= BENCHMARK_ANSWER_TARGET_PCT * turns
    return Verdict(True, met, not met)


def judge_fixture_p90(fixture: str, p90_ms: int | None) -> Verdict:
    baseline = BENCHMARK_BASELINE_P90_MS.get(fixture)
    if baseline is None or p90_ms is None:
        return NOT_JUDGED
    met = p90_ms < BENCHMARK_P90_TARGET_MS
    return Verdict(True, met, not met or p90_ms > baseline + BENCHMARK_P90_FLAG_MS)
