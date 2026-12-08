"""Voicemail for an unanswered ring, and calling back with its context (SPEC section 6.14)."""

import asyncio
import io
import json
import stat
import wave

import pytest
from fastapi.testclient import TestClient
from pipecat.frames.frames import LLMRunFrame
from pipecat.processors.aggregators.llm_context import LLMContext

from watchtalk_server import protocol
from watchtalk_server.app import create_app
from watchtalk_server.config import load_profile, load_settings
from watchtalk_server.pipelines import GREETED_NOTE, GREETING_INSTRUCTION, Opening, _greeting
from watchtalk_server.protocol import ProtocolError
from watchtalk_server.push import PENDING_RING_SECONDS, DeviceStore, PendingRing, Ringer
from watchtalk_server.voicemail import (
    CALLBACK_GREETING,
    MAX_VOICEMAILS,
    MAX_WORDS,
    RING_GREETING,
    VOICEMAIL_SECONDS,
    Voicemail,
    Voicemails,
    VoicemailStore,
    callback_opening,
    clean_transcript,
    collapse_id,
    preview,
    ring_opening,
    valid_reason,
    write_with_agent_model,
)

from .conftest import start_message
from .test_push import (
    AUTH,
    DEVICE,
    OTHER_DEVICE,
    FakeApns,
    ThreadedServer,
    first_message_after_ready,
    make_settings,
)

REASON = "Your 3pm with Dana moved to 4pm. Want me to move the gym session to tomorrow morning?"

# MARK: - Fixtures


def alerts_sent(fake: FakeApns) -> list:
    return [r for r in fake.requests if r.headers["apns-push-type"] == "alert"]


class Harness:
    """The app with a fake APNs, a registered VoIP and alert device, and a private voicemail folder."""

    def __init__(self, apns, tmp_path, profile="fake", write=None, speak=None, clock=None):
        self.now = [1_800_000_000.0]
        self.mono = [1000.0]
        self.fake = FakeApns()
        store = DeviceStore(tmp_path / "devices.json")
        store.register(DEVICE, "production")
        self.ringer = Ringer(apns, store, client=self.fake.client(), clock=lambda: self.mono[0])
        self.ringer.alerts.register(OTHER_DEVICE, "development")
        kwargs = {k: v for k, v in (("write", write), ("speak", speak)) if v is not None}
        self.voicemails = Voicemails(
            load_profile(profile), VoicemailStore(tmp_path / "voicemail", clock=lambda: self.now[0]), self.ringer,
            env={}, clock=lambda: self.now[0], **kwargs,
        )
        self.app = create_app(make_settings(apns), ringer=self.ringer, voicemails=self.voicemails)

    def ring(self, client: TestClient, reason: str | None = REASON) -> str:
        response = client.post("/calls", headers=AUTH, json={"reason": reason} if reason else None)
        assert response.status_code == 200
        return response.json()["call_id"]

    def miss(self, client: TestClient, call_id: str) -> int:
        status = client.post(f"/calls/{call_id}/missed", headers=AUTH).status_code
        client.portal.call(self.ringer.drain)
        return status


# MARK: - Text


@pytest.mark.parametrize(
    ("transcript", "expected"),
    [
        ("Short note.", "Short note."),
        ("x" * 40, "x" * 40),
        ("  Spaces   are\nfolded  ", "Spaces are folded"),
        (REASON, "Your 3pm with Dana moved to 4pm. Want me…"),
        ("Your 3pm with Dana moved to 4pm, and the gym too", "Your 3pm with Dana moved to 4pm, and the…"),
        ("y" * 60, "y" * 40 + "…"),
        ("A sentence that ends right on the limit. More", "A sentence that ends right on the limit…"),
    ],
)
def test_preview_is_one_line_cut_at_a_word(transcript, expected):
    assert preview(transcript) == expected
    assert len(preview(transcript).removesuffix("…")) <= 40


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501, 7, None, ["a"]])
def test_invalid_reasons(reason):
    assert not valid_reason(reason)


def test_valid_reasons():
    assert valid_reason("x") and valid_reason("x" * 500)


def test_transcript_is_cleaned_and_capped():
    text = '"' + " ".join(f"w{i}" for i in range(60)) + '"'
    cleaned = clean_transcript(text)
    assert len(cleaned.split()) == MAX_WORDS and '"' not in cleaned


def test_ring_opening_names_the_reason():
    opening = ring_opening(REASON)
    assert REASON in opening.messages[0]["content"] and opening.instruction == RING_GREETING


def test_callback_opening_puts_the_voicemail_in_the_agents_turn():
    voicemail = Voicemail("V1", "C1", REASON, "I moved your gym to tomorrow. Okay?", 0.0)
    opening = callback_opening(voicemail)
    assert opening.messages[0]["role"] == "developer" and REASON in opening.messages[0]["content"]
    assert "calling back" in opening.messages[0]["content"]
    assert opening.messages[1] == {"role": "assistant", "content": "I moved your gym to tomorrow. Okay?"}
    assert opening.instruction == CALLBACK_GREETING


def test_greeting_seeds_the_opening_before_its_instruction():
    context = LLMContext()
    opening = callback_opening(Voicemail("V1", "C1", REASON, "Hello there.", 0.0))
    assert isinstance(_greeting(context, True, opening)[0], LLMRunFrame)
    messages = context.get_messages()
    assert [m["role"] for m in messages] == ["developer", "assistant", "developer"]
    assert messages[-1]["content"] == CALLBACK_GREETING
    plain = LLMContext()
    _greeting(plain, True)
    assert plain.get_messages() == [{"role": "developer", "content": GREETING_INSTRUCTION}]
    assert _greeting(LLMContext(), False, opening) == []



def test_an_opening_after_the_acknowledgment_does_not_greet_again():
    # The acknowledgment clip never enters the context, so the model is told it played.
    opening = ring_opening(REASON)
    opening.after_acknowledgment()
    opening.after_acknowledgment()
    assert opening.instruction == f"{RING_GREETING} {GREETED_NOTE}"
    context = LLMContext()
    _greeting(context, True, opening)
    assert context.get_messages()[-1]["content"].endswith(GREETED_NOTE)

# MARK: - Writing and speaking


async def test_a_profile_without_an_agent_model_uses_the_reason():
    assert await write_with_agent_model(load_profile("fake"), REASON) == REASON


# MARK: - Store


def test_store_is_private_and_survives_a_restart(tmp_path):
    root = tmp_path / "state" / "voicemail"
    voicemail = Voicemail("V1", "C1", REASON, "Hi.", 1_800_000_000.0, True, 1.0)
    VoicemailStore(root, clock=lambda: 1_800_000_000.0).save(voicemail, b"RIFFdata")
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for name in ("V1.json", "V1.wav"):
        assert stat.S_IMODE((root / name).stat().st_mode) == 0o600
    reopened = VoicemailStore(root, clock=lambda: 1_800_000_000.0)
    assert reopened.all() == [voicemail]
    assert reopened.audio("V1") == b"RIFFdata"


def test_store_keeps_several_newest_first(tmp_path):
    store = VoicemailStore(tmp_path, clock=lambda: 10.0)
    for i in range(3):
        store.save(Voicemail(f"V{i}", f"C{i}", REASON, f"Note {i}.", float(i)), None)
    assert [v.id for v in store.all()] == ["V2", "V1", "V0"]
    assert store.newest().id == "V2"
    assert store.delete("V1")
    assert [v.id for v in VoicemailStore(tmp_path, clock=lambda: 10.0).all()] == ["V2", "V0"]


def test_store_drops_the_oldest_past_the_limit(tmp_path):
    store = VoicemailStore(tmp_path, clock=lambda: 100.0)
    for i in range(MAX_VOICEMAILS + 1):
        store.save(Voicemail(f"V{i}", f"C{i}", REASON, "Hi.", float(i)), b"RIFF")
    assert len(store.all()) == MAX_VOICEMAILS and store.get("V0") is None
    assert not (tmp_path / "V0.json").exists() and not (tmp_path / "V0.wav").exists()


def test_store_expires_each_after_a_day(tmp_path):
    now = [1_800_000_000.0]
    store = VoicemailStore(tmp_path, clock=lambda: now[0])
    store.save(Voicemail("V1", "C1", REASON, "Hi.", now[0]), None)
    store.save(Voicemail("V2", "C2", REASON, "Hi.", now[0] + 60), None)
    now[0] += VOICEMAIL_SECONDS - 1
    assert store.get("V1") is not None
    now[0] += 1
    assert [v.id for v in store.all()] == ["V2"]
    assert not (tmp_path / "V1.json").exists()
    now[0] += 60
    assert store.newest() is None


def test_store_ignores_a_damaged_file(tmp_path):
    (tmp_path / "V1.json").write_text('{"id": 1}')
    (tmp_path / "V2.json").write_text(json.dumps(Voicemail("V3", "C", REASON, "Hi.", 0.0).__dict__))
    assert VoicemailStore(tmp_path, clock=lambda: 0.0).all() == []


def test_store_without_its_audio_file_is_text_only(tmp_path):
    VoicemailStore(tmp_path, clock=lambda: 0.0).save(Voicemail("V1", "C1", REASON, "Hi.", 0.0, True, 1.0), b"RIFF")
    (tmp_path / "V1.wav").unlink()
    newest = VoicemailStore(tmp_path, clock=lambda: 0.0).newest()
    assert newest is not None and not newest.has_audio


def test_store_adopts_the_one_slot_files(tmp_path):
    voicemail = Voicemail("V1", "C1", REASON, "Hi.", 0.0, True, 1.0)
    (tmp_path / "voicemail.json").write_text(json.dumps(voicemail.__dict__))
    (tmp_path / "voicemail.wav").write_bytes(b"RIFF")
    store = VoicemailStore(tmp_path, clock=lambda: 0.0)
    assert store.all() == [voicemail] and store.audio("V1") == b"RIFF"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["V1.json", "V1.wav"]


def test_store_drops_a_damaged_one_slot_file(tmp_path):
    (tmp_path / "voicemail.json").write_text(json.dumps({**Voicemail("../x", "C", REASON, "Hi.", 0.0).__dict__}))
    assert VoicemailStore(tmp_path, clock=lambda: 0.0).all() == []
    assert list(tmp_path.iterdir()) == []


# MARK: - Ringer


async def test_a_missed_ring_with_a_reason_leaves_one_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring(REASON)
    assert h.ringer.missed(ring.call_id)
    assert not h.ringer.missed(ring.call_id)
    assert not h.ringer.answer(ring.call_id)
    await h.ringer.drain()
    current = h.voicemails.store.newest()
    assert current.call_id == ring.call_id and current.reason == REASON
    assert len(alerts_sent(h.fake)) == 1
    await h.ringer.close()


async def test_drain_returns_before_a_finished_task_is_put_away(apns, tmp_path):
    # The test wakes before the task's done callback runs, as a request did on
    # Linux; drain spun forever there.
    h = Harness(apns, tmp_path)
    woke = asyncio.get_running_loop().create_future()

    async def leave():
        woke.set_result(None)

    Ringer._spawn(leave(), h.ringer._tasks)
    await woke
    assert all(task.done() for task in h.ringer._tasks) and h.ringer._tasks
    await h.ringer.drain()
    await asyncio.sleep(0)
    assert not h.ringer._tasks


async def test_an_expired_ring_counts_as_missed_once(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring(REASON)
    h.mono[0] += PENDING_RING_SECONDS
    h.ringer.sweep()
    h.ringer.sweep()
    assert not h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    assert h.voicemails.store.newest().call_id == ring.call_id
    assert len(alerts_sent(h.fake)) == 1
    await h.ringer.close()


async def test_an_answered_ring_returns_its_reason_and_leaves_no_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring(REASON)
    answered = h.ringer.answer(ring.call_id)
    assert isinstance(answered, PendingRing) and answered.reason == REASON
    assert not h.ringer.missed(ring.call_id)
    h.mono[0] += PENDING_RING_SECONDS
    h.ringer.sweep()
    await h.ringer.drain()
    assert h.voicemails.store.newest() is None
    await h.ringer.close()


async def test_a_ring_without_a_reason_leaves_no_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring()
    assert h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    assert h.voicemails.store.newest() is None and alerts_sent(h.fake) == []


async def test_an_undelivered_ring_leaves_no_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)
    h.fake.answers[DEVICE] = (400, {"reason": "BadDeviceToken"})
    ring = await h.ringer.ring(REASON)
    assert ring.delivered == 0 and not h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    assert h.voicemails.store.newest() is None


async def test_the_alert_push(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring(REASON)
    h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    current = h.voicemails.store.newest()
    (request,) = alerts_sent(h.fake)
    assert request.url.host == "api.sandbox.push.apple.com" and request.url.path.endswith(OTHER_DEVICE)
    assert request.headers["apns-topic"] == "com.example.watchtalk.watchkitapp"
    assert request.headers["apns-priority"] == "10"
    assert request.headers["apns-expiration"] == str(int(current.expires_at))
    assert request.headers["apns-collapse-id"] == collapse_id(current) == f"watchtalk-voicemail-{current.id}"
    assert len(collapse_id(current).encode()) <= 64
    assert request.headers["authorization"].startswith("bearer ey")
    assert json.loads(request.content) == {
        "aps": {
            "alert": {"title": "Missed call", "body": preview(current.transcript)},
            "category": "voicemail",
            "sound": "default",
        },
        "voicemail_id": current.id,
    }
    # The full text never goes through APNs.
    assert REASON not in request.content.decode()


async def test_a_newer_voicemail_waits_beside_the_older(apns, tmp_path):
    h = Harness(apns, tmp_path)
    first = await h.ringer.ring(REASON)
    h.ringer.missed(first.call_id)
    await h.ringer.drain()
    older = h.voicemails.store.newest()
    h.now[0] += 60
    second = await h.ringer.ring("Lunch is at noon today.")
    h.ringer.missed(second.call_id)
    await h.ringer.drain()
    newer = h.voicemails.store.newest()
    assert newer.id != older.id and newer.transcript == "Lunch is at noon today."
    assert [v.id for v in h.voicemails.store.all()] == [newer.id, older.id]
    # Two notifications that do not replace each other.
    assert [r.headers["apns-collapse-id"] for r in alerts_sent(h.fake)] == [collapse_id(older), collapse_id(newer)]


async def test_alert_tokens_are_kept_apart_from_voip_tokens(apns, tmp_path):
    h = Harness(apns, tmp_path)
    assert [d.token for d in h.ringer.store.devices] == [DEVICE]
    assert [d.token for d in h.ringer.alerts.devices] == [OTHER_DEVICE]
    assert (tmp_path / "push-alert-devices.json").is_file()
    ring = await h.ringer.ring(REASON)
    voip = [r for r in h.fake.requests if r.headers["apns-push-type"] == "voip"]
    assert [r.url.path.rsplit("/", 1)[-1] for r in voip] == [DEVICE]
    h.fake.answers[OTHER_DEVICE] = (410, {"reason": "Unregistered"})
    h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    assert h.ringer.alerts.devices == [] and [d.token for d in h.ringer.store.devices] == [DEVICE]


# MARK: - Endpoints


NEW_ROUTES = [
    ("put", "/push/alert"),
    ("post", "/calls/C1/missed"),
    ("get", "/voicemail"),
    ("get", "/voicemails"),
    ("get", "/voicemail/V1/audio"),
    ("delete", "/voicemail/V1"),
]


@pytest.mark.parametrize(("method", "path"), NEW_ROUTES)
def test_new_endpoints_need_the_bearer_token(apns, tmp_path, method, path):
    with TestClient(Harness(apns, tmp_path).app) as client:
        assert getattr(client, method)(path).status_code == 401


def test_alert_registration(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        response = client.put("/push/alert", json={"token": "ef" * 32, "environment": "production"}, headers=AUTH)
        assert response.status_code == 204
        for body in ({"token": "EF" * 32, "environment": "production"}, {"token": "ef" * 32}, ["x"]):
            assert client.put("/push/alert", json=body, headers=AUTH).status_code == 400
    assert {d.token for d in h.ringer.alerts.devices} == {OTHER_DEVICE, "ef" * 32}
    assert [d.token for d in h.ringer.store.devices] == [DEVICE]


@pytest.mark.parametrize(
    "body",
    ['{"reason": ""}', '{"reason": "   "}', json.dumps({"reason": "x" * 501}), '{"reason": 7}', "[1]", "not json"],
)
def test_ring_with_an_invalid_reason_is_refused(apns, tmp_path, body):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        response = client.post("/calls", headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 400 and response.json() == {"error": "invalid_reason"}
    assert h.fake.requests == []


def test_ring_without_a_body_or_reason_still_rings(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        assert client.post("/calls", headers=AUTH).status_code == 200
        assert client.post("/calls", headers=AUTH, json={}).status_code == 200


def test_missed_endpoint(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        assert h.miss(client, "UNKNOWN") == 404
        call_id = h.ring(client)
        assert h.miss(client, call_id) == 204
        assert h.miss(client, call_id) == 404
        answered = h.ring(client)
        assert h.ringer.answer(answered)
        assert h.miss(client, answered) == 404


def test_voicemail_endpoints(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        assert client.get("/voicemail", headers=AUTH).status_code == 404
        h.miss(client, h.ring(client))
        response = client.get("/voicemail", headers=AUTH)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"id", "transcript", "created_at", "has_audio", "duration_s"}
        assert body["transcript"] == REASON and body["has_audio"] is True and body["duration_s"] == 1.0
        assert body["created_at"] == "2027-01-15T08:00:00Z"
        audio = client.get(f"/voicemail/{body['id']}/audio", headers=AUTH)
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
        with wave.open(io.BytesIO(audio.content)) as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, protocol.DOWNLINK_SAMPLE_RATE)
        assert client.get("/voicemail/OTHER/audio", headers=AUTH).status_code == 404
        assert client.delete("/voicemail/OTHER", headers=AUTH).status_code == 404
        assert client.delete(f"/voicemail/{body['id']}", headers=AUTH).status_code == 204
        assert client.delete(f"/voicemail/{body['id']}", headers=AUTH).status_code == 404
        assert client.get("/voicemail", headers=AUTH).status_code == 404


def test_voicemails_endpoint_lists_them_newest_first(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        empty = client.get("/voicemails", headers=AUTH)
        assert empty.status_code == 200 and empty.json() == {"voicemails": []}
        assert empty.headers["cache-control"] == "no-store"
        h.miss(client, h.ring(client))
        h.now[0] += 60
        h.miss(client, h.ring(client, "Lunch is at noon today."))
        listed = client.get("/voicemails", headers=AUTH).json()["voicemails"]
        assert [v["transcript"] for v in listed] == ["Lunch is at noon today.", REASON]
        assert set(listed[0]) == {"id", "transcript", "created_at", "has_audio", "duration_s"}
        # `GET /voicemail` is the newest; deleting it leaves the older one.
        assert client.get("/voicemail", headers=AUTH).json() == listed[0]
        assert client.delete(f"/voicemail/{listed[0]['id']}", headers=AUTH).status_code == 204
        assert client.get("/voicemails", headers=AUTH).json()["voicemails"] == [listed[1]]


def test_voicemail_survives_a_server_restart(apns, tmp_path):
    h = Harness(apns, tmp_path)
    with TestClient(h.app) as client:
        h.miss(client, h.ring(client))
        voicemail_id = client.get("/voicemail", headers=AUTH).json()["id"]
    restarted = Harness(apns, tmp_path)
    with TestClient(restarted.app) as client:
        assert client.get("/voicemail", headers=AUTH).json()["id"] == voicemail_id
        assert client.get(f"/voicemail/{voicemail_id}/audio", headers=AUTH).status_code == 200


def test_busy_ring_leaves_no_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)

    class OpenSession:
        closed = False

    with TestClient(h.app) as client:
        h.app.state.sessions.add(OpenSession())
        response = client.post("/calls", headers=AUTH, json={"reason": REASON})
        assert response.status_code == 409 and response.json() == {"error": "busy"}
    assert h.fake.requests == [] and h.voicemails.store.newest() is None


def test_voicemail_store_setting(tmp_path):
    env = {"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": "b" * 44, "WATCHTALK_VOICEMAIL_STORE": str(tmp_path / "vm")}
    assert load_settings(env).voicemail_store == tmp_path / "vm"


# MARK: - Protocol


def test_voicemail_id_option_is_parsed():
    assert protocol.parse_start(start_message(options={"voicemail_id": "V1"})).voicemail_id == "V1"
    assert protocol.parse_start(start_message()).voicemail_id is None


@pytest.mark.parametrize("voicemail_id", ["", "x" * 65, 7])
def test_invalid_voicemail_id_is_refused(voicemail_id):
    with pytest.raises(ProtocolError) as error:
        protocol.parse_start(start_message(options={"voicemail_id": voicemail_id}))
    assert error.value.code == "invalid_message"


# MARK: - Calling back, end to end


async def test_calling_back_starts_with_the_voicemail_then_uses_it_up(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring(REASON)
    h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    voicemail = h.voicemails.store.newest()
    with ThreadedServer(h.app) as server:
        # An unknown id is a normal call: no greeting, and the voicemail stays.
        assert await first_message_after_ready(server.port, voicemail_id="UNKNOWN") is None
        assert h.voicemails.store.newest() is not None
        greeting = await first_message_after_ready(server.port, voicemail_id=voicemail.id)
        assert greeting is not None and greeting["type"] == "agent.speaking.started"
        await asyncio.sleep(0.2)
    assert h.voicemails.store.newest() is None


async def test_calling_back_uses_up_only_that_voicemail(apns, tmp_path):
    h = Harness(apns, tmp_path)
    for reason in (REASON, "Lunch is at noon today."):
        ring = await h.ringer.ring(reason)
        h.ringer.missed(ring.call_id)
        await h.ringer.drain()
        h.now[0] += 60
    newer, older = h.voicemails.store.all()
    with ThreadedServer(h.app) as server:
        greeting = await first_message_after_ready(server.port, voicemail_id=older.id)
        assert greeting is not None and greeting["type"] == "agent.speaking.started"
        await asyncio.sleep(0.2)
    assert h.voicemails.store.all() == [newer]


class FakeWebSocket:
    headers: dict = {}


def session_for(h: Harness):
    from watchtalk_server.session import WireSession

    return WireSession(FakeWebSocket(), make_settings(), answer_ring=h.ringer.answer, voicemails=h.voicemails)


async def test_session_openings(apns, tmp_path):
    h = Harness(apns, tmp_path)
    await h.voicemails.leave("C0", PendingRing(0.0, REASON))
    voicemail = h.voicemails.store.newest()

    # A ring with a reason opens with it; its call id wins over a voicemail id.
    ring = await h.ringer.ring(REASON)
    session = session_for(h)
    answered = h.ringer.answer(ring.call_id)
    session.answers_ring = bool(answered)
    session._choose_opening(answered, voicemail.id)
    assert session.opening == ring_opening(REASON)

    # A call back seeds the voicemail.
    session = session_for(h)
    session._choose_opening(None, voicemail.id)
    assert session.opening == callback_opening(voicemail)

    # A ring without a reason keeps the plain greeting; an unknown voicemail is a normal call.
    plain = await h.ringer.ring()
    session = session_for(h)
    session.answers_ring = bool(h.ringer.answer(plain.call_id))
    session._choose_opening(PendingRing(0.0), None)
    assert session.answers_ring and session.opening is None
    session = session_for(h)
    session._choose_opening(None, "UNKNOWN")
    assert session.opening is None
    await h.ringer.close()


def test_opening_default_is_the_greeting():
    assert Opening().instruction == GREETING_INSTRUCTION and Opening().messages == []


# MARK: - watchtalk-ring


class FakeResponse:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize(("argv", "body"), [([], None), (["--reason", REASON], {"reason": REASON})])
def test_watchtalk_ring_sends_the_reason(monkeypatch, argv, body):
    from watchtalk_server import ring

    sent = []

    def urlopen(request, timeout):
        sent.append(request)
        return FakeResponse({"call_id": "C1", "delivered": 1, "failures": []})

    monkeypatch.setattr(ring, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("WATCHTALK_TOKENS", "b" * 44)
    monkeypatch.setattr(ring.urllib.request, "urlopen", urlopen)
    ring.main(argv)
    (request,) = sent
    assert request.get_method() == "POST" and request.full_url.endswith("/calls")
    assert (json.loads(request.data) if request.data else None) == body
