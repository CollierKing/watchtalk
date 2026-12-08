"""Pipecat FastAPI WebSocket transport adapted to wire protocol v1."""

from typing import TYPE_CHECKING, Any

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    MetricsFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TranscriptionFrame,
    TTSTextFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketOutputTransport,
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from starlette.websockets import WebSocketState

from watchtalk_server import protocol
from watchtalk_server.frames import AgentEventFrame, ModelCallFrame, RouteInfoFrame
from watchtalk_server.smart_turn import turn_event
from watchtalk_server.serializer import WatchTalkSerializer

if TYPE_CHECKING:
    from watchtalk_server.session import WireSession

# MARK: - SessionSocket


class SessionSocket:
    """The WebSocket as Pipecat's transport sees it.

    Reads go through the session (size limits, close code capture). Binary
    writes go through the session's ordered send path. Text writes and close
    are ignored: the session alone sends control messages and decides close
    codes (section 6.10), so the transport can neither reorder messages nor
    close with the wrong code.
    """

    def __init__(self, session: "WireSession"):
        self._session = session

    @property
    def headers(self):
        return self._session.websocket.headers

    @property
    def client_state(self) -> WebSocketState:
        if self._session.closed:
            return WebSocketState.DISCONNECTED
        return self._session.websocket.client_state

    @property
    def application_state(self) -> WebSocketState:
        if self._session.closed:
            return WebSocketState.DISCONNECTED
        return self._session.websocket.application_state

    async def receive(self) -> dict[str, Any]:
        return await self._session.receive()

    async def send_bytes(self, data: bytes):
        await self._session.send_audio(data)

    async def send_text(self, data: str):
        pass

    async def close(self, code: int = 1000, reason: str | None = None):
        pass


# MARK: - WatchTalkOutputTransport


class WatchTalkOutputTransport(FastAPIWebsocketOutputTransport):
    """Reports turn events to the session at the moment they happen.

    `BotStartedSpeakingFrame` is pushed by the media sender right before it
    writes a turn's first audio chunk, and `BotStoppedSpeakingFrame` after the
    last one, so hooking `push_frame` orders the turn messages with the audio.
    An interruption is reported before the base class handles it, because the
    base class emits `BotStoppedSpeakingFrame` while handling it, which would
    otherwise read as a completed turn.
    """

    def __init__(self, *args, session: "WireSession", **kwargs):
        super().__init__(*args, **kwargs)
        self._session = session

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, InterruptionFrame):
            await self._session.on_interruption()
        elif direction == FrameDirection.DOWNSTREAM:
            await self._observe(frame)
        await super().process_frame(frame, direction)

    async def push_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, BotStartedSpeakingFrame):
                await self._session.on_bot_started()
            elif isinstance(frame, BotStoppedSpeakingFrame):
                await self._session.on_bot_stopped()
        await super().push_frame(frame, direction)

    async def _observe(self, frame: Frame):
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._session.metrics.mark("vad_started")
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._session.metrics.mark("vad_stopped")
        if isinstance(frame, (UserStartedSpeakingFrame, VADUserStartedSpeakingFrame)):
            self._session.metrics.user_started()
        elif isinstance(frame, (UserStoppedSpeakingFrame, VADUserStoppedSpeakingFrame)):
            self._session.metrics.user_stopped()
        elif isinstance(frame, LLMFullResponseStartFrame):
            self._session.metrics.mark("llm_started")
        elif isinstance(frame, LLMFullResponseEndFrame):
            self._session.metrics.mark("llm_ended")
        elif isinstance(frame, TranscriptionFrame):
            self._session.metrics.mark(f"transcript:{len(frame.text.strip())}chars")
            await self._session.on_user_transcript(frame.text, final=True)
        elif isinstance(frame, InterimTranscriptionFrame):
            await self._session.on_user_transcript(frame.text, final=False)
        elif isinstance(frame, TTSTextFrame):
            self._session.on_agent_text(frame.text)
        elif isinstance(frame, AgentEventFrame):
            self._session.metrics.mark(frame.event)
        elif isinstance(frame, ModelCallFrame):
            self._session.metrics.model_call(frame.stats)
        elif isinstance(frame, RouteInfoFrame):
            await self._session.on_agent_route(frame)
        elif isinstance(frame, MetricsFrame):
            # Smart Turn's end-of-turn decisions; other metrics go to the latency observer.
            for data in frame.data:
                if event := turn_event(data):
                    self._session.metrics.mark(event)


# MARK: - WatchTalkTransport


def transport_params(session: "WireSession") -> FastAPIWebsocketParams:
    return FastAPIWebsocketParams(
        audio_in_enabled=True,
        audio_in_sample_rate=protocol.UPLINK_SAMPLE_RATE,
        audio_out_enabled=True,
        audio_out_sample_rate=protocol.DOWNLINK_SAMPLE_RATE,
        # 40 ms downlink frames (1 920 bytes): the SHOULD range of section 5.4.
        audio_out_10ms_chunks=4,
        audio_out_end_silence_secs=0,
        serializer=WatchTalkSerializer(session),
        allowed_origins=[],
    )


class WatchTalkTransport(FastAPIWebsocketTransport):
    """`FastAPIWebsocketTransport` over a `SessionSocket`, with the turn-aware output."""

    def __init__(self, session: "WireSession"):
        params = transport_params(session)
        super().__init__(SessionSocket(session), params)  # type: ignore[arg-type]
        self._output = WatchTalkOutputTransport(
            self, self._client, params, session=session, name=self._output_name
        )
