"""Voice samples for choosing a voice between calls (SPEC sections 6.12, 8.3).

The Watch cannot reach the server's WebSocket outside a call (section 3),
and cannot reach the app's screen during one, so it previews voices with
ordinary HTTPS requests: `GET /voices` and `GET /voices/{id}/sample`. A
sample is the preview line spoken by the profile's own TTS, synthesized
once per voice and kept in memory.
"""

import asyncio
import io
import os
import wave
from collections.abc import Mapping

from loguru import logger

from watchtalk_server import protocol
from watchtalk_server.config import Profile

# MARK: - VoiceSamples


class SampleUnavailable(Exception):
    """The profile cannot speak a sample in this voice."""


class VoiceSamples:
    """Synthesizes and caches one WAV sample per offered voice."""

    def __init__(self, profile: Profile, env: Mapping[str, str] | None = None):
        self._profile = profile
        self._env = os.environ if env is None else env
        self._cache: dict[str, bytes] = {}
        # One synthesis at a time: it competes with calls for the CPU.
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        """Samples need a voice list to choose from."""
        return bool(self._profile.voices)

    async def sample(self, voice: str) -> bytes:
        """The voice's sample as a 24 kHz mono 16-bit WAV file."""
        if not self.available or not self._profile.offers_voice(voice):
            raise SampleUnavailable(voice)
        async with self._lock:
            if voice not in self._cache:
                pcm = await self._synthesize(voice)
                if not pcm:
                    raise SampleUnavailable(voice)
                self._cache[voice] = wav(pcm)
                logger.info(f"Voice sample ready ({len(pcm) // 48} ms)")
            return self._cache[voice]

    async def _synthesize(self, voice: str) -> bytes:
        if self._profile.kind == "fake":
            from watchtalk_server.fake import PREVIEW_SECONDS, VOICE_PITCH, reply_tone

            return reply_tone(PREVIEW_SECONDS, pitch=VOICE_PITCH.get(voice, VOICE_PITCH["low"]))
        from watchtalk_server.pipelines import PREVIEW_LINE

        return await speak_line(self._profile, self._env, voice, PREVIEW_LINE)


async def speak_line(profile: Profile, env: Mapping[str, str], voice: str | None, line: str) -> bytes:
    """Runs `line` through the profile's TTS service alone and collects its audio (24 kHz mono PCM16).

    Used for voice samples and the acknowledgment; `voice` None is the service's own voice.
    """
    from pipecat.frames.frames import EndFrame, Frame, TTSAudioRawFrame, TTSSpeakFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.workers.runner import WorkerRunner

    from watchtalk_server.pipelines import tts_service

    chunks: list[bytes] = []

    class Collector(FrameProcessor):
        async def process_frame(self, frame: Frame, direction: FrameDirection):
            await super().process_frame(frame, direction)
            if isinstance(frame, TTSAudioRawFrame):
                chunks.append(frame.audio)
            else:
                await self.push_frame(frame, direction)

    worker = PipelineWorker(
        Pipeline([tts_service(profile, env, voice), Collector()]),
        params=PipelineParams(audio_out_sample_rate=protocol.DOWNLINK_SAMPLE_RATE),
        enable_rtvi=False,
        idle_timeout_secs=None,
    )
    await worker.queue_frames([TTSSpeakFrame(line, append_to_context=False), EndFrame()])
    await asyncio.wait_for(WorkerRunner(handle_sigint=False).run(worker), timeout=60)
    return b"".join(chunks)


def wav(pcm: bytes) -> bytes:
    """24 kHz mono 16-bit PCM as a WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(protocol.DOWNLINK_SAMPLE_RATE)
        w.writeframes(pcm)
    return out.getvalue()
