"""Pipecat frame serializer for wire protocol v1 (SPEC section 6)."""

from typing import TYPE_CHECKING

from pipecat.frames.frames import Frame, InputAudioRawFrame, OutputAudioRawFrame
from pipecat.serializers.base_serializer import FrameSerializer

from watchtalk_server import protocol

if TYPE_CHECKING:
    from watchtalk_server.session import WireSession

# MARK: - WatchTalkSerializer


class WatchTalkSerializer(FrameSerializer):
    """Maps WebSocket messages to Pipecat frames and back.

    - Binary uplink message -> `InputAudioRawFrame` (16 kHz mono PCM16), once
      the session admits it (after `session.ready`, valid length) and, with
      Opus (section 5.6), decodes it.
    - Text message -> handed to the session, which owns the control protocol
      (section 6.5) and replies itself. It never becomes a frame.
    - `OutputAudioRawFrame` -> its PCM bytes. The session's socket admits the
      bytes only inside an open agent turn (section 6.7).

    Turn messages (`agent.speaking.*`, `playback.clear`) are not frame
    serializations: they come from the output transport's turn events, so
    they are ordered with the audio on one lock (see `WireSession`).
    """

    def __init__(self, session: "WireSession"):
        super().__init__()
        self._session = session

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, OutputAudioRawFrame):
            return frame.audio
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, bytes):
            pcm = self._session.admit_uplink(data)
            if pcm is None:
                return None
            return InputAudioRawFrame(
                audio=pcm, sample_rate=protocol.UPLINK_SAMPLE_RATE, num_channels=1
            )
        await self._session.handle_text(data)
        return None
