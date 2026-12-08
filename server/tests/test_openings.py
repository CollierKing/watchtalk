"""A ring's or call back's first line, prepared before the call connects (SPEC section 6.17)."""

import asyncio
import io
import json
import time
import wave

import httpx
import pytest
from fastapi.testclient import TestClient
from websockets.asyncio.client import connect

from watchtalk_server import protocol
from watchtalk_server.app import create_app
from watchtalk_server.config import load_profile
from watchtalk_server.openings import Openings, prepared, ring_key, voicemail_key, write_with_agent_model
from watchtalk_server.pipelines import GREETED_NOTE
from watchtalk_server.push import DeviceStore, Ringer
from watchtalk_server.voicemail import RING_GREETING, VoicemailStore, Voicemails, ring_opening

from .conftest import recv_json, start_message
from .test_push import AUTH, BEARER, DEVICE, FakeApns, ThreadedServer, make_settings

REASON = "The user has not logged lunch today. Ask what they had for lunch and log it."
LINE = "You haven't logged lunch yet. What did you have?"
# 0.2 s of a pattern no chime has, so the test can tell the prepared line's audio apart.
LINE_PCM = bytes([1, 2, 3, 4]) * 2400

# MARK: - Fakes


class Writer:
    """A stand-in agent model: records each opening it writes for, and can wait or fail."""

    def __init__(self, text: str = LINE, fail: bool = False):
        self.text = text
        self.fail = fail
        self.openings = []
        self.gate: asyncio.Event | None = None

    async def __call__(self, _profile, opening) -> str:
        self.openings.append(opening)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("model down")
        return self.text


class Speaker:
    def __init__(self):
        self.voices: list[str | None] = []

    async def __call__(self, _profile, _env, voice, text) -> bytes:
        self.voices.append(voice)
        return LINE_PCM


def profile(acknowledgment: bool = True):
    p = load_profile("fake")
    p.acknowledgment = acknowledgment
    return p


async def settled(openings: Openings, key: str):
    while openings.preparing(key):
        await asyncio.sleep(0.01)


class Rig:
    """The app with prepared openings on the fake profile, a fake APNs and one registered Watch."""

    def __init__(self, apns, tmp_path, writer: Writer | None = None):
        self.writer = writer or Writer()
        self.speaker = Speaker()
        store = DeviceStore(tmp_path / "devices.json")
        store.register(DEVICE, "production")
        self.ringer = Ringer(apns, store, client=FakeApns().client())
        settings = make_settings(apns)
        settings.profile.acknowledgment = True
        self.openings = Openings(settings.profile, env={}, write=self.writer, speak=self.speaker)
        self.voicemails = Voicemails(settings.profile, VoicemailStore(tmp_path / "voicemail"), self.ringer, env={})
        self.app = create_app(
            settings, ringer=self.ringer, voicemails=self.voicemails, openings=self.openings,
            web_root=tmp_path / "web",
        )


def pcm_of(wav_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (protocol.DOWNLINK_SAMPLE_RATE, 1, 2)
        return w.readframes(w.getnframes())


# MARK: - Openings


async def test_a_line_is_written_without_a_greeting_and_spoken_in_the_voice():
    writer, speaker = Writer(), Speaker()
    openings = Openings(profile(), env={}, write=writer, speak=speaker)
    openings.prepare("ring:A", ring_opening(REASON), "high", 60)
    assert openings.preparing("ring:A") and openings.has("ring:A")
    await settled(openings, "ring:A")
    line = openings.ready("ring:A")
    assert (line.text, line.voice, line.pcm) == (LINE, "high", LINE_PCM)
    assert writer.openings[0].instruction == f"{RING_GREETING} {GREETED_NOTE}"
    # The ring's own opening is left as it was.
    assert ring_opening(REASON).instruction == RING_GREETING
    assert await openings.take("ring:A") == line and not openings.has("ring:A")


async def test_an_unknown_voice_is_the_default():
    openings = Openings(profile(), env={}, write=Writer(), speak=Speaker())
    openings.prepare("ring:A", ring_opening(REASON), "nobody", 60)
    assert (await openings.take("ring:A")).voice == "low"


@pytest.mark.parametrize("writer", [Writer(fail=True), Writer(text="  ")])
async def test_a_line_not_written_is_none(writer):
    openings = Openings(profile(), env={}, write=writer, speak=Speaker())
    openings.prepare("ring:A", ring_opening(REASON), None, 60)
    await settled(openings, "ring:A")
    assert openings.ready("ring:A") is None and not openings.has("ring:A")
    assert await openings.take("ring:A") is None


async def test_a_line_not_spoken_is_none():
    async def mute(*_):
        raise RuntimeError("tts down")

    openings = Openings(profile(), env={}, write=Writer(), speak=mute)
    openings.prepare("ring:A", ring_opening(REASON), None, 60)
    assert await openings.take("ring:A") is None


async def test_a_profile_that_cannot_play_it_prepares_nothing():
    writer = Writer()
    openings = Openings(profile(acknowledgment=False), env={}, write=writer, speak=Speaker())
    openings.prepare("ring:A", ring_opening(REASON), None, 60)
    assert not openings.has("ring:A") and writer.openings == []


async def test_a_session_waits_for_a_line_being_prepared_then_gives_up():
    writer = Writer()
    writer.gate = asyncio.Event()
    openings = Openings(profile(), env={}, write=writer, speak=Speaker())
    openings.prepare("ring:A", ring_opening(REASON), None, 60)
    assert await openings.take("ring:A", timeout=0.05) is None
    openings.prepare("ring:B", ring_opening(REASON), None, 60)
    asyncio.get_running_loop().call_later(0.05, writer.gate.set)
    assert (await openings.take("ring:B", timeout=2)).text == LINE


async def test_lines_expire_and_the_oldest_go_past_the_limit():
    now = [1000.0]
    openings = Openings(profile(), env={}, write=Writer(), speak=Speaker(), clock=lambda: now[0])
    openings.prepare("ring:A", ring_opening(REASON), None, 60)
    now[0] += 61
    assert not openings.has("ring:A")
    for i in range(13):
        openings.prepare(f"voicemail:{i}", ring_opening(REASON), None, 100 + i)
    assert not openings.has("voicemail:0") and openings.has("voicemail:12")
    openings.close()


async def test_a_profile_without_an_agent_model_writes_nothing():
    assert await write_with_agent_model(load_profile("fake"), prepared(ring_opening(REASON))) == ""


def test_the_opening_played_option_is_parsed():
    assert protocol.parse_start(start_message(options={"opening_played": True})).opening_played is True
    assert protocol.parse_start(start_message()).opening_played is False
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_start(start_message(options={"opening_played": "yes"}))


# MARK: - Endpoints


def wait_for_status(client, path: str, status: int, **params) -> httpx.Response:
    deadline = time.monotonic() + 5
    while True:
        response = client.get(path, headers=AUTH, params=params)
        if response.status_code == status or time.monotonic() > deadline:
            return response
        time.sleep(0.02)


def test_the_watch_fetches_a_rings_line_while_it_rings(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    rig.writer.gate = asyncio.Event()
    with TestClient(rig.app) as client:
        call_id = client.post("/calls", headers=AUTH, json={"reason": REASON}).json()["call_id"]
        preparing = client.get("/voices/low/opening", headers=AUTH, params={"call_id": call_id})
        assert preparing.status_code == 202 and preparing.headers["retry-after"] == "1"
        client.portal.call(rig.writer.gate.set)
        ready = wait_for_status(client, "/voices/low/opening", 200, call_id=call_id)
        assert pcm_of(ready.content) == LINE_PCM
        assert ready.headers["cache-control"] == "no-store"
        # Another voice is spoken again in it; an unknown ring, no token, or not exactly one id is refused.
        again = client.get("/voices/high/opening", headers=AUTH, params={"call_id": call_id})
        assert again.status_code == 202
        high = wait_for_status(client, "/voices/high/opening", 200, call_id=call_id)
        assert pcm_of(high.content) == LINE_PCM and rig.speaker.voices == ["low", "high"]
        assert client.get("/voices/nobody/opening", headers=AUTH, params={"call_id": call_id}).status_code == 404
        assert client.get("/voices/low/opening", headers=AUTH, params={"call_id": "UNKNOWN"}).status_code == 404
        assert client.get("/voices/low/opening", params={"call_id": call_id}).status_code == 401
        assert client.get("/voices/low/opening", headers=AUTH).status_code == 400
        both = {"call_id": call_id, "voicemail_id": "V"}
        assert client.get("/voices/low/opening", headers=AUTH, params=both).status_code == 400


def test_a_ring_without_a_reason_has_no_line(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    with TestClient(rig.app) as client:
        call_id = client.post("/calls", headers=AUTH).json()["call_id"]
        assert client.get("/voices/low/opening", headers=AUTH, params={"call_id": call_id}).status_code == 404
    assert rig.writer.openings == []


def test_a_missed_ring_prepares_the_call_backs_line(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    with TestClient(rig.app) as client:
        call_id = client.post("/calls", headers=AUTH, json={"reason": REASON}).json()["call_id"]
        assert client.post(f"/calls/{call_id}/missed", headers=AUTH).status_code == 204
        client.portal.call(rig.ringer.drain)
        voicemail_id = client.get("/voicemails", headers=AUTH).json()["voicemails"][0]["id"]
        # The ring's line is dropped: no call answers that ring now.
        assert not rig.openings.has(ring_key(call_id))
        ready = wait_for_status(client, "/voices/low/opening", 200, voicemail_id=voicemail_id)
        assert pcm_of(ready.content) == LINE_PCM
        assert "called the user at" in rig.writer.openings[-1].messages[0]["content"]
        assert client.delete(f"/voicemail/{voicemail_id}", headers=AUTH).status_code == 204
        gone = client.get("/voices/low/opening", headers=AUTH, params={"voicemail_id": voicemail_id})
        assert gone.status_code == 404


# MARK: - Calls, end to end


async def ring_and_wait(port: int, rig: Rig, path_status: int = 200) -> str:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        call_id = (await client.post("/calls", headers=AUTH, json={"reason": REASON})).json()["call_id"]
        deadline = time.monotonic() + 5
        params = {"call_id": call_id}
        while (await client.get("/voices/low/opening", headers=AUTH, params=params)).status_code != path_status:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)
    return call_id


async def opening_turn(port: int, **options) -> tuple[float | None, bytes]:
    """Seconds from `session.ready` to the agent's first turn (None: no turn in 3 s) and that turn's audio."""
    headers = {"Authorization": f"Bearer {BEARER}"}
    async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers=headers, compression=None) as ws:
        await ws.send(json.dumps(start_message(options={"transcripts": False, **options})))
        assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
        ready_at = time.monotonic()
        try:
            first = await recv_json(ws, timeout=3)
        except TimeoutError:
            return None, b""
        assert first["type"] == "agent.speaking.started"
        started_after = time.monotonic() - ready_at
        audio = b""
        while True:
            message = await asyncio.wait_for(ws.recv(), 5)
            if isinstance(message, bytes):
                audio += message
            elif json.loads(message)["type"] == "agent.speaking.stopped":
                break
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        return started_after, audio


async def test_an_answered_ring_plays_its_prepared_line_at_once(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    with ThreadedServer(rig.app) as server:
        call_id = await ring_and_wait(server.port, rig)
        started_after, audio = await opening_turn(server.port, call_id=call_id)
    assert started_after < 0.3
    assert audio[: len(LINE_PCM)] == LINE_PCM


async def test_a_line_the_watch_played_is_not_played_again(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    with ThreadedServer(rig.app) as server:
        call_id = await ring_and_wait(server.port, rig)
        started_after, _ = await opening_turn(server.port, call_id=call_id, acknowledged=True, opening_played=True)
    assert started_after is None


async def test_without_a_line_the_call_opens_as_before(apns, tmp_path):
    rig = Rig(apns, tmp_path, Writer(fail=True))
    with ThreadedServer(rig.app) as server:
        call_id = await ring_and_wait(server.port, rig, path_status=404)
        started_after, audio = await opening_turn(server.port, call_id=call_id)
    # The fake profile's live opening: its canned chime, not the prepared line.
    assert started_after is not None and audio[: len(LINE_PCM)] != LINE_PCM


async def test_a_call_back_plays_its_prepared_line(apns, tmp_path):
    rig = Rig(apns, tmp_path)
    with ThreadedServer(rig.app) as server:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            call_id = (await client.post("/calls", headers=AUTH, json={"reason": REASON})).json()["call_id"]
            await client.post(f"/calls/{call_id}/missed", headers=AUTH)
            deadline = time.monotonic() + 5
            while not (listed := (await client.get("/voicemails", headers=AUTH)).json()["voicemails"]):
                assert time.monotonic() < deadline
                await asyncio.sleep(0.02)
            voicemail_id = listed[0]["id"]
            params = {"voicemail_id": voicemail_id}
            while (await client.get("/voices/low/opening", headers=AUTH, params=params)).status_code != 200:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.02)
        started_after, audio = await opening_turn(server.port, voicemail_id=voicemail_id)
    assert started_after < 0.3
    assert audio[: len(LINE_PCM)] == LINE_PCM
    assert not rig.openings.has(voicemail_key(voicemail_id))
