"""Agent-initiated calls (SPEC section 6.13): APNs token, device store, ringing, and answering."""

import asyncio
import base64
import json
import stat
import threading
import time

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient
from websockets.asyncio.client import connect

from watchtalk_server import protocol
from watchtalk_server.app import create_app
from watchtalk_server.config import ConfigError, Settings, load_profile, load_settings
from watchtalk_server.protocol import ProtocolError
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.push import (
    JWT_LIFETIME_SECONDS,
    MAX_DEVICES,
    PENDING_RING_SECONDS,
    DeviceStore,
    ProviderToken,
    Ringer,
    load_apns_settings,
    owner_id,
)

from .conftest import free_port, recv_json, start_message

BEARER = "b" * 44
DEVICE = "ab" * 32
OTHER_DEVICE = "cd" * 32

# MARK: - Fixtures


def b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class FakeApns:
    """APNs over httpx.MockTransport: records requests and answers with `status` per device token."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, tuple[int, dict]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.answers.get(request.url.path.rsplit("/", 1)[-1], (200, {}))
        return httpx.Response(status, json=body) if body else httpx.Response(status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def make_settings(apns_settings=None, store=None) -> Settings:
    return Settings(profile=load_profile("fake"), tokens=[BEARER], apns=apns_settings, push_store=store)


# MARK: - Settings


def test_push_is_off_without_settings():
    assert load_apns_settings({}) is None


def test_push_settings_are_all_or_none(key):
    with pytest.raises(ConfigError, match="WATCHTALK_APNS_TEAM_ID"):
        load_apns_settings({"WATCHTALK_APNS_KEY_FILE": str(key[1]), "WATCHTALK_APNS_KEY_ID": "K", "WATCHTALK_APNS_BUNDLE_ID": "b"})


def test_push_settings_need_the_key_file(tmp_path):
    env = {
        "WATCHTALK_APNS_KEY_FILE": str(tmp_path / "missing.p8"),
        "WATCHTALK_APNS_KEY_ID": "K",
        "WATCHTALK_APNS_TEAM_ID": "T",
        "WATCHTALK_APNS_BUNDLE_ID": "b",
    }
    with pytest.raises(ConfigError, match="readable file") as error:
        load_apns_settings(env)
    assert "missing.p8" not in str(error.value)


def test_load_settings_reads_push_settings(key, tmp_path):
    env = {
        "WATCHTALK_PROFILE": "fake",
        "WATCHTALK_TOKENS": BEARER,
        "WATCHTALK_APNS_KEY_FILE": str(key[1]),
        "WATCHTALK_APNS_KEY_ID": "KEY1234567",
        "WATCHTALK_APNS_TEAM_ID": "TEAM123456",
        "WATCHTALK_APNS_BUNDLE_ID": "com.example.watchtalk.watchkitapp",
        "WATCHTALK_PUSH_STORE": str(tmp_path / "devices.json"),
    }
    settings = load_settings(env)
    assert settings.apns.topic == "com.example.watchtalk.watchkitapp.voip"
    assert settings.push_store == tmp_path / "devices.json"


def test_a_key_that_is_not_p256_is_refused(tmp_path, apns):
    apns.key_file.write_text("not a key")
    with pytest.raises(ConfigError, match="PEM"):
        ProviderToken(apns)


# MARK: - Provider token


def test_provider_token_is_a_valid_es256_jwt(key, apns):
    now = [1_800_000_000.0]
    token = ProviderToken(apns, clock=lambda: now[0]).current()
    header, claims, signature = token.split(".")
    assert json.loads(b64decode(header)) == {"alg": "ES256", "kid": "KEY1234567"}
    assert json.loads(b64decode(claims)) == {"iss": "TEAM123456", "iat": 1_800_000_000}
    raw = b64decode(signature)
    assert len(raw) == 64
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key[0].public_key().verify(der, f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


def test_provider_token_is_reused_then_refreshed(apns):
    now = [1_800_000_000.0]
    provider = ProviderToken(apns, clock=lambda: now[0])
    first = provider.current()
    now[0] += JWT_LIFETIME_SECONDS - 1
    assert provider.current() == first
    now[0] += 1
    assert provider.current() != first


# MARK: - Device store


def test_device_store_persists_privately(tmp_path):
    path = tmp_path / "state" / "devices.json"
    DeviceStore(path).register(DEVICE, "production")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    devices = DeviceStore(path).devices
    assert [(d.token, d.environment) for d in devices] == [(DEVICE, "production")]



def test_a_removed_bearer_token_drops_its_devices(tmp_path):
    path = tmp_path / "devices.json"
    store = DeviceStore(path)
    store.register(DEVICE, "production", owner_id("kept-token"))
    store.register("ef" * 32, "production", owner_id("removed-token"))
    store.register(OTHER_DEVICE, "production")  # registered before owners were kept
    store.keep_owners({owner_id("kept-token")})
    assert sorted(d.token for d in DeviceStore(path).devices) == sorted([DEVICE, OTHER_DEVICE])
    assert "kept-token" not in path.read_text()

def test_device_store_keeps_the_newest_devices(tmp_path):
    store = DeviceStore(tmp_path / "devices.json")
    tokens = [f"{i:02x}" * 32 for i in range(MAX_DEVICES + 2)]
    for token in tokens:
        store.register(token, "development")
        time.sleep(0.001)
    assert {d.token for d in store.devices} == set(tokens[2:])


def test_device_store_ignores_a_damaged_file(tmp_path):
    path = tmp_path / "devices.json"
    path.write_text('[{"token": "xyz", "environment": "production", "registered_at": 1}, 7]')
    assert DeviceStore(path).devices == []


# MARK: - Ringing


async def test_ring_sends_a_voip_push_to_each_device(apns, tmp_path):
    fake = FakeApns()
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "development")
    store.register(OTHER_DEVICE, "production")
    result = await Ringer(apns, store, client=fake.client()).ring()
    assert result.delivered == 2 and result.failures == []
    hosts = sorted(r.url.host for r in fake.requests)
    assert hosts == ["api.push.apple.com", "api.sandbox.push.apple.com"]
    request = fake.requests[0]
    assert request.method == "POST"
    assert request.url.path == f"/3/device/{request.url.path.rsplit('/', 1)[-1]}"
    assert request.headers["apns-push-type"] == "voip"
    assert request.headers["apns-topic"] == "com.example.watchtalk.watchkitapp.voip"
    assert request.headers["apns-priority"] == "10"
    assert request.headers["apns-expiration"] == "0"
    assert request.headers["authorization"].startswith("bearer ey")
    assert json.loads(request.content) == {"call_id": result.call_id}


async def test_a_ring_names_what_it_is_about_as_its_caller(apns, tmp_path):
    fake = FakeApns()
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    result = await Ringer(apns, store, client=fake.client()).ring("Lunch is not logged", caller="Lunch check-in")
    assert json.loads(fake.requests[0].content) == {"call_id": result.call_id, "caller": "Lunch check-in"}


async def test_ring_drops_a_dead_token_and_reports_why(apns, tmp_path):
    fake = FakeApns()
    fake.answers[DEVICE] = (410, {"reason": "Unregistered"})
    fake.answers[OTHER_DEVICE] = (429, {"reason": "TooManyRequests"})
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    store.register(OTHER_DEVICE, "production")
    result = await Ringer(apns, store, client=fake.client()).ring()
    assert result.delivered == 0
    assert sorted(result.failures) == ["TooManyRequests", "Unregistered"]
    assert [d.token for d in store.devices] == [OTHER_DEVICE]


async def test_a_ring_is_answered_once_and_expires(apns, tmp_path):
    now = [100.0]
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    ringer = Ringer(apns, store, client=FakeApns().client(), clock=lambda: now[0])
    first = await ringer.ring()
    assert ringer.answer(first.call_id)
    assert not ringer.answer(first.call_id)
    second = await ringer.ring()
    now[0] += PENDING_RING_SECONDS
    assert not ringer.answer(second.call_id)
    assert not ringer.answer(None)
    assert not ringer.answer("unknown")


async def test_an_undelivered_ring_is_not_answerable(apns, tmp_path):
    fake = FakeApns()
    fake.answers[DEVICE] = (400, {"reason": "BadDeviceToken"})
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    ringer = Ringer(apns, store, client=fake.client())
    result = await ringer.ring()
    assert not ringer.answer(result.call_id)
    assert store.devices == []


# MARK: - Endpoints


def client_for(apns_settings, tmp_path, fake: FakeApns | None = None) -> tuple[TestClient, Ringer]:
    store = DeviceStore(tmp_path / "devices.json")
    ringer = Ringer(apns_settings, store, client=(fake or FakeApns()).client())
    return TestClient(create_app(make_settings(apns_settings), ringer=ringer)), ringer


AUTH = {"Authorization": f"Bearer {BEARER}"}


def test_registration_needs_the_bearer_token(apns, tmp_path):
    client, ringer = client_for(apns, tmp_path)
    assert client.put("/push/voip", json={"token": DEVICE, "environment": "production"}).status_code == 401
    assert client.post("/calls").status_code == 401
    assert ringer.store.devices == []


def test_registration_stores_the_token(apns, tmp_path):
    client, ringer = client_for(apns, tmp_path)
    response = client.put("/push/voip", json={"token": DEVICE, "environment": "development"}, headers=AUTH)
    assert response.status_code == 204
    assert [(d.token, d.environment, d.owner) for d in ringer.store.devices] == [
        (DEVICE, "development", owner_id(BEARER))
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"token": DEVICE.upper(), "environment": "production"},
        {"token": "ab" * 8, "environment": "production"},
        {"token": DEVICE, "environment": "staging"},
        {"token": DEVICE},
        ["not", "an", "object"],
    ],
)
def test_invalid_registration_is_refused(apns, tmp_path, body):
    client, ringer = client_for(apns, tmp_path)
    response = client.put("/push/voip", json=body, headers=AUTH)
    assert response.status_code == 400
    assert ringer.store.devices == []


def test_ring_without_apns_settings_is_unavailable(tmp_path):
    client, _ = client_for(None, tmp_path)
    response = client.post("/calls", headers=AUTH)
    assert response.status_code == 503
    assert response.json() == {"error": "push_not_configured"}


def test_ring_without_a_device_is_refused(apns, tmp_path):
    client, _ = client_for(apns, tmp_path)
    response = client.post("/calls", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"error": "no_device"}


def test_ring_reports_delivery(apns, tmp_path):
    client, ringer = client_for(apns, tmp_path)
    ringer.store.register(DEVICE, "production")
    response = client.post("/calls", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["delivered"] == 1 and body["failures"] == []
    assert DEVICE not in response.text


def test_failed_ring_is_a_bad_gateway(apns, tmp_path):
    fake = FakeApns()
    fake.answers[DEVICE] = (403, {"reason": "InvalidProviderToken"})
    client, ringer = client_for(apns, tmp_path, fake)
    ringer.store.register(DEVICE, "production")
    response = client.post("/calls", headers=AUTH)
    assert response.status_code == 502
    assert response.json()["failures"] == ["InvalidProviderToken"]


# MARK: - Protocol


def test_call_id_option_is_parsed():
    assert protocol.parse_start(start_message(options={"call_id": "C0FFEE"})).call_id == "C0FFEE"
    assert protocol.parse_start(start_message()).call_id is None


@pytest.mark.parametrize("call_id", ["", "x" * 65, 7, None])
def test_invalid_call_id_is_refused(call_id):
    message = start_message(options={"call_id": call_id})
    if call_id is None:
        assert protocol.parse_start(message).call_id is None
        return
    with pytest.raises(ProtocolError) as error:
        protocol.parse_start(message)
    assert error.value.code == "invalid_message"


# MARK: - Answering a ring, end to end


class ThreadedServer:
    """The app on a real socket, in-process, so its Ringer can talk to a fake APNs."""

    def __init__(self, app):
        self.port = free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, ws="websockets-sansio", lifespan="off", log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)


async def first_message_after_ready(port: int, **options) -> dict | None:
    """Starts a session and returns the first control message after `session.ready`, if any within 3 s."""
    headers = {"Authorization": f"Bearer {BEARER}"}
    async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers=headers, compression=None) as ws:
        await ws.send(json.dumps(start_message(options={"transcripts": False, **options})))
        ready = await recv_json(ws, timeout=12)
        assert ready["type"] == "session.ready"
        try:
            return await recv_json(ws, timeout=3)
        except TimeoutError:
            return None
        finally:
            await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))


async def test_answering_a_ring_makes_the_agent_speak_first(apns, tmp_path, caplog):
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    ringer = Ringer(apns, store, client=FakeApns().client())
    with ThreadedServer(create_app(make_settings(apns), ringer=ringer)) as server:
        ring = await ringer.ring()
        greeting = await first_message_after_ready(server.port, call_id=ring.call_id)
        assert greeting is not None and greeting["type"] == "agent.speaking.started"
        # A normal call, or a call id this server did not ring, waits for the user.
        assert await first_message_after_ready(server.port) is None
        assert await first_message_after_ready(server.port, call_id=ring.call_id) is None
        await asyncio.sleep(0.2)


async def first_turn_seconds(port: int, **options) -> float:
    """Starts a session and returns how many seconds of audio the agent's first turn had."""
    headers = {"Authorization": f"Bearer {BEARER}"}
    async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers=headers, compression=None) as ws:
        await ws.send(json.dumps(start_message(options={"transcripts": False, **options})))
        assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
        audio = 0
        while True:
            message = await asyncio.wait_for(ws.recv(), 6)
            if isinstance(message, bytes):
                audio += len(message)
            elif json.loads(message)["type"] == "agent.speaking.stopped":
                break
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
    return audio / (protocol.DOWNLINK_SAMPLE_RATE * 2)


async def turns_seconds(port: int, count: int, **options) -> list[float]:
    """Starts a session and returns how many seconds of audio each of the agent's first `count` turns had.

    Fewer when the agent is silent for 4 s first.
    """
    headers = {"Authorization": f"Bearer {BEARER}"}
    async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers=headers, compression=None) as ws:
        await ws.send(json.dumps(start_message(options={"transcripts": False, **options})))
        assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
        turns: list[float] = []
        audio = 0
        while len(turns) < count:
            try:
                message = await asyncio.wait_for(ws.recv(), 4)
            except TimeoutError:
                break
            if isinstance(message, bytes):
                audio += len(message)
            elif json.loads(message)["type"] == "agent.speaking.stopped":
                turns.append(audio / (protocol.DOWNLINK_SAMPLE_RATE * 2))
                audio = 0
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
    return turns


async def test_a_ring_plays_the_acknowledgment_then_its_reason(apns, tmp_path):
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    ringer = Ringer(apns, store, client=FakeApns().client())
    settings = make_settings(apns)
    settings.profile.acknowledgment = True
    settings.settings_file = tmp_path / "settings.local.json"
    app = create_app(settings, ringer=ringer)
    app.state.acknowledgments.start(ToolSettings())
    while len(app.state.acknowledgments.prepared) < 2:
        await asyncio.sleep(0.01)
    with ThreadedServer(app) as server:
        # The acknowledgment is a short chime at once; the reason is the fake agent's 3 s reply after it.
        ring = await ringer.ring("Lunch is not logged")
        chime, reason = await turns_seconds(server.port, 2, call_id=ring.call_id)
        assert chime < 1.0
        assert reason == pytest.approx(3.0, abs=0.1)
        # A ring without a reason has nothing to say after the chime: it waits for the user, as a normal call.
        ring = await ringer.ring()
        [chime] = await turns_seconds(server.port, 2, call_id=ring.call_id)
        assert chime < 1.0
        # A Watch that played its own copy of the clip hears only the reason, which does not greet again.
        ring = await ringer.ring("Lunch is not logged")
        assert await turns_seconds(server.port, 2, call_id=ring.call_id, acknowledged=True) == [pytest.approx(3.0, abs=0.1)]
        ring = await ringer.ring()
        assert await turns_seconds(server.port, 1, call_id=ring.call_id, acknowledged=True) == []
        await asyncio.sleep(0.2)


async def test_no_ring_during_a_call(apns, tmp_path):
    store = DeviceStore(tmp_path / "devices.json")
    store.register(DEVICE, "production")
    fake = FakeApns()
    ringer = Ringer(apns, store, client=fake.client())
    with ThreadedServer(create_app(make_settings(apns), ringer=ringer)) as server:
        headers = {"Authorization": f"Bearer {BEARER}"}
        async with connect(f"ws://127.0.0.1:{server.port}/ws", additional_headers=headers, compression=None) as ws:
            await ws.send(json.dumps(start_message()))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            async with httpx.AsyncClient() as http:
                response = await http.post(f"http://127.0.0.1:{server.port}/calls", headers=headers)
            assert response.status_code == 409
            assert response.json() == {"error": "busy"}
        assert fake.requests == []
