"""Opt-in recording of a call's voice segments (SPEC section 8.10).

The owner turns it on from the settings page for the next N Watch calls, to
collect audio for testing an owner voice check. Each segment the voice
detector cuts is saved as a WAV, with a short lead-in, as the pipeline heard
it (16 kHz mono, after the Opus decode). A manifest per call holds the
segments' times on the session clock, the final transcripts, and the call's
content-free timeline. Nothing is recorded by default, and the log stays
content-free either way.

```text
[transport input] -> SegmentRecorder -> [STT] -> TranscriptTap -> [user aggregator: VAD] ...
                        ^ audio (down)                               | VAD started/stopped (broadcast up)
                        '----------------------------------------------'
SegmentRecorder -> CallRecording.add_segment -> <root>/<call>/<n>-<start_ms>ms.wav
session end     -> CallRecording.finish      -> <root>/<call>/manifest.json
```
"""

import asyncio
import json
import os
import re
import shutil
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from loguru import logger
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

# MARK: - Constants

DEFAULT_ROOT = Path.home() / ".local" / "state" / "watchtalk" / "recordings"
# The most calls the page can ask for at once.
MAX_CALLS = 50
# Audio kept before the voice detector's start: it fires `start_secs` after
# speech began, so the lead-in covers that plus the onset itself.
LEAD_IN_SECONDS = 0.5
# A segment longer than this is saved and a new one started, so memory stays bounded.
MAX_SEGMENT_SECONDS = 30.0
MANIFEST = "manifest.json"
# `<yyyymmdd>-<hhmmss>-<first 8 of the session id>`: the only folders `delete_all` removes.
CALL_FOLDER = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")
SAMPLE_WIDTH = 2  # PCM16

# MARK: - CallRecording


@dataclass
class Segment:
    file: str
    start_ms: int
    end_ms: int


@dataclass
class CallRecording:
    """One call's folder. Writes happen off the event loop (`asyncio.to_thread`)."""

    folder: Path
    session_id: str
    started_at: str
    segments: list[Segment] = field(default_factory=list)
    transcripts: list[list] = field(default_factory=list)
    on_done: Callable[["CallRecording"], None] = lambda _: None

    def add_segment(self, pcm: bytes, sample_rate: int, start_ms: int) -> Segment:
        end_ms = start_ms + round(len(pcm) / SAMPLE_WIDTH / sample_rate * 1000)
        name = f"{len(self.segments) + 1:03d}-{start_ms}ms.wav"
        # Owner-only: the file holds the voices of whoever was in the room.
        fd = os.open(self.folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(SAMPLE_WIDTH)
            w.setframerate(sample_rate)
            w.writeframes(pcm)
        segment = Segment(name, start_ms, end_ms)
        self.segments.append(segment)
        return segment

    def transcript(self, ms: int, text: str):
        if text.strip():
            self.transcripts.append([ms, text.strip()])

    def finish(self, summary: dict):
        """Writes the manifest: segments, transcripts, and the call's content-free summary fields."""
        manifest = {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "segments": [vars(s) for s in self.segments],
            "transcripts": self.transcripts,
            **{key: summary.get(key) for key in ("profile", "client", "route", "duration_s", "ended_by", "quality", "timeline")},
        }
        fd = os.open(self.folder / MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(manifest, f, indent=1)
        self.on_done(self)
        # Section 8.4: counts only.
        logger.info(f"Session {self.session_id}: recorded {len(self.segments)} voice segments")


# MARK: - Recordings


class Recordings:
    """The recordings folder: new calls, what it holds, and deleting it all."""

    def __init__(self, root: Path = DEFAULT_ROOT):
        self.root = root
        self._active: set[Path] = set()

    def start(self, session_id: str) -> CallRecording:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = datetime.now().astimezone()
        folder = self.root / f"{now:%Y%m%d-%H%M%S}-{session_id.replace('-', '')[:8]}"
        folder.mkdir(mode=0o700)
        self._active.add(folder)
        return CallRecording(folder, session_id, now.isoformat(timespec="seconds"), on_done=self._done)

    def _done(self, recording: CallRecording):
        self._active.discard(recording.folder)

    @property
    def recording_now(self) -> bool:
        return bool(self._active)

    def _folders(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return [p for p in self.root.iterdir() if p.is_dir() and not p.is_symlink() and CALL_FOLDER.fullmatch(p.name)]

    def summary(self) -> dict:
        """How many finished calls, segments and bytes are stored."""
        calls = segments = size = 0
        for folder in self._folders():
            if folder in self._active:
                continue
            calls += 1
            for item in folder.iterdir():
                if item.is_file() and not item.is_symlink():
                    size += item.stat().st_size
                    segments += item.suffix == ".wav"
        return {"calls": calls, "segments": segments, "bytes": size}

    def delete_all(self) -> int:
        """Removes every finished call's folder; a call still recording is kept. Returns how many were removed."""
        removed = 0
        for folder in self._folders():
            if folder in self._active:
                continue
            shutil.rmtree(folder)
            removed += 1
        if removed:
            logger.info(f"Deleted {removed} recorded calls")
        return removed


# MARK: - SegmentRecorder


class SegmentRecorder(FrameProcessor):
    """Sits right after the transport input; saves each voice-detector segment of the uplink.

    Audio arrives downstream. The user aggregator's VAD broadcasts its start
    and stop frames both ways, so the upstream copies pass through here. Every
    frame is passed on unchanged.
    """

    def __init__(self, recording: CallRecording, started: float, **kwargs):
        super().__init__(**kwargs)
        self.recording = recording
        self._started = started  # The session clock's zero (`SessionMetrics.started`).
        self._lead_in: deque[bytes] = deque()
        self._lead_in_bytes = 0
        self._segment: bytearray | None = None
        self._segment_start_ms = 0
        self._sample_rate = 16000
        self._writes: set[asyncio.Task] = set()
        # The user aggregator consumes transcripts, so they are read right after STT.
        self.transcript_tap = TranscriptTap(recording, started)

    def _now_ms(self) -> int:
        return round((time.monotonic() - self._started) * 1000)

    def _ms(self, size: int) -> int:
        return round(size / SAMPLE_WIDTH / self._sample_rate * 1000)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame) and direction == FrameDirection.DOWNSTREAM:
            self._audio(frame)
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._begin()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._end()
        await self.push_frame(frame, direction)

    def _audio(self, frame: InputAudioRawFrame):
        if frame.num_channels != 1:
            return
        self._sample_rate = frame.sample_rate
        if self._segment is not None:
            self._segment += frame.audio
            if len(self._segment) >= MAX_SEGMENT_SECONDS * self._sample_rate * SAMPLE_WIDTH:
                self._end()
                self._begin(lead_in=False)
            return
        self._lead_in.append(frame.audio)
        self._lead_in_bytes += len(frame.audio)
        limit = LEAD_IN_SECONDS * self._sample_rate * SAMPLE_WIDTH
        while self._lead_in and self._lead_in_bytes - len(self._lead_in[0]) >= limit:
            self._lead_in_bytes -= len(self._lead_in.popleft())

    def _begin(self, lead_in: bool = True):
        if self._segment is not None:
            return  # Both copies of a broadcast, or a start without a stop.
        self._segment = bytearray(b"".join(self._lead_in) if lead_in else b"")
        self._segment_start_ms = self._now_ms() - self._ms(len(self._segment))
        self._lead_in.clear()
        self._lead_in_bytes = 0

    def _end(self):
        if self._segment is None:
            return
        pcm, start_ms = bytes(self._segment), self._segment_start_ms
        self._segment = None
        if pcm:
            task = asyncio.get_running_loop().create_task(
                asyncio.to_thread(self.recording.add_segment, pcm, self._sample_rate, start_ms)
            )
            self._writes.add(task)
            task.add_done_callback(self._written)

    def _written(self, task: asyncio.Task):
        self._writes.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning(f"A voice segment was not saved: {type(task.exception()).__name__}")

    async def flush(self):
        """Saves a segment still open (the call ended mid-speech) and waits for every write."""
        self._end()
        if self._writes:
            await asyncio.gather(*self._writes, return_exceptions=True)


# MARK: - TranscriptTap


class TranscriptTap(FrameProcessor):
    """Sits right after STT; notes each final transcript on the session clock. Passes every frame on."""

    def __init__(self, recording: CallRecording, started: float, **kwargs):
        super().__init__(**kwargs)
        self._recording = recording
        self._started = started

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
            self._recording.transcript(round((time.monotonic() - self._started) * 1000), frame.text)
        await self.push_frame(frame, direction)
