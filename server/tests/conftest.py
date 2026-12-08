"""Fixtures: a real server process on the `fake` profile, and wire-protocol helpers."""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from websockets.asyncio.client import connect

from watchtalk_server import protocol
from watchtalk_server.push import ApnsSettings

SERVER_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RESUME_WINDOW_SECONDS = 2

# MARK: - APNs key (sections 6.13, 6.14)


@pytest.fixture(autouse=True)
def private_chat_db(tmp_path, monkeypatch):
    """An app made in a test keeps its chat threads in the test's folder, never the real database."""
    monkeypatch.setattr("watchtalk_server.app.CHAT_DB", tmp_path / "chat-default.sqlite3")


@pytest.fixture
def key(tmp_path):
    private = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "AuthKey_TEST.p8"
    path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return private, path


@pytest.fixture
def apns(key):
    return ApnsSettings(key_file=key[1], key_id="KEY1234567", team_id="TEAM123456", bundle_id="com.example.watchtalk.watchkitapp")


# MARK: - Server process


@dataclass
class ServerProcess:
    url: str
    port: int
    token: str
    log: Path
    process: subprocess.Popen

    def log_text(self) -> str:
        return self.log.read_text()

    def wait_for_log(self, needle: str, timeout: float = 5.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.log_text()
            if needle in text:
                return text
            time.sleep(0.1)
        raise AssertionError(f"{needle!r} not in server log")

    def summary_for(self, session_id: str) -> dict:
        self.wait_for_log(f'"session_id":"{session_id}"')
        for line in self.log_text().splitlines():
            if '"event":"session_summary"' in line and session_id in line:
                return json.loads(line[line.index("{") :])
        raise AssertionError("no summary line")

    def stop(self):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(log_dir: Path, profile: str = "fake", **extra_env: str) -> ServerProcess:
    port = free_port()
    token = secrets.token_urlsafe(32)
    log = log_dir / f"server-{port}.log"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.endswith("_API_KEY") and not key.startswith("WATCHTALK_")
    }
    env.update(
        WATCHTALK_PROFILE=profile,
        WATCHTALK_TOKENS=f"{secrets.token_urlsafe(32)},{token}",
        WATCHTALK_HOST="127.0.0.1",
        WATCHTALK_PORT=str(port),
        WATCHTALK_LOG_LEVEL="INFO",
        # The shared server takes many deliberate bad-token requests from one
        # client; the limit itself is tested on its own server.
        WATCHTALK_AUTH_FAILURE_LIMIT="1000",
        # Short, so tests of a dropped session that is never resumed end quickly.
        WATCHTALK_RESUME_WINDOW_SECONDS=str(RESUME_WINDOW_SECONDS),
        # Never the real device store in the home directory.
        WATCHTALK_PUSH_STORE=str(log_dir / f"push-{port}.json"),
        WATCHTALK_VOICEMAIL_STORE=str(log_dir / f"voicemail-{port}"),
        WATCHTALK_CHAT_DB=str(log_dir / f"chat-{port}.sqlite3"),
    )
    env.update(extra_env)
    process = subprocess.Popen(
        [sys.executable, "-m", "watchtalk_server"],
        cwd=SERVER_ROOT,
        env=env,
        stdout=log.open("w"),
        stderr=subprocess.STDOUT,
    )
    server = ServerProcess(f"ws://127.0.0.1:{port}/ws", port, token, log, process)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            return server
        except OSError:
            if process.poll() is not None:
                raise RuntimeError(f"server exited:\n{log.read_text()}")
            time.sleep(0.2)
    server.stop()
    raise RuntimeError("server did not start")


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    process = start_server(tmp_path_factory.mktemp("server"))
    yield process
    process.stop()


@pytest.fixture
def fresh_server(tmp_path):
    process = start_server(tmp_path)
    yield process
    process.stop()


# MARK: - Wire helpers


def start_message(**overrides) -> dict:
    message = {
        "type": "session.start",
        "protocol_version": 1,
        "audio": {"uplink": dict(protocol.UPLINK_FORMAT), "downlink": dict(protocol.DOWNLINK_FORMAT)},
        "client": {
            "app": "WatchTalk",
            "app_version": "0.1.0",
            "platform": "watchOS",
            "os_version": "26.5",
            "device_model": "Watch7,8",
        },
        "options": {"transcripts": False},
    }
    message.update(overrides)
    return message


def connect_ws(server: ServerProcess, token: str | None = None):
    headers = {"Authorization": f"Bearer {token or server.token}"}
    return connect(server.url, additional_headers=headers, compression=None, max_size=None)


async def recv_json(ws, timeout: float = 5.0) -> dict:
    import asyncio

    while True:
        message = await asyncio.wait_for(ws.recv(), timeout)
        if isinstance(message, str):
            return json.loads(message)


async def start_session(ws, **overrides) -> dict:
    await ws.send(json.dumps(start_message(**overrides)))
    ready = await recv_json(ws, timeout=12)
    assert ready["type"] == "session.ready", ready
    return ready


async def expect_closed(ws, timeout: float = 5.0) -> int | None:
    import asyncio

    from websockets.exceptions import ConnectionClosed

    try:
        while True:
            await asyncio.wait_for(ws.recv(), timeout)
    except ConnectionClosed:
        pass
    return ws.close_code
