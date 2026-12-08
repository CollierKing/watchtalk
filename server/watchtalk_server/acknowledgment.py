"""The acknowledgment spoken as soon as a call connects (SPEC sections 6.7, 8.3, 8.7).

A short fixed phrase, "Hail, my lord" by default, synthesized ahead of time
by the profile's own TTS in every offered voice and kept in memory. Right
after `session.ready` the session plays the clip as an ordinary agent turn,
so the wearer hears the agent at once: no model call and no TTS wait.

```text
[startup / settings saved] -> [TTS, one voice at a time] -> cache (phrase, voice) -> PCM
[session.ready] -> SpeakAcknowledgmentFrame(PCM) -> AcknowledgmentPlayer -> [output transport]
```

The phrase never enters the agent's context: the player pushes audio only,
no text frames. A clip that is not ready yet means a silent start, as before.

The tool cue lines ("On it.", "Checking.", "One sec.") are prepared
the same way, after the phrase, so a slow tool turn's line plays without
the TTS wait (`agent.ToolCue`). A cue clip not ready yet goes through the
TTS, as before.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from loguru import logger
from pipecat.frames.frames import DataFrame, Frame, TTSAudioRawFrame, TTSStartedFrame, TTSStoppedFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from watchtalk_server import protocol
from watchtalk_server.config import Profile
from watchtalk_server.tool_settings import DEFAULT_ACKNOWLEDGMENT, ToolSettings

# The `fake` profile's acknowledgment: a short chime in the voice's pitch.
FAKE_SECONDS = 0.5
CHUNK_BYTES = protocol.DOWNLINK_SAMPLE_RATE * 2 // 25  # 40 ms

Speak = Callable[[Profile, Mapping[str, str], str | None, str], Awaitable[bytes]]

# MARK: - Frames


@dataclass
class SpeakAcknowledgmentFrame(DataFrame):
    """Asks `AcknowledgmentPlayer` to play a prepared clip (24 kHz mono PCM16)."""

    audio: bytes = b""


class AcknowledgmentPlayer(FrameProcessor):
    """Sits right before the output transport and turns a `SpeakAcknowledgmentFrame` into TTS audio.

    The output transport paces the audio, reports the turn (`agent.speaking.*`)
    and drops what is left on an interruption, as for any reply. Only audio is
    pushed, so the context aggregator after the output records nothing.
    """

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if not isinstance(frame, SpeakAcknowledgmentFrame):
            await self.push_frame(frame, direction)
            return
        await self.push_frame(TTSStartedFrame())
        for start in range(0, len(frame.audio), CHUNK_BYTES):
            await self.push_frame(
                TTSAudioRawFrame(
                    audio=frame.audio[start : start + CHUNK_BYTES],
                    sample_rate=protocol.DOWNLINK_SAMPLE_RATE,
                    num_channels=1,
                )
            )
        await self.push_frame(TTSStoppedFrame())


# MARK: - Acknowledgments


class NoAcknowledgment(Exception):
    """Calls in this voice start without the acknowledgment: it is off, or the voice is not offered."""


class Acknowledgments:
    """Prepares and caches the acknowledgment clip of the current phrase, and the tool cue clips, in each voice.

    Nothing is synthesized until `start` (the server calls it once it is
    listening), so building an app in tests never runs a TTS. Clips are
    prepared one at a time: the phrase in every voice, then each cue line in
    every voice; the voice a call last asked for first, then the default
    voice, then the rest. A phrase clip whose synthesis failed is not tried
    again until the phrase changes, and a failed cue clip is not tried again.
    """

    def __init__(
        self,
        profile: Profile,
        env: Mapping[str, str] | None = None,
        speak: Speak | None = None,
        cue_lines: Sequence[str] = (),
    ):
        self._profile = profile
        self._env = os.environ if env is None else env
        self._speak = speak or _speak
        self._started = False
        self._phrase: str | None = None
        self._phrase_on = False
        self._cache: dict[str | None, bytes] = {}
        self._failed: set[str | None] = set()
        self._cue_lines = list(dict.fromkeys(cue_lines))
        self._cues: dict[tuple[str, str | None], bytes] = {}
        self._cues_failed: set[tuple[str, str | None]] = set()
        self._first: str | None = None
        self._task: asyncio.Task | None = None

    @property
    def available(self) -> bool:
        """The profile speaks one (`acknowledgment` in its file) with a TTS the server runs itself."""
        return self._profile.acknowledgment

    @property
    def voices(self) -> list[str | None]:
        """The voices to prepare: each offered voice, default first; `None` for the TTS's own voice."""
        ids = [v.id for v in self._profile.voices]
        if not ids:
            return [None]
        default = self._profile.default_voice
        return [default, *(v for v in ids if v != default)]

    @property
    def prepared(self) -> set[str | None]:
        """The voices whose clip of the current phrase is ready."""
        return set(self._cache)

    def start(self, settings: ToolSettings):
        """Begins preparing clips for `settings`. Needs a running event loop."""
        self._started = True
        self.prepare_soon(settings)

    def clip(self, voice: str | None, settings: ToolSettings) -> bytes | None:
        """The clip a call with these settings plays in `voice`, or None for a silent start.

        A clip not ready yet is prepared next, for the following call.
        """
        if not self.available or not settings.acknowledgment_on:
            return None
        if _phrase(settings) == self._phrase and voice in self._cache:
            return self._cache[voice]
        self._first = voice
        self.prepare_soon(settings)
        return None

    def watch_clip(self, voice: str, settings: ToolSettings) -> bytes | None:
        """The clip the Watch keeps to play itself as a call connects (section 6.12), or None: not ready yet.

        Raises `NoAcknowledgment` when a call in `voice` would start without one.
        """
        if not self.available or not settings.acknowledgment_on or voice not in self.voices:
            raise NoAcknowledgment
        return self.clip(voice, settings)

    def cue_clip(self, voice: str | None, line: str) -> bytes | None:
        """The prepared clip of a tool cue line in `voice`, or None: the line then goes through the TTS.

        A voice not prepared yet is prepared next, for the following cue.
        """
        if not self.available:
            return None
        if (clip := self._cues.get((line, voice))) is not None:
            return clip
        if line in self._cue_lines:
            self._first = voice
            self._prepare_missing()
        return None

    def prepare_soon(self, settings: ToolSettings):
        """Prepares any missing clip in the background; a new phrase drops the old phrase clips.

        With the acknowledgment off, only the cue clips are prepared.
        """
        if not self._started or not self.available:
            return
        self._phrase_on = settings.acknowledgment_on
        if settings.acknowledgment_on and (phrase := _phrase(settings)) != self._phrase:
            self._phrase = phrase
            self._cache = {}
            self._failed = set()
        self._prepare_missing()

    def _prepare_missing(self):
        if self._started and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._prepare())

    def _next(self) -> tuple[bool, str, str | None] | None:
        """The next clip to prepare: whether it is a cue, its line and its voice."""
        voices = self._order()
        if self._phrase_on and self._phrase is not None:
            for voice in voices:
                if voice not in self._cache and voice not in self._failed:
                    return False, self._phrase, voice
        for voice in voices:
            for line in self._cue_lines:
                if (line, voice) not in self._cues and (line, voice) not in self._cues_failed:
                    return True, line, voice
        return None

    async def _prepare(self):
        while (job := self._next()) is not None:
            cue, line, voice = job
            try:
                pcm = await self._speak(self._profile, self._env, voice, line)
            except Exception as e:
                # Section 8.4: never the phrase, which the owner typed.
                logger.warning(f"{'Tool cue' if cue else 'Acknowledgment'} not synthesized ({type(e).__name__})")
                pcm = b""
            if cue:
                if pcm:
                    self._cues[(line, voice)] = pcm
                else:
                    self._cues_failed.add((line, voice))
            elif line == self._phrase:  # Else the phrase changed meanwhile; start over with the new one.
                if pcm:
                    self._cache[voice] = pcm
                else:
                    self._failed.add(voice)
        if self._cache:
            logger.info(f"Acknowledgment ready in {len(self._cache)} of {len(self.voices)} voices")
        if self._cues:
            logger.info(f"Tool cues ready: {len(self._cues)} of {len(self._cue_lines) * len(self.voices)} clips")

    def _order(self) -> list[str | None]:
        voices = self.voices
        if self._first in voices:
            voices = [self._first, *(v for v in voices if v != self._first)]
        return voices


def _phrase(settings: ToolSettings) -> str:
    return settings.acknowledgment_phrase or DEFAULT_ACKNOWLEDGMENT


async def _speak(profile: Profile, env: Mapping[str, str], voice: str | None, phrase: str) -> bytes:
    if profile.kind == "fake":
        from watchtalk_server.fake import VOICE_PITCH, reply_tone

        return reply_tone(FAKE_SECONDS, pitch=VOICE_PITCH.get(voice or "", VOICE_PITCH["low"]))
    from watchtalk_server.samples import speak_line

    return await speak_line(profile, env, voice, phrase)
