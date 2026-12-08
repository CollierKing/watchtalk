"""The acknowledgment spoken as soon as a call connects."""

import asyncio
import json
import threading
import time

import httpx
import pytest
import uvicorn
from loguru import logger
from pipecat.frames.frames import TextFrame, TTSAudioRawFrame, TTSStartedFrame, TTSStoppedFrame
from pipecat.tests.utils import run_test
from websockets.asyncio.client import connect

from watchtalk_server import acknowledgment, protocol
from watchtalk_server.acknowledgment import AcknowledgmentPlayer, Acknowledgments, NoAcknowledgment, SpeakAcknowledgmentFrame
from watchtalk_server.app import WatchTalkServer, create_app
from watchtalk_server.config import ConfigError, Settings, load_profile
from watchtalk_server.protocol import ProtocolError
from watchtalk_server.fake import VOICE_PITCH, reply_tone
from watchtalk_server.pipelines import acknowledgment_pieces, cue_lines
from watchtalk_server.testclient import read_uplink_wav
from watchtalk_server.tool_settings import DEFAULT_ACKNOWLEDGMENT, ToolSettings, ToolSettingsStore

from .conftest import FIXTURES, free_port, recv_json, start_message
from .test_config import write_profile

BEARER = "b" * 44
SPEECH = read_uplink_wav(FIXTURES / "question.wav")
END = json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"})

# MARK: - Helpers


def fake_profile(acknowledgment: bool = True):
    profile = load_profile("fake")
    profile.acknowledgment = acknowledgment
    return profile


class Speaker:
    """A stand-in TTS: records what it was asked to say and answers with a short tone."""

    def __init__(self, fail: set[str | None] = frozenset()):
        self.calls: list[tuple[str | None, str]] = []
        self.fail = fail

    async def __call__(self, _profile, _env, voice, phrase) -> bytes:
        self.calls.append((voice, phrase))
        await asyncio.sleep(0)
        if voice in self.fail:
            raise RuntimeError("tts down")
        return voice.encode() if voice else b"own"


async def settle(acks: Acknowledgments):
    while acks._task is not None and not acks._task.done():
        await asyncio.sleep(0.01)


# MARK: - Profile


def test_the_local_profile_speaks_it_by_default():
    assert load_profile("local").acknowledgment and not load_profile("fake").acknowledgment


@pytest.mark.parametrize(
    ("body", "match"),
    [("acknowledgment = 1\n", "true or false")],
)
def test_invalid_acknowledgment_is_a_config_error(tmp_path, body, match):
    write_profile(tmp_path, "")
    path = tmp_path / "profiles" / "test.toml"
    text = path.read_text()
    path.write_text(text + body)
    with pytest.raises(ConfigError, match=match):
        load_profile("test", profiles_dir=tmp_path / "profiles")


def test_the_player_sits_right_before_the_output():
    assert acknowledgment_pieces(fake_profile(False)) == []
    assert isinstance(acknowledgment_pieces(load_profile("local"))[0], AcknowledgmentPlayer)


# MARK: - Player


async def test_player_pushes_the_clip_as_tts_audio_only():
    audio = bytes(range(256)) * 16  # 4 096 bytes: two 40 ms chunks and a remainder
    down, _ = await run_test(
        AcknowledgmentPlayer(),
        frames_to_send=[SpeakAcknowledgmentFrame(audio=audio), TextFrame("passes through")],
        expected_down_frames=None,
    )
    kinds = [type(f) for f in down]
    assert kinds == [TTSStartedFrame, TTSAudioRawFrame, TTSAudioRawFrame, TTSAudioRawFrame, TTSStoppedFrame, TextFrame]
    assert b"".join(f.audio for f in down if isinstance(f, TTSAudioRawFrame)) == audio
    assert all(f.sample_rate == 24000 for f in down if isinstance(f, TTSAudioRawFrame))


# MARK: - Cache


async def test_nothing_is_synthesized_before_start():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker)
    assert acks.clip("low", ToolSettings()) is None
    acks.prepare_soon(ToolSettings())
    await asyncio.sleep(0.05)
    assert speaker.calls == []


async def test_start_prepares_every_voice_default_first():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker)
    acks.start(ToolSettings())
    await settle(acks)
    assert speaker.calls == [("low", DEFAULT_ACKNOWLEDGMENT), ("high", DEFAULT_ACKNOWLEDGMENT)]
    assert acks.clip("high", ToolSettings()) == b"high"


async def test_a_profile_without_voices_uses_the_tts_voice():
    profile = fake_profile()
    profile.voices, profile.default_voice = [], None
    speaker = Speaker()
    acks = Acknowledgments(profile, speak=speaker)
    acks.start(ToolSettings())
    await settle(acks)
    assert acks.clip(None, ToolSettings()) == b"own"


async def test_a_missing_clip_is_a_silent_start_and_comes_next():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker)
    acks.start(ToolSettings(acknowledgment_on=False))
    assert acks.clip("high", ToolSettings()) is None
    await settle(acks)
    assert speaker.calls[0] == ("high", DEFAULT_ACKNOWLEDGMENT)
    assert acks.clip("high", ToolSettings()) == b"high"


async def test_off_or_unavailable_plays_nothing():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker)
    acks.start(ToolSettings())
    await settle(acks)
    assert acks.clip("low", ToolSettings(acknowledgment_on=False)) is None
    off = Acknowledgments(fake_profile(False), speak=speaker)
    off.start(ToolSettings())
    assert not off.available and off.clip("low", ToolSettings()) is None


async def test_a_new_phrase_replaces_the_clips():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker)
    acks.start(ToolSettings())
    await settle(acks)
    new = ToolSettings(acknowledgment_phrase="At your service")
    acks.prepare_soon(new)
    assert acks.prepared == set()  # The old phrase's clips are gone.
    await settle(acks)
    assert speaker.calls[-2:] == [("low", "At your service"), ("high", "At your service")]
    assert acks.clip("low", new) == b"low"


async def test_a_failed_voice_is_skipped_and_the_phrase_is_not_logged():
    lines: list[str] = []
    sink = logger.add(lines.append, level="INFO")
    try:
        speaker = Speaker(fail={"low"})
        acks = Acknowledgments(fake_profile(), speak=speaker)
        acks.start(ToolSettings(acknowledgment_phrase="Secret words"))
        await settle(acks)
        acks.clip("low", ToolSettings(acknowledgment_phrase="Secret words"))
        await settle(acks)
    finally:
        logger.remove(sink)
    assert acks.prepared == {"high"}
    assert speaker.calls.count(("low", "Secret words")) == 1  # Not tried again.
    assert any("not synthesized (RuntimeError)" in line for line in lines)
    assert not any("Secret words" in line for line in lines)


# MARK: - Tool cue clips


async def test_the_watch_clip_is_the_call_clip_or_says_why_there_is_none():
    acks = Acknowledgments(fake_profile(), speak=Speaker())
    on = ToolSettings()
    assert acks.watch_clip("high", on) is None  # Not ready yet.
    acks.start(on)
    await settle(acks)
    assert acks.watch_clip("high", on) == acks.clip("high", on) == b"high"
    for voice, settings in [("gone", on), ("high", ToolSettings(acknowledgment_on=False))]:
        with pytest.raises(NoAcknowledgment):
            acks.watch_clip(voice, settings)
    with pytest.raises(NoAcknowledgment):
        Acknowledgments(fake_profile(acknowledgment=False), speak=Speaker()).watch_clip("high", on)


async def test_cue_lines_are_prepared_after_the_phrase_in_every_voice():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker, cue_lines=["On it.", "Checking.", "On it."])
    acks.start(ToolSettings())
    await settle(acks)
    assert speaker.calls == [
        ("low", DEFAULT_ACKNOWLEDGMENT),
        ("high", DEFAULT_ACKNOWLEDGMENT),
        ("low", "On it."),
        ("low", "Checking."),
        ("high", "On it."),
        ("high", "Checking."),
    ]
    assert acks.cue_clip("high", "Checking.") == b"high"
    assert acks.cue_clip("high", "Not a cue.") is None


async def test_cue_clips_are_prepared_with_the_acknowledgment_off():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker, cue_lines=["On it."])
    acks.start(ToolSettings(acknowledgment_on=False))
    await settle(acks)
    assert speaker.calls == [("low", "On it."), ("high", "On it.")]
    assert acks.prepared == set()


async def test_a_new_phrase_keeps_the_cue_clips():
    speaker = Speaker()
    acks = Acknowledgments(fake_profile(), speak=speaker, cue_lines=["On it."])
    acks.start(ToolSettings())
    await settle(acks)
    acks.prepare_soon(ToolSettings(acknowledgment_phrase="At your service"))
    await settle(acks)
    assert speaker.calls[-2:] == [("low", "At your service"), ("high", "At your service")]
    assert acks.cue_clip("low", "On it.") == b"low"


async def test_cue_clips_need_the_player_and_a_start():
    speaker = Speaker()
    off = Acknowledgments(fake_profile(False), speak=speaker, cue_lines=["On it."])
    off.start(ToolSettings())
    await settle(off)
    assert off.cue_clip("low", "On it.") is None and speaker.calls == []
    unstarted = Acknowledgments(fake_profile(), speak=speaker, cue_lines=["On it."])
    assert unstarted.cue_clip("low", "On it.") is None
    await settle(unstarted)
    assert speaker.calls == []


async def test_a_failed_cue_clip_is_not_tried_again():
    speaker = Speaker(fail={"low"})
    acks = Acknowledgments(fake_profile(), speak=speaker, cue_lines=["On it."])
    acks.start(ToolSettings(acknowledgment_on=False))
    await settle(acks)
    assert acks.cue_clip("low", "On it.") is None
    await settle(acks)
    assert speaker.calls.count(("low", "On it.")) == 1


def test_the_local_profile_prepares_every_cue_line():
    from watchtalk_server.agent import DEFAULT_TOOL_CUE
    from watchtalk_server.tools import CUES

    assert set(cue_lines(load_profile("local"))) == {*CUES.values(), DEFAULT_TOOL_CUE}
    assert cue_lines(load_profile("fake")) == []


# MARK: - Settings


def test_phrase_and_switch_are_checked_and_kept(tmp_path):
    store = ToolSettingsStore(tmp_path / "settings.local.json", [])
    for bad in ("x" * 61, "line\nbreak", "  "):
        with pytest.raises(ValueError, match="acknowledgment"):
            store.save(ToolSettings(acknowledgment_phrase=bad))
    store.save(ToolSettings(acknowledgment_on=False, acknowledgment_phrase="At your service"))
    again = ToolSettingsStore(tmp_path / "settings.local.json", [])
    assert (again.current.acknowledgment_on, again.current.acknowledgment_phrase) == (False, "At your service")


def test_a_damaged_switch_falls_back_to_on(tmp_path):
    path = tmp_path / "settings.local.json"
    path.write_text(json.dumps({"acknowledgment_on": "no", "acknowledgment_phrase": 5}))
    current = ToolSettingsStore(path, []).current
    assert (current.acknowledgment_on, current.acknowledgment_phrase) == (True, None)


# MARK: - Calls


class Server:
    """The app on a real socket under `WatchTalkServer`, whose startup prepares the clips."""

    def __init__(self, tmp_path, settings_file: dict | None = None, clips: int = 2):
        self.clips = clips
        settings = Settings(profile=fake_profile(), tokens=[BEARER], push_store=tmp_path / "push.json")
        settings.settings_file = tmp_path / "settings.local.json"
        if settings_file is not None:
            settings.settings_file.write_text(json.dumps(settings_file))
        self.app = create_app(settings, web_root=tmp_path / "web")
        self.port = free_port()
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, ws="websockets-sansio", lifespan="off", log_level="warning"
        )
        self.server = WatchTalkServer(config, self.app)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def acks(self) -> Acknowledgments:
        return self.app.state.acknowledgments

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started or len(self.acks.prepared) < self.clips:
            if time.monotonic() > deadline:
                raise RuntimeError("server or clips not ready")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def connect(self):
        headers = {"Authorization": f"Bearer {BEARER}"}
        return connect(f"ws://127.0.0.1:{self.port}/ws", additional_headers=headers, compression=None)


async def first_turn(ws) -> tuple[float, list[dict], bytes]:
    """Seconds from `session.ready` to `agent.speaking.started`, the control messages, and the turn's audio."""
    ready_at = time.monotonic()
    first = await recv_json(ws, timeout=3)
    started_after = time.monotonic() - ready_at
    messages, audio = [first], b""
    while messages[-1]["type"] != "agent.speaking.stopped":
        message = await asyncio.wait_for(ws.recv(), 5)
        if isinstance(message, bytes):
            audio += message
        else:
            messages.append(json.loads(message))
    return started_after, messages, audio


async def test_a_call_hears_the_acknowledgment_at_once_in_its_voice(tmp_path):
    with Server(tmp_path) as server:
        async with server.connect() as ws:
            await ws.send(json.dumps(start_message(options={"transcripts": False, "voice": "high"})))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            started_after, messages, audio = await first_turn(ws)
            await ws.send(END)
    assert started_after < 0.2
    assert [(m["type"], m.get("reason")) for m in messages] == [
        ("agent.speaking.started", None), ("agent.speaking.stopped", "completed"),
    ]
    tone = reply_tone(acknowledgment.FAKE_SECONDS, pitch=VOICE_PITCH["high"])
    assert audio[:19200] == tone[:19200]


async def test_speaking_over_the_acknowledgment_interrupts_it(tmp_path, monkeypatch):
    monkeypatch.setattr(acknowledgment, "FAKE_SECONDS", 4.0)
    with Server(tmp_path) as server:
        async with server.connect() as ws:
            await ws.send(json.dumps(start_message(options={"transcripts": False})))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            assert (await recv_json(ws, timeout=3))["type"] == "agent.speaking.started"
            for start in range(0, len(SPEECH), 640):
                await ws.send(SPEECH[start : start + 640])
                await asyncio.sleep(0.02)
            events = [await recv_json(ws, timeout=5) for _ in range(2)]
            await ws.send(END)
    assert [(e["type"], e.get("reason")) for e in events] == [
        ("playback.clear", None), ("agent.speaking.stopped", "interrupted"),
    ]


async def test_turned_off_on_the_settings_page_the_call_starts_silently(tmp_path):
    with Server(tmp_path, settings_file={"acknowledgment_on": False}, clips=0) as server:
        async with server.connect() as ws:
            await ws.send(json.dumps(start_message(options={"transcripts": False})))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            with pytest.raises(TimeoutError):
                await recv_json(ws, timeout=1.5)
            await ws.send(END)


async def test_a_saved_phrase_is_prepared_before_the_next_call(tmp_path, monkeypatch):
    speaker = Speaker()
    monkeypatch.setattr(acknowledgment, "_speak", speaker)
    with Server(tmp_path) as server:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            form = {"notes_file": "", "healthsync_url": "", "time_zone": "", "tools": [],
                    "acknowledgment_on": True, "acknowledgment_phrase": "At your service"}
            saved = await client.put("/api/dashboard/settings", json=form, headers={"Sec-Fetch-Site": "same-origin"})
            assert saved.status_code == 200 and saved.json()["acknowledgment_phrase"] == "At your service"
            deadline = time.monotonic() + 5
            while len(server.acks.prepared) < 2:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.05)
    assert ("low", "At your service") in speaker.calls and ("high", "At your service") in speaker.calls


# MARK: - The Watch's own copy (section 6.12)


def test_acknowledged_option_is_parsed():
    assert protocol.parse_start(start_message(options={"acknowledged": True})).acknowledged
    assert not protocol.parse_start(start_message()).acknowledged
    with pytest.raises(ProtocolError) as error:
        protocol.parse_start(start_message(options={"acknowledged": 1}))
    assert error.value.code == "invalid_message"


async def test_the_watch_downloads_the_clip_in_its_voice(tmp_path):
    import io
    import wave

    with Server(tmp_path) as server:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            auth = {"Authorization": f"Bearer {BEARER}"}
            assert (await client.get("/voices/high/acknowledgment")).status_code == 401
            response = await client.get("/voices/high/acknowledgment", headers=auth)
            assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
            with wave.open(io.BytesIO(response.content)) as w:
                assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 24000)
                pcm = w.readframes(w.getnframes())
            assert pcm == reply_tone(acknowledgment.FAKE_SECONDS, pitch=VOICE_PITCH["high"])
            tag = response.headers["etag"]
            same = await client.get("/voices/high/acknowledgment", headers={**auth, "If-None-Match": tag})
            assert same.status_code == 304 and same.content == b""
            low = await client.get("/voices/low/acknowledgment", headers={**auth, "If-None-Match": tag})
            assert low.status_code == 200 and low.headers["etag"] != tag
            assert (await client.get("/voices/gone/acknowledgment", headers=auth)).status_code == 404


async def test_the_watch_has_no_clip_to_keep_when_it_is_off(tmp_path):
    with Server(tmp_path, settings_file={"acknowledgment_on": False}, clips=0) as server:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            response = await client.get("/voices/high/acknowledgment", headers={"Authorization": f"Bearer {BEARER}"})
    assert response.status_code == 404


async def test_a_call_the_watch_acknowledged_gets_no_second_clip(tmp_path):
    with Server(tmp_path) as server:
        async with server.connect() as ws:
            await ws.send(json.dumps(start_message(options={"transcripts": False, "acknowledged": True})))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            with pytest.raises(TimeoutError):
                await recv_json(ws, timeout=1.5)
            await ws.send(END)


async def test_the_phrase_never_enters_the_agent_context():
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair

    context = LLMContext()
    _, assistant = LLMContextAggregatorPair(context)
    await run_test(
        Pipeline([AcknowledgmentPlayer(), assistant]),
        frames_to_send=[SpeakAcknowledgmentFrame(audio=bytes(3840))],
        expected_down_frames=None,
    )
    assert context.get_messages() == []
