"""Turn ordering (SPEC section 6.7 rules 3-4) and uplink gaps (section 6.4)."""

from watchtalk_server.turns import GapFiller, TurnTracker


def types(messages):
    return [(m["type"], m.get("reason")) for m in messages]


# MARK: - TurnTracker


def test_completed_turn():
    t = TurnTracker()
    assert types(t.bot_started()) == [("agent.speaking.started", None)]
    assert t.admit_audio()
    assert types(t.bot_stopped()) == [("agent.speaking.stopped", "completed")]


def test_audio_outside_a_turn_is_not_sent():
    t = TurnTracker()
    assert not t.admit_audio()
    t.bot_started()
    t.bot_stopped()
    assert not t.admit_audio()


def test_interruption_after_audio_clears_then_stops():
    t = TurnTracker()
    t.bot_started()
    t.admit_audio()
    assert types(t.interrupted()) == [("playback.clear", None), ("agent.speaking.stopped", "interrupted")]
    assert t.interruptions == 1
    # Audio of the interrupted turn still in flight is dropped (rule 4)...
    assert not t.admit_audio()
    # ...and the base transport's own "bot stopped" afterwards sends nothing.
    assert t.bot_stopped() == []


def test_interruption_before_any_audio_only_stops():
    t = TurnTracker()
    t.bot_started()
    assert types(t.interrupted()) == [("agent.speaking.stopped", "interrupted")]


def test_interruption_with_no_open_turn_sends_nothing():
    t = TurnTracker()
    assert t.interrupted() == []
    assert t.interruptions == 0


def test_turns_do_not_overlap():
    t = TurnTracker()
    t.bot_started()
    assert t.bot_started() == []
    t.bot_stopped()
    assert types(t.bot_started()) == [("agent.speaking.started", None)]
    assert not t.audio_sent


# MARK: - GapFiller


def test_no_silence_within_200_ms():
    g = GapFiller(last_audio=0.0)
    assert g.silence_due(0.2) == 0


def test_gap_over_200_ms_is_covered_from_last_audio():
    g = GapFiller(last_audio=0.0)
    # At 0.21 s the whole gap since the last frame becomes silence: 10 frames.
    assert g.silence_due(0.21) == 10
    # Then 20 ms of silence per 20 ms of gap.
    assert g.silence_due(0.25) == 2
    assert g.silence_due(0.25) == 0


def test_real_audio_resets_the_gap():
    g = GapFiller(last_audio=0.0)
    g.silence_due(0.5)
    g.audio_received(0.6)
    assert g.silence_due(0.7) == 0
    assert g.silence_due(0.85) == 12
