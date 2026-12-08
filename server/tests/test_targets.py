"""The owner's targets and flags: every threshold at its edge."""

import pytest

from watchtalk_server import targets
from watchtalk_server.targets import AnswerBaseline, P90Baseline

WEEK, BASE = "2026-11-30", "2026-11-23"

# MARK: - The 20-turn rule


def test_a_week_under_twenty_turns_is_not_judged():
    answers = AnswerBaseline(BASE, 20, 20)
    assert targets.judge_week_answers(0, 19, answers, WEEK) == targets.NOT_JUDGED
    assert targets.judge_week_p90(9000, 19, P90Baseline(BASE, 1000), WEEK) == targets.NOT_JUDGED
    assert targets.judge_week_answers(0, 20, answers, WEEK).judged
    assert targets.judge_week_p90(9000, 20, P90Baseline(BASE, 1000), WEEK).judged


# MARK: - Watch weeks


@pytest.mark.parametrize(("p90", "met"), [(1999, True), (2000, False), (2001, False)])
def test_weekly_p90_target_is_under_2000(p90, met):
    assert targets.judge_week_p90(p90, 20, None, WEEK).met is met


@pytest.mark.parametrize(("p90", "flagged"), [(2300, False), (2301, True)])
def test_weekly_p90_is_flagged_more_than_500_over_the_baseline(p90, flagged):
    assert targets.judge_week_p90(p90, 20, P90Baseline(BASE, 1800), WEEK).flagged is flagged


@pytest.mark.parametrize(("answered", "met"), [(19, True), (18, False)])
def test_weekly_answer_target_is_95_percent(answered, met):
    assert targets.judge_week_answers(answered, 20, None, WEEK).met is met


@pytest.mark.parametrize(("answered", "flagged"), [(95, False), (90, False), (89, True)])
def test_weekly_answers_are_flagged_more_than_5_points_under_the_baseline(answered, flagged):
    assert targets.judge_week_answers(answered, 100, AnswerBaseline(BASE, 95, 100), WEEK).flagged is flagged


def test_the_baseline_week_is_never_flagged_against_itself():
    assert targets.judge_week_p90(5000, 20, P90Baseline(WEEK, 1000), WEEK).flagged is None
    assert targets.judge_week_answers(0, 20, AnswerBaseline(WEEK, 20, 20), WEEK).flagged is None


# MARK: - Benchmark


@pytest.mark.parametrize("fixture", ["quiet-question", "tool-question", "barge-in"])
def test_fixture_answers_must_all_come(fixture):
    assert targets.judge_fixture_answers(fixture, 5, 5, 0) == targets.Verdict(True, True, False)
    assert targets.judge_fixture_answers(fixture, 4, 5, 0) == targets.Verdict(True, False, True)
    # A session that never reached a model turn also went unanswered.
    assert targets.judge_fixture_answers(fixture, 4, 4, 1) == targets.Verdict(True, False, True)
    assert targets.judge_fixture_answers(fixture, 0, 0, 5) == targets.Verdict(True, False, True)


@pytest.mark.parametrize(
    ("fixture", "p90", "met", "flagged"),
    [
        ("barge-in", 1619, True, False),
        ("barge-in", 1620, True, True),  # More than 300 ms over 1319.
        ("quiet-question", 1987, True, False),
        ("quiet-question", 1999, True, True),
        ("quiet-question", 2000, False, True),  # A miss is flagged whatever the baseline.
    ],
)
def test_fixture_p90(fixture, p90, met, flagged):
    assert targets.judge_fixture_p90(fixture, p90) == targets.Verdict(True, met, flagged)


def test_nearby_voices_has_no_target_and_is_flagged_below_70_percent():
    assert targets.judge_fixture_answers("background-voices", 21, 30, 0) == targets.Verdict(True, None, False)
    assert targets.judge_fixture_answers("background-voices", 20, 30, 0) == targets.Verdict(True, None, True)
    assert targets.judge_fixture_p90("background-voices", 9000) == targets.NOT_JUDGED


def test_an_unknown_fixture_or_p90_is_not_judged():
    assert targets.judge_fixture_answers("new", 1, 5, 0) == targets.NOT_JUDGED
    assert targets.judge_fixture_p90("new", 9000) == targets.NOT_JUDGED
    assert targets.judge_fixture_p90("barge-in", None) == targets.NOT_JUDGED


# MARK: - The document


def test_the_numbers_are_the_ones_in_device_testing():
    from watchtalk_server.config import SERVER_ROOT

    text = (SERVER_ROOT.parent / "docs" / "DEVICE_TESTING.md").read_text()
    for phrase in (
        f"under {targets.WATCH_P90_TARGET_MS} ms",
        f"up more than {targets.WATCH_P90_FLAG_MS} ms on the baseline",
        f"at least {targets.WATCH_ANSWER_TARGET_PCT}%",
        f"down more than {targets.WATCH_ANSWER_FLAG_POINTS} points on the baseline",
        f"{targets.BENCHMARK_ANSWER_TARGET_PCT}% answered, p90 under {targets.BENCHMARK_P90_TARGET_MS} ms",
        f"p90 up more than {targets.BENCHMARK_P90_FLAG_MS} ms on the baseline",
        f"answer rate below {targets.NEARBY_VOICES_FLAG_PCT}%",
        f"at least {targets.MIN_WEEK_TURNS} turns",
        f"tags.benchmark = '{targets.BENCHMARK_BASELINE_BATCH}'",
    ):
        assert phrase in text, phrase
    for fixture, p90 in targets.BENCHMARK_BASELINE_P90_MS.items():
        row = next(line for line in text.splitlines() if line.startswith(f"| `{fixture}` | 5 |"))
        assert row.split("|")[8].strip() == str(p90)
