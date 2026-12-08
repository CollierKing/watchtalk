"""Smart Turn's end-of-turn decisions as timeline events (SPEC section 8.4).

When the user stops speaking, Smart Turn judges from the audio whether they
finished. If it says no, Pipecat waits `stop_secs` (3 s by default) of
silence before it ends the turn anyway. Each decision becomes a content-free
timeline event, so the session summary shows which turns waited and why
(a setting chooses the wait).

```text
[VAD stop] -> Smart Turn -> complete   -> smart_turn:complete:<p>:<ms>   -> turn ends (~0.3 s)
                         -> incomplete -> smart_turn:incomplete:<p>:<ms> -> wait stop_secs
                                                                            -> smart_turn:timeout -> turn ends
```

Pipecat's stop strategy already pushes each prediction as a `MetricsFrame`
holding `TurnMetricsData`; the output transport turns it into the event. A
turn ended by the silence wait carries no prediction, so `SmartTurn` reports
one with `TIMEOUT_PROCESSOR` in its place.
"""

from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.metrics.metrics import MetricsData, TurnMetricsData

# `TurnMetricsData.processor` of the report for a turn ended by the silence wait.
TIMEOUT_PROCESSOR = "smart_turn_timeout"

# MARK: - SmartTurn


class SmartTurn(LocalSmartTurnAnalyzerV3):
    """Pipecat's local Smart Turn v3 that also reports a turn ended by the `stop_secs` wait.

    A batch analyzer returns COMPLETE from `append_audio` only when the
    silence reached `stop_secs`; the stop strategy then calls
    `analyze_end_of_turn`, which finds an empty buffer and returns no
    metrics. That call returns a `TIMEOUT_PROCESSOR` report instead, which
    the strategy pushes like any prediction.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._timed_out = False

    def append_audio(self, buffer: bytes, is_speech: bool) -> EndOfTurnState:
        state = super().append_audio(buffer, is_speech)
        if state == EndOfTurnState.COMPLETE:
            self._timed_out = True
        return state

    async def analyze_end_of_turn(self) -> tuple[EndOfTurnState, MetricsData | None]:
        state, data = await super().analyze_end_of_turn()
        if self._timed_out:
            self._timed_out = False
            data = TurnMetricsData(
                processor=TIMEOUT_PROCESSOR, is_complete=True, probability=0.0, e2e_processing_time_ms=0.0
            )
        return state, data

    def clear(self):
        super().clear()
        self._timed_out = False


# MARK: - Events


def turn_event(data: MetricsData) -> str | None:
    """The timeline event for a Smart Turn report, or None for other metrics.

    `smart_turn:complete:0.93:41ms`, `smart_turn:incomplete:0.12:38ms`, or
    `smart_turn:timeout` for a turn the silence wait ended.
    """
    if not isinstance(data, TurnMetricsData):
        return None
    if data.processor == TIMEOUT_PROCESSOR:
        return "smart_turn:timeout"
    verdict = "complete" if data.is_complete else "incomplete"
    return f"smart_turn:{verdict}:{data.probability:.2f}:{round(data.e2e_processing_time_ms)}ms"


def stop_strategies(stop_secs: float) -> list:
    """The user turn stop strategy: Pipecat's default, with `SmartTurn` waiting `stop_secs` on an unfinished turn."""
    from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
    from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy

    return [TurnAnalyzerUserTurnStopStrategy(turn_analyzer=SmartTurn(params=SmartTurnParams(stop_secs=stop_secs)))]
