"""MLX Whisper speech-to-text that says why a voice segment gave no text (SPEC section 8.4).

Pipecat's `WhisperSTTServiceMLX` drops a segment's text in three places: Whisper
found no words, its no-speech probability reached the threshold, or the segment
compresses like Whisper repeating itself. A dropped short reply ("No, thank you.")
then leaves the user turn empty with no trace of which filter dropped it. This
service filters the same way and adds a content-free timeline event for each
empty segment, so threshold tuning can aim at the filter that did it.

```text
[VAD segment] -> mlx_whisper.transcribe -> segments -> transcript()
                                                       |-> text -> TranscriptionFrame
                                                       '-> none -> AgentEventFrame("stt_empty:<reason>:<p>")
```

The event names the reason and the segment's highest no-speech probability,
never any text.
"""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, cast

import numpy as np
from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.utils.types import assert_given, require_given
from pipecat.services.whisper.stt import WhisperSTTServiceMLX
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from watchtalk_server.frames import AgentEventFrame

# Above this zlib compression ratio a segment is Whisper repeating itself, not speech:
# Whisper's own `compression_ratio_threshold`, which Pipecat 1.16 also uses.
# Pipecat 1.15 matched a ratio of exactly 10/18, which is every 10-byte text
# ("Thank you.", "No thanks."), so it dropped real replies.
HALLUCINATION_RATIO = 2.4

# MARK: - Transcript


@dataclass(frozen=True)
class Transcript:
    """A segment's text after the filters, or why there is none."""

    text: str | None
    # `no_segments`, `no_speech`, `hallucination` or `blank`; None when there is text.
    reason: str | None = None
    # The highest no-speech probability among Whisper's segments.
    no_speech_prob: float = 0.0

    @property
    def event(self) -> str:
        return f"stt_empty:{self.reason}:{self.no_speech_prob:.2f}"


def transcript(segments: list[dict[str, Any]], no_speech_threshold: float | None) -> Transcript:
    """The text Pipecat's MLX service would keep from Whisper's `segments`, and why none was kept."""
    probs = [float(s.get("no_speech_prob", 0.0)) for s in segments]
    top = max(probs, default=0.0)
    if not segments:
        return Transcript(None, "no_segments")
    text = ""
    dropped: set[str] = set()
    for segment, prob in zip(segments, probs, strict=True):
        if float(segment.get("compression_ratio", 0.0)) > HALLUCINATION_RATIO:
            dropped.add("hallucination")
        elif no_speech_threshold is not None and prob >= no_speech_threshold:
            dropped.add("no_speech")
        else:
            text += f"{segment.get('text', '')} "
    if text.strip():
        return Transcript(text, no_speech_prob=top)
    # A segment can only be dropped by one filter; when they differ, no-speech is the one to tune.
    reason = "no_speech" if "no_speech" in dropped else ("hallucination" if dropped else "blank")
    return Transcript(None, reason, top)


# MARK: - WhisperMLXSTT


class WhisperMLXSTT(WhisperSTTServiceMLX):
    """`WhisperSTTServiceMLX` that reports each segment it drops as a timeline event."""

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        try:
            import mlx_whisper

            await self.start_processing_metrics()
            audio_float = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
            language = cast("Language | None", assert_given(self._settings.language))
            chunk = await asyncio.to_thread(
                mlx_whisper.transcribe,
                audio_float,
                path_or_hf_repo=require_given(self._settings.model, "Whisper model"),
                temperature=assert_given(self._settings.temperature),
                language=language,
            )
            result = transcript(chunk.get("segments", []), assert_given(self._settings.no_speech_prob))
            await self.stop_processing_metrics()
            if result.text is None:
                await self.push_frame(AgentEventFrame(result.event))
                return
            await self._handle_transcription(result.text, True, language)
            yield TranscriptionFrame(result.text, self._user_id, time_now_iso8601(), language)
        except Exception as e:  # noqa: BLE001 - as Pipecat's service: a failed segment becomes an error frame
            yield ErrorFrame(error=f"Unknown error occurred: {e}")
