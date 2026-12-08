"""The `fake` profile's stand-in agent. Development and tests only, not a provider.

It answers every user turn with a fixed tone, pushed as TTS audio, so the
whole server path (VAD, turn detection, interruption, pacing, wire protocol)
runs without provider keys or network access. A reply to a user turn is
framed as a model response (`LLMFullResponseStartFrame`), so the session's
answer and false-cancel counts see it as a model turn. Its two voices are the tone
in a low or a high pitch; a voice preview is a shorter tone.
"""

import math
from array import array

from pipecat.frames.frames import (
    DataFrame,
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSSpeakFrame,
    TTSStoppedFrame,
    TTSUpdateSettingsFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from watchtalk_server import protocol

# MARK: - Tone


# The fake profile's voices: the chime's base pitch in Hz.
VOICE_PITCH = {"low": 440.0, "high": 880.0}
PREVIEW_SECONDS = 1.0


def reply_tone(seconds: float, sample_rate: int = protocol.DOWNLINK_SAMPLE_RATE, pitch: float = 440.0) -> bytes:
    """A two-note chime as PCM16 mono, with short fades so it does not click."""
    count = int(seconds * sample_rate)
    fade = int(0.01 * sample_rate)
    samples = array("h")
    for i in range(count):
        note = pitch if (i // (sample_rate // 4)) % 2 == 0 else pitch * 1.5
        gain = min(1.0, i / fade, (count - i) / fade)
        samples.append(int(0.25 * 32767 * gain * math.sin(2 * math.pi * note * i / sample_rate)))
    return samples.tobytes()


# MARK: - CannedReply


class SpeakCannedReplyFrame(DataFrame):
    """Asks `CannedReply` to speak (used for the greeting)."""


class CannedReply(FrameProcessor):
    """Speaks a fixed reply after each user turn; stops on interruption.

    Acts as the TTS for voice frames (section 6.5): `TTSUpdateSettingsFrame`
    changes the pitch and `TTSSpeakFrame` speaks a short preview tone.
    """

    def __init__(self, seconds: float = 3.0, voice: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self._seconds = seconds
        self._pitch = VOICE_PITCH.get(voice or "", VOICE_PITCH["low"])
        self._task = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            await self._stop()
        elif isinstance(frame, TTSUpdateSettingsFrame):
            if frame.delta is not None and isinstance(frame.delta.voice, str):
                self._pitch = VOICE_PITCH.get(frame.delta.voice, self._pitch)
            return
        elif isinstance(frame, TTSSpeakFrame):
            await self._start(PREVIEW_SECONDS)
            return
        elif isinstance(frame, SpeakCannedReplyFrame):
            await self._start(self._seconds)
            return
        elif isinstance(frame, UserStoppedSpeakingFrame):
            await self._start(self._seconds, model_turn=True)
        await self.push_frame(frame, direction)

    async def _start(self, seconds: float, model_turn: bool = False):
        await self._stop()
        self._task = self.create_task(self._speak(reply_tone(seconds, pitch=self._pitch), model_turn))

    async def _stop(self):
        if self._task:
            await self.cancel_task(self._task)
            self._task = None

    async def _speak(self, audio: bytes, model_turn: bool = False):
        # Like a TTS service: push the whole reply at once; the output
        # transport paces it at real time and drops it on interruption.
        chunk = protocol.DOWNLINK_SAMPLE_RATE * 2 // 25  # 40 ms
        if model_turn:
            await self.push_frame(LLMFullResponseStartFrame())
        await self.push_frame(TTSStartedFrame())
        for start in range(0, len(audio), chunk):
            await self.push_frame(
                TTSAudioRawFrame(
                    audio=audio[start : start + chunk],
                    sample_rate=protocol.DOWNLINK_SAMPLE_RATE,
                    num_channels=1,
                )
            )
        await self.push_frame(TTSStoppedFrame())
        if model_turn:
            await self.push_frame(LLMFullResponseEndFrame())
