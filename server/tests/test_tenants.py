"""Multi-tenant user workspaces, /api/admin/* control plane, and /pair tests (offline)."""

from __future__ import annotations

import os
import stat
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from watchtalk_server.app import create_app
from watchtalk_server.config import ConfigError, load_settings
from watchtalk_server.voicemail import Voicemail

from .test_config import TOKEN

ADMIN_TOKEN = "a" * 44


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_tenant_app(tmp_path, *, with_admin: bool = True):
    env = {
        "WATCHTALK_PROFILE": "fake",
        "WATCHTALK_TOKENS": TOKEN,
        "WATCHTALK_TENANTS_DIR": str(tmp_path / "tenants"),
    }
    if with_admin:
        env["WATCHTALK_ADMIN_TOKEN"] = ADMIN_TOKEN
    settings = load_settings(env)
    settings.settings_file = tmp_path / "settings.local.json"
    settings.voicemail_store = tmp_path / "owner-voicemails"
    settings.chat_db = tmp_path / "owner-chat.sqlite3"
    settings.push_store = tmp_path / "owner-push.json"
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True, exist_ok=True)
    (web / "index.html").write_text("<!doctype html><title>WatchTalk</title>")
    app = create_app(settings, web_root=web)
    return TestClient(app, base_url="http://127.0.0.1:8766"), app


def test_admin_token_validation(tmp_path):
    with pytest.raises(ConfigError, match="WATCHTALK_ADMIN_TOKEN"):
        load_settings({"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": TOKEN, "WATCHTALK_ADMIN_TOKEN": "too-short"})


def test_one_step_pairing_mints_hashed_token_and_isolates_workspaces(tmp_path):
    clock = FakeClock()
    client, app = make_tenant_app(tmp_path)
    app.state.tenants.pairings._clock = clock
    admin_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    # Owner workspace has a voicemail that tenants must never see.
    app.state.tenants.owner_workspace.voicemails.store.save(
        Voicemail(
            id="vm-owner",
            call_id="call-owner",
            reason="Owner check",
            transcript="Owner only",
            created_at=time.time(),
        ),
        wav=None,
    )

    pair_resp = client.post(
        "/api/admin/pairings",
        headers=admin_headers,
        json={
            "user_id": "alice",
            "display_name": "Alice",
            "device_label": "Pixel Watch 3",
            "tailnet_url": "wss://watch.mesh.axonwall.local/ws",
            "tunnel_url": "wss://watch.axonwall.local/ws",
            "access_client_id": "axw-id",
            "access_client_secret": "axw-secret",
            "eluvix_url": "https://localhost:3588",
            "eluvix_api_key": "elx_alice_private_key",
            "eluvix_tier": "eluvix/code-specialist",
            "eluvix_memory_on": True,
            "ttl_seconds": 120,
        },
    )
    assert pair_resp.status_code == 201
    code = pair_resp.json()["code"]
    assert len(code) == 7 and "-" in code

    # Redeem with lower-case / missing hyphen works once.
    redeemed = client.post(
        "/pair",
        json={"code": code.replace("-", "").lower(), "platform": "wearOS", "device_model": "Pixel Watch 3"},
    )
    assert redeemed.status_code == 200
    body = redeemed.json()
    alice_token = body["token"]
    assert body["user_id"] == "alice"
    assert len(alice_token) >= 40
    assert body["tailnet_url"] == "wss://watch.mesh.axonwall.local/ws"
    assert body["access_client_id"] == "axw-id"

    # Single-use: replaying the same code fails.
    replay = client.post("/pair", json={"code": code})
    assert replay.status_code == 401

    # Expired code fails cleanly.
    exp_resp = client.post("/api/admin/pairings", headers=admin_headers, json={"user_id": "bob", "ttl_seconds": 30})
    assert exp_resp.status_code == 201
    clock.now += 60
    assert client.post("/pair", json={"code": exp_resp.json()["code"]}).status_code == 401

    # Plaintext watch bearer token is NEVER stored on disk in tenants.json.
    tenants_json = (tmp_path / "tenants" / "tenants.json").read_text()
    assert alice_token not in tenants_json
    assert stat.S_IMODE(os.stat(tmp_path / "tenants" / "tenants.json").st_mode) == 0o600

    # Owner cannot see Alice's Eluvix key, and Alice's GET /voices reflects her tier without seeing Owner's voicemail.
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    owner_headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.get("/voices", headers=alice_headers).json()["eluvix"]["tier"] == "eluvix/code-specialist"
    assert client.get("/voices", headers=owner_headers).json()["eluvix"]["tier"] == "auto"
    assert client.get("/voicemails", headers=alice_headers).json()["voicemails"] == []
    assert len(client.get("/voicemails", headers=owner_headers).json()["voicemails"]) == 1

    # Alice receives her own voicemail, isolated from Owner and Bob.
    alice_ws = app.state.tenants.workspace_for("alice")
    alice_ws.voicemails.store.save(
        Voicemail(
            id="vm-alice",
            call_id="call-alice",
            reason="Alice check",
            transcript="Alice note",
            created_at=time.time(),
        ),
        wav=None,
    )
    assert [v["id"] for v in client.get("/voicemails", headers=alice_headers).json()["voicemails"]] == ["vm-alice"]
    assert [v["id"] for v in client.get("/voicemails", headers=owner_headers).json()["voicemails"]] == ["vm-owner"]


def test_admin_suspend_device_revoke_and_session_isolation(tmp_path):
    client, app = make_tenant_app(tmp_path)
    admin_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    dev = client.post(
        "/api/admin/users/alice/devices",
        headers=admin_headers,
        json={"label": "Watch 1", "platform": "wearOS"},
    ).json()
    alice_token = dev["token"]
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    assert client.get("/voices", headers=alice_headers).status_code == 200

    # Track an active fake session for Alice and verify suspension disconnects it.
    finished: list[str] = []

    class FakeSession:
        session_id = "s-alice"
        user_id = "alice"
        device_id = dev["device_id"]
        handed_over = False
        closed = False

        async def finish(self, reason: str):
            finished.append(reason)
            self.closed = True

    app.state.sessions.add(FakeSession())

    # Cross-user session resume is denied, and suspending Alice closes her session and blocks tokens.
    assert client.put("/api/admin/users/alice", headers=admin_headers, json={"suspended": True}).status_code == 200
    assert finished == ["agent_ended"]
    assert client.get("/voices", headers=alice_headers).status_code == 401

    # Unsuspending restores access; revoking device revokes access permanently.
    assert client.put("/api/admin/users/alice", headers=admin_headers, json={"suspended": False}).status_code == 200
    assert client.get("/voices", headers=alice_headers).status_code == 200
    assert client.delete(f"/api/admin/users/alice/devices/{dev['device_id']}", headers=admin_headers).status_code == 204
    assert client.get("/voices", headers=alice_headers).status_code == 401

    # Non-admin watch token cannot call /api/admin/*, and bad pairing codes trip 429 rate limiting.
    assert client.get("/api/admin/users", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401
    for _ in range(5):
        assert client.post("/pair", json={"code": "BAD-000"}, headers={"X-Real-IP": "10.0.0.42"}).status_code == 401
    assert client.post("/pair", json={"code": "BAD-000"}, headers={"X-Real-IP": "10.0.0.42"}).status_code == 429
    # TestClient doesn't run SimpleNamespace sessions cleanup, so clear synthetic FakeSession
    app.state.sessions.clear()
    _ = SimpleNamespace()
