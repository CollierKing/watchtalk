"""Smart Turn's end-of-turn decisions on the timeline, with a stubbed model: no ONNX inference."""

import time
from types import SimpleNamespace

from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.frames.frames import (
    InputAudioRawFrame,
    LLMContextFrame,
    MetricsFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import TTFBMetricsData, TurnMetricsData
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from watchtalk_server.metrics import SessionMetrics
from watchtalk_server.smart_turn import TIMEOUT_PROCESSOR, SmartTurn, turn_event
from watchtalk_server.transport import WatchTalkTransport

FRAME = 320  # 20 ms at 16 kHz


# MARK: - Helpers


class StubTurn(SmartTurn):
    """`SmartTurn` with the model's verdict fixed."""

    def __init__(self, complete: bool, **kwargs):
        super().__init__(**kwargs)
        self.complete = complete

    def _predict_endpoint(self, audio):
        return {"prediction": int(self.complete), "probability": 0.93 if self.complete else 0.12}


def audio(level: int, frames: int) -> list[InputAudioRawFrame]:
    chunk = level.to_bytes(2, "little", signed=True) * FRAME
    return [InputAudioRawFrame(audio=chunk, sample_rate=16000, num_channels=1) for _ in range(frames)]


async def user_turn(complete: bool, stop_secs: float) -> list:
    """One spoken turn, then 0.6 s of silence; returns the turn events, and whether the turn ended."""
    analyzer = StubTurn(complete, params=SmartTurnParams(stop_secs=stop_secs))
    strategies = UserTurnStrategies(stop=[TurnAnalyzerUserTurnStopStrategy(turn_analyzer=analyzer)])
    user, _ = LLMContextAggregatorPair(LLMContext(), user_params=LLMUserAggregatorParams(user_turn_strategies=strategies))
    frames = [
        VADUserStartedSpeakingFrame(),
        *audio(16, 20),
        TranscriptionFrame(text="hi", user_id="", timestamp="", finalized=True),
        VADUserStoppedSpeakingFrame(stop_secs=0.2, timestamp=time.time()),
        *audio(0, 30),
        SleepFrame(0.3),
    ]
    down, _ = await run_test(user, frames_to_send=frames, expected_down_frames=None)
    events = [turn_event(d) for f in down if isinstance(f, MetricsFrame) for d in f.data]
    return [*events, any(isinstance(f, LLMContextFrame) for f in down)]


# MARK: - Decisions


async def test_a_complete_turn_ends_at_once():
    assert await user_turn(complete=True, stop_secs=3) == ["smart_turn:complete:0.93:0ms", True]


async def test_an_incomplete_turn_ends_on_the_silence_wait():
    assert await user_turn(complete=False, stop_secs=0.4) == [
        "smart_turn:incomplete:0.12:0ms",
        "smart_turn:timeout",
        True,
    ]


def test_events_carry_only_the_verdict_and_numbers():
    complete = TurnMetricsData(processor="BaseSmartTurn", is_complete=True, probability=0.9349, e2e_processing_time_ms=41.6)
    timeout = TurnMetricsData(processor=TIMEOUT_PROCESSOR, is_complete=True, probability=0, e2e_processing_time_ms=0)
    assert turn_event(complete) == "smart_turn:complete:0.93:42ms"
    assert turn_event(timeout) == "smart_turn:timeout"
    assert turn_event(TTFBMetricsData(processor="tts", value=0.2)) is None


async def test_turn_decisions_reach_the_timeline():
    metrics = SessionMetrics(session_id="s", profile="local")
    session = SimpleNamespace(websocket=SimpleNamespace(headers={}), closed=False, metrics=metrics)
    output = WatchTalkTransport(session).output()
    data = TurnMetricsData(processor="BaseSmartTurn", is_complete=False, probability=0.12, e2e_processing_time_ms=38)
    await output._observe(MetricsFrame(data=[TTFBMetricsData(processor="tts", value=0.2), data]))
    assert [event for _, event in metrics.timeline] == ["smart_turn:incomplete:0.12:38ms"]
