"""Agent turn and uplink gap rules (SPEC sections 6.4 and 6.7). Pure state, no I/O."""

from dataclasses import dataclass, field
from typing import Any

from watchtalk_server import protocol

# MARK: - TurnTracker


@dataclass
class TurnTracker:
    """Decides which control messages an agent turn produces.

    The output transport reports three events: the bot started speaking, the
    bot stopped speaking, and an interruption. Each method returns the control
    messages to send, in order. `admit_audio` says whether a downlink frame
    may be sent: only inside an open turn, so audio left over from an
    interrupted turn is never sent (rule 4).
    """

    open: bool = False
    audio_sent: bool = False
    interruptions: int = 0

    def bot_started(self) -> list[dict[str, Any]]:
        if self.open:
            return []
        self.open = True
        self.audio_sent = False
        return [protocol.speaking_started()]

    def admit_audio(self) -> bool:
        if not self.open:
            return False
        self.audio_sent = True
        return True

    def bot_stopped(self) -> list[dict[str, Any]]:
        if not self.open:
            return []
        self.open = False
        return [protocol.speaking_stopped("completed")]

    def interrupted(self) -> list[dict[str, Any]]:
        if not self.open:
            return []
        self.open = False
        self.interruptions += 1
        messages = [protocol.playback_clear()] if self.audio_sent else []
        return messages + [protocol.speaking_stopped("interrupted")]


# MARK: - GapFiller


@dataclass
class GapFiller:
    """Turns an uplink gap longer than 200 ms into silence (section 6.4).

    `audio_received(now)` records real uplink audio. `silence_due(now)` returns
    how many 20 ms silence frames to feed the pipeline so that, once a gap is
    longer than the limit, every 20 ms of the gap since the last real frame is
    covered by silence. Turn detection, local or provider-side, then sees the
    user stop talking.
    """

    last_audio: float
    covered_until: float = field(init=False)

    def __post_init__(self):
        self.covered_until = self.last_audio

    def audio_received(self, now: float):
        self.last_audio = now
        self.covered_until = now

    def silence_due(self, now: float) -> int:
        if now - self.last_audio <= protocol.UPLINK_GAP_SECONDS:
            return 0
        frames = int((now - self.covered_until) / protocol.UPLINK_FRAME_SECONDS)
        self.covered_until += frames * protocol.UPLINK_FRAME_SECONDS
        return frames
