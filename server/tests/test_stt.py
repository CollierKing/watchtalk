"""Short replies speech-to-text drops: why a segment gave no text, and the turn that follows."""

import sys
import zlib
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    LLMContextFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.tests.utils import SleepFrame, run_test

from watchtalk_server.frames import AgentEventFrame
from watchtalk_server.pipelines import UNHEARD_PROMPT, user_params
from watchtalk_server.stt import HALLUCINATION_RATIO, Transcript, WhisperMLXSTT, transcript
from watchtalk_server.tool_settings import ToolSettings

# MARK: - transcript


def seg(text: str, prob: float = 0.1, ratio: float | None = None) -> dict:
    return {"text": text, "no_speech_prob": prob, "compression_ratio": whisper_ratio(text) if ratio is None else ratio}


def whisper_ratio(text: str) -> float:
    """Whisper's `compression_ratio` for a segment's text, which it measures without the leading space."""
    data = text.strip().encode()
    return len(data) / len(zlib.compress(data))


def test_kept_text_joins_the_segments_that_pass():
    result = transcript([seg(" No,", 0.2), seg(" thank you.", 0.7)], 0.6)
    assert result == Transcript(" No, ", None, 0.7)


@pytest.mark.parametrize(
    ("segments", "reason", "prob"),
    [
        ([], "no_segments", 0.0),
        ([seg(" No, thank you.", 0.81)], "no_speech", 0.81),
        ([seg(" Thank you." * 12, 0.1)], "hallucination", 0.1),
        ([seg(" ", 0.2)], "blank", 0.2),
        # Both filters dropped something: the no-speech threshold is the one to tune.
        ([seg(" Bye." * 30, 0.1), seg(" No.", 0.9)], "no_speech", 0.9),
    ],
)
def test_no_text_says_which_filter_dropped_it(segments, reason, prob):
    result = transcript(segments, 0.6)
    assert (result.text, result.reason, result.no_speech_prob) == (None, reason, prob)
    assert result.event == f"stt_empty:{reason}:{prob:.2f}"


@pytest.mark.parametrize("reply", ["Thank you.", "No thanks.", "Yes, sure.", "Not today."])
def test_a_ten_character_reply_is_kept(reply):
    """Pipecat 1.15 dropped every 10-byte text as a hallucination: its ratio is always 10/18."""
    assert whisper_ratio(reply) == 10 / 18
    assert transcript([seg(f" {reply}", 0.0)], 0.6).text == f" {reply} "


def test_a_looping_segment_is_a_hallucination():
    looping = " Thank you." * 12
    assert whisper_ratio(looping) > HALLUCINATION_RATIO
    assert transcript([seg(looping, 0.0)], 0.6).reason == "hallucination"


def test_no_threshold_keeps_unlikely_speech():
    assert transcript([seg(" No.", 0.99)], None).text == " No. "


# MARK: - WhisperMLXSTT


@pytest.fixture
def whisper(monkeypatch):
    """Stands in for `mlx_whisper`, which needs Apple Silicon and a downloaded model."""
    result: dict = {}
    calls: list[dict] = []

    def transcribe(audio, **kwargs):
        calls.append(kwargs)
        return result

    monkeypatch.setitem(sys.modules, "mlx_whisper", SimpleNamespace(transcribe=transcribe))
    return SimpleNamespace(result=result, calls=calls)


async def run_segment(monkeypatch) -> list:
    stt = WhisperMLXSTT(settings=WhisperMLXSTT.Settings(model="whisper-test"))
    pushed: list = []

    async def push_frame(frame, direction=None):
        pushed.append(frame)

    monkeypatch.setattr(stt, "push_frame", push_frame)
    yielded = [frame async for frame in stt.run_stt(bytes(3200))]
    return yielded + pushed


async def test_a_dropped_segment_is_reported_without_its_text(whisper, monkeypatch):
    whisper.result["segments"] = [seg(" No, thank you.", 0.83)]
    frames = await run_segment(monkeypatch)
    assert [type(f) for f in frames] == [AgentEventFrame]
    assert frames[0].event == "stt_empty:no_speech:0.83"
    assert whisper.calls[0]["path_or_hf_repo"] == "whisper-test"


async def test_a_kept_segment_is_a_transcript(whisper, monkeypatch):
    whisper.result["segments"] = [seg(" No, thank you.", 0.2)]
    frames = await run_segment(monkeypatch)
    assert [type(f) for f in frames] == [TranscriptionFrame]
    assert frames[0].text == " No, thank you. "


# MARK: - Empty user turn


async def test_an_empty_turn_while_the_agent_is_idle_asks_for_the_unheard_line():
    """A voice segment with no transcript after the agent finished: the turn ends on the
    timeout and the LLM stage runs with UNHEARD_PROMPT, instead of nothing happening."""
    context = LLMContext([{"role": "assistant", "content": "Would you like to log anything else?"}])
    # A short timeout keeps the test quick; the page allows 2 s at least.
    params = user_params(None, ToolSettings(turn_wait_ms=300, unheard_timeout_ms=300))
    user, _ = LLMContextAggregatorPair(context, user_params=params)
    sent = [
        BotStartedSpeakingFrame(), BotStoppedSpeakingFrame(), SleepFrame(0.1),
        VADUserStartedSpeakingFrame(), SleepFrame(0.2), VADUserStoppedSpeakingFrame(), SleepFrame(0.8),
    ]  # fmt: skip
    down, _ = await run_test(user, frames_to_send=sent, expected_down_frames=None)
    assert any(isinstance(f, LLMContextFrame) for f in down)
    assert context.get_messages()[-1] == {"role": "developer", "content": UNHEARD_PROMPT}
