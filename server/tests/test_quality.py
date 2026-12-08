"""Call-quality counts from the content-free turn timeline."""

import json

import pytest

from watchtalk_server.latency import aggregate, report
from watchtalk_server.metrics import SessionMetrics, ingress_route, summary_line
from watchtalk_server.quality import TurnCounter, TurnCounts, counts_from_timeline, turn_counts

# A background-voices call (Watch, local profile, 2026-11-21): nearby voices kept the VAD on,
# so each of three replies was cancelled before it played; the call was hung
# up 9 ms after a fourth model turn started. Timeline as logged.
NEARBY_VOICES_TIMELINE = [
    [796, "ready"], [1173, "first_uplink"], [1527, "vad_started"], [1527, "user_started"],
    [1527, "user_started"], [1528, "interrupted"], [4542, "vad_stopped"], [4542, "user_stopped"],
    [5478, "user_stopped"], [5479, "llm_started"], [5737, "vad_started"], [5737, "user_started"],
    [5738, "user_started"], [5769, "llm_ended"], [5770, "interrupted"], [6695, "vad_stopped"],
    [6695, "user_stopped"], [6960, "user_stopped"], [6961, "llm_started"], [6972, "vad_started"],
    [6972, "user_started"], [6973, "user_started"], [6986, "llm_ended"], [6986, "interrupted"],
    [9819, "vad_stopped"], [9819, "user_stopped"], [10173, "vad_started"], [10173, "user_started"],
    [11565, "vad_stopped"], [11565, "user_stopped"], [11846, "user_stopped"], [11847, "llm_started"],
    [11975, "vad_started"], [11975, "user_started"], [11976, "user_started"], [11993, "llm_ended"],
    [11993, "interrupted"], [13671, "vad_stopped"], [13671, "user_stopped"], [14181, "vad_started"],
    [14181, "user_started"], [17199, "vad_stopped"], [17199, "user_stopped"], [17608, "vad_started"],
    [17608, "user_started"], [20906, "vad_stopped"], [20906, "user_stopped"], [22227, "vad_started"],
    [22227, "user_started"], [23491, "llm_started"], [23494, "llm_ended"],
]
NEARBY_VOICES_DURATION_S = 23.5

# A normal call: every user start interrupts (Pipecat does that even when
# nothing plays), a barge-in on a reply that had started, a tool turn cut
# off before its reply played, and a turn with a failed tool.
NORMAL_TIMELINE = [
    [900, "ready"], [3000, "user_started"], [3001, "interrupted"], [4000, "user_stopped"],
    [4001, "llm_started"], [4200, "agent_first_text"], [4800, "bot_started"], [5000, "llm_ended"],
    [7000, "bot_stopped"],
    [9000, "user_started"], [9001, "interrupted"], [9800, "user_stopped"], [9801, "llm_started"],
    [10300, "agent_first_text"], [10900, "bot_started"], [11500, "user_started"], [11501, "interrupted"],
    [12500, "user_stopped"], [12501, "llm_started"], [12700, "tool:current_time:ok:5ms"],
    [13000, "user_started"], [13001, "interrupted"], [13900, "user_stopped"], [13901, "llm_started"],
    [14300, "tool:log_meal:timeout:10000ms"], [14400, "agent_error:ResponseError"], [15000, "bot_started"],
    [17000, "bot_stopped"],
]


def summary(timeline, duration_s, **extra) -> dict:
    return {"event": "session_summary", "profile": "local", "duration_s": duration_s, "timeline": timeline, **extra}


# MARK: - Turn outcomes


def test_nearby_voices_session_has_no_answers_and_three_false_cancels():
    counts = counts_from_timeline(NEARBY_VOICES_TIMELINE, round(NEARBY_VOICES_DURATION_S * 1000))
    assert (counts.model_turns, counts.answered, counts.false_cancels, counts.unfinished) == (3, 0, 3, 1)
    assert counts.answer_rate == 0
    assert counts.false_cancel_rate == 1


def test_hang_up_flush_alone_is_not_a_counted_turn():
    # The other background-voices call: no reply at all, one model turn 11 ms before the end.
    timeline = [[674, "ready"], [1558, "user_started"], [1559, "interrupted"], [9379, "llm_started"],
                [9383, "llm_ended"]]
    counts = counts_from_timeline(timeline, 9390)
    assert (counts.model_turns, counts.unfinished) == (0, 1)
    assert counts.answer_rate is None


def test_normal_session_outcomes_and_tools():
    counts = counts_from_timeline(NORMAL_TIMELINE, 18000)
    assert counts == TurnCounts(
        model_turns=4, answered=3, cut_off=1, false_cancels=1, unanswered=0, unfinished=0,
        tool_calls=2, tool_errors=1, agent_errors=1,
    )
    assert counts.answer_rate == 0.75


def test_unanswered_turn_long_before_the_end_counts_against_the_rate():
    timeline = [[1000, "llm_started"], [1500, "llm_ended"]]
    counts = counts_from_timeline(timeline, 12000)
    assert (counts.model_turns, counts.unanswered, counts.answer_rate) == (1, 1, 0)
    # Without the session's end time the open turn is judged unanswered too.
    assert counts_from_timeline(timeline).unanswered == 1


def test_greeting_and_previews_are_not_model_turns():
    timeline = [[900, "ready"], [950, "bot_started"], [2000, "bot_stopped"], [3000, "voice_preview"],
                [3100, "bot_started"]]
    assert counts_from_timeline(timeline, 5000) == TurnCounts()


def test_counts_add_up():
    assert TurnCounts(answered=1, model_turns=1) + TurnCounts(false_cancels=1, model_turns=1) == TurnCounts(
        model_turns=2, answered=1, false_cancels=1
    )


# MARK: - Summaries


def test_stored_counts_win_over_the_timeline():
    stored = TurnCounts(model_turns=40, answered=38, false_cancels=2).as_dict()
    assert turn_counts(summary(NEARBY_VOICES_TIMELINE, 23.5, quality=stored)).answered == 38


def test_old_summaries_are_replayed_from_their_timeline():
    counts = turn_counts(summary(NEARBY_VOICES_TIMELINE, NEARBY_VOICES_DURATION_S))
    assert (counts.answered, counts.false_cancels) == (0, 3)


def test_session_metrics_count_past_the_timeline_cap():
    metrics = SessionMetrics("s", "local")
    counter = TurnCounter()
    for _ in range(SessionMetrics.MAX_TIMELINE):
        metrics.mark("vad_started")
    for _ in range(5):
        metrics.mark("llm_started")
        metrics.mark("bot_started")
        counter.add(0, "llm_started")
        counter.add(0, "bot_started")
    body = json.loads(metrics.summary())
    assert len(body["timeline"]) == SessionMetrics.MAX_TIMELINE
    assert body["quality"]["answered"] == 5 == counter.counts().answered
    assert body["route"] == "direct"


# MARK: - Route


@pytest.mark.parametrize(
    ("headers", "route"),
    [
        ({"cf-connecting-ip": "203.0.113.9", "x-forwarded-for": "203.0.113.9"}, "cloudflare_tunnel"),
        ({"tailscale-headers-info": "https://tailscale.com/s/serve-headers", "x-forwarded-for": "100.64.0.2"},
         "tailscale_serve"),
        ({"x-forwarded-for": "100.64.0.2"}, "proxy"),
        ({}, "direct"),
    ],
)
def test_ingress_route(headers, route):
    assert ingress_route(headers) == route


# MARK: - watchtalk-latency


def test_latency_report_shows_answer_rate_and_false_cancels():
    lines = [
        "x - " + summary_line(summary(NEARBY_VOICES_TIMELINE, NEARBY_VOICES_DURATION_S, first_audio_ms=[])),
        "x - " + summary_line(summary(NORMAL_TIMELINE, 18.0, first_audio_ms=[800, 1100, 1099])),
    ]
    (entry,) = aggregate(lines)
    assert (entry.turns.model_turns, entry.turns.answered, entry.turns.false_cancels) == (7, 3, 4)
    row = report([entry]).splitlines()[1].split()
    assert row[-3:] == ["43%", "4", "-"]
