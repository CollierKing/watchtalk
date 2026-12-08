"""Opt-in voice segment recording (SPEC section 8.10): the recorder, the setting, the API."""

import asyncio
import json
import time
import wave
from dataclasses import replace
from types import SimpleNamespace

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.tests.utils import run_test

from watchtalk_server.config import load_settings
from watchtalk_server.recordings import LEAD_IN_SECONDS, MANIFEST, Recordings, SegmentRecorder
from watchtalk_server.session import WireSession
from watchtalk_server.testclient import read_uplink_wav
from watchtalk_server.tool_settings import ToolSettingsStore

from .conftest import FIXTURES
from .test_settings import BASE_ENV, LOCAL_TOOLS, form, make_app

RATE = 16000
FRAME_BYTES = 640  # 20 ms of 16 kHz PCM16
RECORDINGS = "/api/dashboard/recordings"

# MARK: - Helpers


def frames_of(pcm: bytes) -> list[InputAudioRawFrame]:
    return [
        InputAudioRawFrame(audio=pcm[i : i + FRAME_BYTES], sample_rate=RATE, num_channels=1)
        for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)
    ]


def tone(seconds: float, value: int) -> bytes:
    return value.to_bytes(2, "little", signed=True) * int(seconds * RATE)


def wav_frames(path) -> bytes:
    with wave.open(str(path)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2)
        return w.readframes(w.getnframes())


# MARK: - SegmentRecorder


async def test_a_segment_holds_the_lead_in_and_the_speech_until_the_stop(tmp_path):
    recordings = Recordings(tmp_path / "rec")
    recording = recordings.start("0c4277e8-3e8f-4f18-972e-367233808be6")
    recorder = SegmentRecorder(recording, time.monotonic())
    before, speech, after = tone(1.0, 1), tone(0.6, 2), tone(0.4, 3)
    sent = [
        *frames_of(before), VADUserStartedSpeakingFrame(), *frames_of(speech),
        VADUserStoppedSpeakingFrame(), *frames_of(after),
    ]
    await run_test(recorder, frames_to_send=sent, expected_down_frames=None)
    await recorder.flush()

    [segment] = recording.segments
    pcm = wav_frames(recording.folder / segment.file)
    lead_in = pcm[: len(pcm) - len(speech)]
    # The lead-in is the last LEAD_IN_SECONDS before the start, then the speech; nothing after the stop.
    assert pcm.endswith(speech) and set(lead_in[::2]) == {1}
    assert abs(len(lead_in) / 2 / RATE - LEAD_IN_SECONDS) <= 0.02
    assert segment.end_ms - segment.start_ms == round(len(pcm) / 2 / RATE * 1000)
    assert (recording.folder / segment.file).stat().st_mode & 0o777 == 0o600


async def test_every_frame_passes_on_unchanged(tmp_path):
    recorder = SegmentRecorder(Recordings(tmp_path / "rec").start("a" * 32), time.monotonic())
    sent = [VADUserStartedSpeakingFrame(), *frames_of(tone(0.1, 5)), VADUserStoppedSpeakingFrame()]
    down, _ = await run_test(recorder, frames_to_send=sent, expected_down_frames=None)
    assert [type(f) for f in down] == [type(f) for f in sent]


async def test_a_call_ending_mid_speech_still_saves_its_segment(tmp_path):
    recording = Recordings(tmp_path / "rec").start("b" * 32)
    recorder = SegmentRecorder(recording, time.monotonic())
    await run_test(recorder, frames_to_send=[VADUserStartedSpeakingFrame(), *frames_of(tone(0.3, 7))], expected_down_frames=None)
    await recorder.flush()
    assert len(recording.segments) == 1


class RealTime(FrameProcessor):
    """Lets audio frames through every 20 ms, as the Watch's uplink arrives.

    Paced against one clock, so a slow machine's late wake-ups do not add up
    and shift the speech later than the fixture has it.
    """

    def __init__(self):
        super().__init__()
        self._due: float | None = None

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            now = time.monotonic()
            self._due = (self._due or now) + FRAME_BYTES / 2 / RATE
            await asyncio.sleep(max(0.0, self._due - now))
        await self.push_frame(frame, direction)


async def test_the_real_vad_broadcast_reaches_the_recorder_upstream(tmp_path):
    """In the cascade the recorder sits before the user aggregator, whose VAD broadcasts up to it."""
    recording = Recordings(tmp_path / "rec").start("c" * 32)
    recorder = SegmentRecorder(recording, time.monotonic())
    user, _ = LLMContextAggregatorPair(LLMContext(), user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()))
    speech = read_uplink_wav(FIXTURES / "question.wav")
    silence = bytes(RATE * 2)  # 1 s, so the VAD's stop fires
    await run_test(
        Pipeline([RealTime(), recorder, user]), frames_to_send=frames_of(silence + speech + silence),
        expected_down_frames=None,
    )
    await recorder.flush()

    assert recording.segments, "no segment: the VAD frames did not reach the recorder"
    # The segments cover the spoken part of the fixture, with lead-ins, and not the silence around it.
    seconds = len(speech) / 2 / RATE
    voiced = sum(s.end_ms - s.start_ms for s in recording.segments) / 1000
    assert 0.6 * seconds <= voiced <= seconds + len(recording.segments) * LEAD_IN_SECONDS + 0.5
    assert 0.5 <= recording.segments[0].start_ms / 1000 <= 1.2  # the speech starts 1 s in


async def test_the_tap_notes_final_transcripts_only(tmp_path):
    recording = Recordings(tmp_path / "rec").start("a" * 32)
    recorder = SegmentRecorder(recording, time.monotonic())
    sent = [
        InterimTranscriptionFrame("what ti", "u", "t"), TranscriptionFrame(" What time is it? ", "u", "t"),
        TranscriptionFrame("  ", "u", "t"),
    ]
    down, _ = await run_test(recorder.transcript_tap, frames_to_send=sent, expected_down_frames=None)
    assert len(down) == 3 and [text for _, text in recording.transcripts] == ["What time is it?"]


# MARK: - Recordings folder


def test_manifest_summary_and_delete(tmp_path):
    recordings = Recordings(tmp_path / "rec")
    recording = recordings.start("d" * 32)
    recording.add_segment(tone(0.5, 1), RATE, 1200)
    recording.transcript(1900, " What time is it? ")
    assert recordings.recording_now and recordings.summary()["calls"] == 0  # still recording
    recording.finish({"profile": "local", "timeline": [[1200, "vad_started"]], "quality": {"answered": 1}, "prompt": "x"})

    manifest = json.loads((recording.folder / MANIFEST).read_text())
    assert manifest["segments"] == [{"file": "001-1200ms.wav", "start_ms": 1200, "end_ms": 1700}]
    assert manifest["transcripts"] == [[1900, "What time is it?"]]
    assert manifest["timeline"] == [[1200, "vad_started"]] and "prompt" not in manifest
    assert recordings.summary() == {"calls": 1, "segments": 1, "bytes": sum(p.stat().st_size for p in recording.folder.iterdir())}
    assert (tmp_path / "rec").stat().st_mode & 0o777 == 0o700

    other = tmp_path / "rec" / "keep-me"
    other.mkdir()
    assert recordings.delete_all() == 1
    assert recordings.summary()["calls"] == 0 and other.is_dir()  # only call folders are removed


def test_delete_keeps_a_call_still_recording(tmp_path):
    recordings = Recordings(tmp_path / "rec")
    live = recordings.start("e" * 32)
    assert recordings.delete_all() == 0 and live.folder.is_dir()


# MARK: - Which calls record


def session_for(tmp_path, platform: str, record_calls: int, env=BASE_ENV):
    settings = load_settings(env)
    store = ToolSettingsStore(tmp_path / "settings.local.json", settings.profile_tools)
    store.update(lambda current: replace(current, record_calls=record_calls))
    recordings = Recordings(tmp_path / "rec")
    session = WireSession(SimpleNamespace(headers={}), settings, tool_settings=store, recordings=recordings)
    session.metrics.client = {"platform": platform}
    return session, store


async def test_a_watch_call_records_and_counts_down(tmp_path):
    session, store = session_for(tmp_path, "watchOS", 2)
    assert await session._start_recording() is not None
    assert store.current.record_calls == 1
    assert json.loads(store.path.read_text())["record_calls"] == 1


async def test_test_client_calls_and_zero_never_record(tmp_path):
    session, store = session_for(tmp_path, "macOS", 2)
    assert await session._start_recording() is None and store.current.record_calls == 2
    session, store = session_for(tmp_path / "off", "watchOS", 0)
    assert await session._start_recording() is None and not (tmp_path / "off" / "rec").exists()


async def test_the_fake_profile_never_records(tmp_path):
    session, store = session_for(tmp_path, "watchOS", 2, {**BASE_ENV, "WATCHTALK_PROFILE": "fake"})
    assert await session._start_recording() is None and store.current.record_calls == 2


# MARK: - API


def test_recordings_api_sets_counts_and_deletes(tmp_path):
    client, store = make_app(tmp_path, WATCHTALK_RECORDINGS_DIR=str(tmp_path / "rec"))
    shown = client.get(RECORDINGS).json()
    assert (shown["record_calls"], shown["calls"], shown["segments"], shown["recording_now"]) == (0, 0, 0, False)
    assert shown["folder"] == str(tmp_path / "rec")

    assert client.put(RECORDINGS, json={"record_calls": 5}).json()["record_calls"] == 5
    assert store.current.record_calls == 5
    for bad in (51, -1, "5", True, None, 2.0):
        assert client.put(RECORDINGS, json={"record_calls": bad}).status_code == 400
    assert store.current.record_calls == 5

    recording = client.app.state.recordings.start("f" * 32)
    recording.add_segment(tone(0.2, 1), RATE, 0)
    recording.finish({})
    assert client.get(RECORDINGS).json()["segments"] == 1
    assert client.delete(RECORDINGS).json()["calls"] == 0


def test_saving_the_settings_form_keeps_the_calls_left(tmp_path):
    client, store = make_app(tmp_path, WATCHTALK_RECORDINGS_DIR=str(tmp_path / "rec"))
    client.put(RECORDINGS, json={"record_calls": 3})
    store.take_recording()  # a call started while the page was open
    assert client.put("/api/dashboard/settings", json=form(tools=LOCAL_TOOLS)).status_code == 200
    assert store.current.record_calls == 2


def test_another_site_cannot_delete_or_start_recordings(tmp_path):
    client, store = make_app(tmp_path, WATCHTALK_RECORDINGS_DIR=str(tmp_path / "rec"))
    cross = {"Sec-Fetch-Site": "cross-site"}
    assert client.delete(RECORDINGS, headers=cross).status_code == 403
    assert client.put(RECORDINGS, json={"record_calls": 5}, headers=cross).status_code == 403
    assert store.current.record_calls == 0


def test_an_invalid_saved_count_is_ignored(tmp_path):
    path = tmp_path / "settings.local.json"
    for bad in ("3", 99, True):
        path.write_text(json.dumps({"record_calls": bad}))
        assert ToolSettingsStore(path, LOCAL_TOOLS).current.record_calls == 0
    path.write_text(json.dumps({"record_calls": 4}))
    assert ToolSettingsStore(path, LOCAL_TOOLS).current.record_calls == 4
