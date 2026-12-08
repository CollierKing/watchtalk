"""WAV test client: talks to the server over wire protocol v1 like the Watch does.

Streams a WAV file as uplink audio in real time, records the agent's reply to
a WAV file, optionally talks over the agent (barge-in), checks the server's
messages against the SPEC section 6 ordering rules, and prints a JSON
summary. Exit status 0 means the conversation completed with no violations.

    uv run watchtalk-testclient --wav tests/fixtures/question.wav --out reply.wav --barge-in-ms 800

`--codec opus` offers Opus (section 5.6) and, if the server picks it, sends
and receives 20 ms Opus packets, decoded for the checks and the reply WAV.

`--resume` drops the connection without a close frame right after
`session.ready`, reconnects, and resumes the session (section 6.11) before
talking, as the Watch does after a network change.

The token comes from WATCHTALK_TOKEN, or else the first WATCHTALK_TOKENS entry
in the server's .env. It is never printed and never put in the URL. Through
the Cloudflare Tunnel, also set WATCHTALK_ACCESS_CLIENT_ID and
WATCHTALK_ACCESS_CLIENT_SECRET (the Access service token), as the Watch does.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import soxr
from dotenv import dotenv_values
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from watchtalk_server import codec, protocol
from watchtalk_server.config import SERVER_ROOT

# MARK: - Audio files


def read_uplink_wav(path: Path) -> bytes:
    """Reads a PCM16 WAV and converts it to the uplink format (16 kHz mono)."""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise SystemExit(f"{path}: only 16-bit PCM WAV is supported")
        rate, channels = w.getframerate(), w.getnchannels()
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype("<i2")
    if rate != protocol.UPLINK_SAMPLE_RATE:
        samples = soxr.resample(samples, rate, protocol.UPLINK_SAMPLE_RATE).astype("<i2")
    pcm = samples.tobytes()
    return pcm[: len(pcm) - len(pcm) % protocol.UPLINK_FRAME_BYTES]


def write_downlink_wav(path: Path, pcm: bytes):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(protocol.DOWNLINK_SAMPLE_RATE)
        w.writeframes(pcm)


def default_token() -> str | None:
    if token := os.environ.get("WATCHTALK_TOKEN"):
        return token
    tokens = dotenv_values(SERVER_ROOT / ".env").get("WATCHTALK_TOKENS") or ""
    return next((t.strip() for t in tokens.split(",") if t.strip()), None)


def access_headers(env=os.environ) -> dict[str, str]:
    """Cloudflare Access service token headers, when both values are set."""
    client_id = env.get("WATCHTALK_ACCESS_CLIENT_ID", "").strip()
    client_secret = env.get("WATCHTALK_ACCESS_CLIENT_SECRET", "").strip()
    if bool(client_id) != bool(client_secret):
        raise SystemExit("Set both WATCHTALK_ACCESS_CLIENT_ID and WATCHTALK_ACCESS_CLIENT_SECRET, or neither")
    if not client_id:
        return {}
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": client_secret}


# MARK: - Conversation


@dataclass
class Turn:
    started: float
    reason: str = ""
    cleared: bool = False
    audio_bytes: int = 0
    first_audio: float | None = None
    max_ahead_ms: float = 0.0


@dataclass
class Result:
    events: list[dict] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    first_audio_ms: list[int] = field(default_factory=list)
    server_end_reason: str | None = None
    close_code: int | None = None
    reply_pcm: bytearray = field(default_factory=bytearray)
    resumed: bool | None = None
    codec: str = protocol.PCM
    # From `session.ready`; names the session's `session_summary` line and MLflow run.
    session_id: str | None = None

    def summary(self) -> dict:
        return {
            "session_id": self.session_id,
            "events": self.events,
            "turns": [
                {
                    "reason": t.reason,
                    "cleared": t.cleared,
                    "audio_s": round(t.audio_bytes / 2 / protocol.DOWNLINK_SAMPLE_RATE, 2),
                    "max_ahead_ms": round(t.max_ahead_ms),
                }
                for t in self.turns
            ],
            "interruptions": sum(1 for t in self.turns if t.reason == "interrupted"),
            "first_audio_ms": self.first_audio_ms,
            "resumed": self.resumed,
            "codec": self.codec,
            "server_end_reason": self.server_end_reason,
            "close_code": self.close_code,
            "violations": self.violations,
        }


class Conversation:
    """Plays the Watch's side of one session (SPEC sections 4.3, 6.6, 6.8)."""

    def __init__(self, url: str, token: str, speech: bytes, barge_in_ms: int | None,
                 after_speech: str, timeout: float, resume: bool = False,
                 offer_codec: str = protocol.PCM):
        self.url = url
        self.resume = resume
        self.offer = offer_codec
        self._encoder: codec.OpusEncoder | None = None
        self._decoder: codec.OpusDecoder | None = None
        self.token = token
        self.speech = speech
        self.barge_in_ms = barge_in_ms
        self.after_speech = after_speech
        self.timeout = timeout
        self.result = Result()
        self._t0 = time.monotonic()
        self._speak = asyncio.Event()
        self._speaking = False
        self._speech_ended_at: float | None = None
        self._done = asyncio.Event()
        self._turn: Turn | None = None
        self._discarding = False
        self._barged = False

    def _now(self) -> float:
        return time.monotonic() - self._t0

    def _event(self, message: dict):
        entry = {"t": round(self._now(), 3), "type": message.get("type")}
        for key in ("reason", "code", "fatal"):
            if key in message:
                entry[key] = message[key]
        self.result.events.append(entry)

    def _connect(self):
        headers = {"Authorization": f"Bearer {self.token}", **access_headers()}
        return connect(self.url, additional_headers=headers, compression=None,
                       max_size=64 * 1024, ping_interval=10, ping_timeout=5)

    async def _start(self, ws, resume: dict | None = None) -> dict:
        start = {
            "type": "session.start",
            "protocol_version": protocol.PROTOCOL_VERSION,
            "audio": {"uplink": protocol.UPLINK_FORMAT, "downlink": protocol.DOWNLINK_FORMAT},
            "client": {"app": "WatchTalk-testclient", "app_version": "0.1.0",
                       "platform": "macOS", "os_version": "", "device_model": ""},
            "options": {"transcripts": False,
                        **({"audio_codecs": [self.offer]} if self.offer != protocol.PCM else {})},
        }
        if resume:
            start["resume"] = resume
        await ws.send(protocol.encode(start))
        ready = json.loads(await asyncio.wait_for(ws.recv(), 12))
        self._event(ready)
        return ready

    async def run(self) -> Result:
        resume = None
        if self.resume:
            async with self._connect() as ws:
                ready = await self._start(ws)
                if ready.get("type") != "session.ready" or "resume_token" not in ready:
                    self.result.violations.append("first connection: no resumable session.ready")
                    return self.result
                resume = {"session_id": ready["session_id"], "token": ready["resume_token"]}
                ws.transport.abort()  # A network drop: no close frame.
        async with self._connect() as ws:
            ready = await self._start(ws, resume)
            if ready.get("type") != "session.ready":
                self.result.violations.append(f"expected session.ready, got {ready.get('type')}")
                await self._drain(ws)
                return self.result
            self._use_codec(ready)
            self.result.session_id = ready.get("session_id")
            if resume:
                self.result.resumed = ready.get("resumed") is True
                if not self.result.resumed or ready.get("session_id") != resume["session_id"]:
                    self.result.violations.append("session was not resumed (section 6.11)")
            self._t0 = time.monotonic()
            self._speak.set()
            uplink = asyncio.create_task(self._uplink(ws))
            try:
                await asyncio.wait_for(self._receive_until_done(ws), self.timeout)
            except TimeoutError:
                self.result.violations.append("conversation did not complete in time")
            uplink.cancel()
            await self._hang_up(ws)
        return self.result

    async def _uplink(self, ws):
        """Sends audio continuously: speech when asked, else silence or nothing (mute)."""
        frame = protocol.UPLINK_FRAME_BYTES
        silence = bytes(frame)
        next_send = time.monotonic()
        while True:
            if self._speak.is_set():
                self._speak.clear()
                self._speaking = True
                for start in range(0, len(self.speech), frame):
                    await self._send_audio(ws, self.speech[start : start + frame])
                    next_send += protocol.UPLINK_FRAME_SECONDS
                    await asyncio.sleep(max(0, next_send - time.monotonic()))
                self._speaking = False
                self._speech_ended_at = time.monotonic()
                continue
            if self.after_speech == "silence":
                await self._send_audio(ws, silence)
            next_send += protocol.UPLINK_FRAME_SECONDS
            await asyncio.sleep(max(0, next_send - time.monotonic()))
            if self.after_speech == "mute":
                next_send = max(next_send, time.monotonic())

    async def _receive_until_done(self, ws):
        while not self._done.is_set():
            message = await ws.recv()
            if isinstance(message, bytes):
                self._on_audio(message)
            else:
                self._on_control(json.loads(message))

    def _use_codec(self, ready: dict):
        """Section 5.6: the formats in `session.ready` decide the codec."""
        encoding = ready.get("audio", {}).get("downlink", {}).get("encoding", protocol.PCM)
        self.result.codec = encoding
        if encoding == protocol.OPUS:
            self._encoder = codec.OpusEncoder(protocol.UPLINK_SAMPLE_RATE, 24000)
            self._decoder = codec.OpusDecoder(protocol.DOWNLINK_SAMPLE_RATE)
        elif self.offer != protocol.PCM:
            self.result.violations.append(f"offered {self.offer}, server chose {encoding}")

    async def _send_audio(self, ws, pcm: bytes):
        if self._encoder:
            for packet in self._encoder.encode(pcm):
                await ws.send(packet)
        else:
            await ws.send(pcm)

    def _on_audio(self, data: bytes):
        if not protocol.valid_audio_frame(data, protocol.MAX_DOWNLINK_BINARY, self.result.codec):
            self.result.violations.append(f"invalid downlink frame of {len(data)} bytes")
        if self._decoder:
            if not self._discarding and self._turn is not None:
                decoded = self._decoder.decode(data)
                if decoded is None:
                    self.result.violations.append(f"undecodable Opus packet of {len(data)} bytes")
                    return
                data = decoded
        if self._discarding:
            self.result.violations.append("audio after playback.clear (rule 6.7.4)")
            return
        turn = self._turn
        if turn is None:
            self.result.violations.append("audio outside a turn (rule 6.7.3)")
            return
        now = time.monotonic()
        if turn.first_audio is None:
            turn.first_audio = now
            if self._speech_ended_at and not self._speaking:
                self.result.first_audio_ms.append(round((now - self._speech_ended_at) * 1000))
                self._speech_ended_at = None
            if self.barge_in_ms is not None and not self._barged:
                self._barged = True
                asyncio.get_running_loop().call_later(self.barge_in_ms / 1000, self._speak.set)
        turn.audio_bytes += len(data)
        sent_s = turn.audio_bytes / 2 / protocol.DOWNLINK_SAMPLE_RATE
        turn.max_ahead_ms = max(turn.max_ahead_ms, (sent_s - (now - turn.first_audio)) * 1000)
        self.result.reply_pcm.extend(data)

    def _on_control(self, message: dict):
        self._event(message)
        type_ = message.get("type")
        if message.get("protocol_version") != protocol.PROTOCOL_VERSION:
            self.result.violations.append(f"{type_} without protocol_version 1")
        if type_ == "agent.speaking.started":
            if self._turn is not None:
                self.result.violations.append("overlapping turns (rule 6.7.3)")
            self._turn = Turn(started=self._now())
            self.result.turns.append(self._turn)
            self._discarding = False
        elif type_ == "playback.clear":
            if self._turn is None or self._turn.audio_bytes == 0:
                self.result.violations.append("playback.clear without turn audio (rule 6.7.4)")
            else:
                self._turn.cleared = True
            self._discarding = True
        elif type_ == "agent.speaking.stopped":
            if self._turn is None:
                self.result.violations.append("agent.speaking.stopped outside a turn")
                return
            self._turn.reason = message.get("reason", "")
            if self._turn.reason == "interrupted" and self._turn.audio_bytes and not self._turn.cleared:
                self.result.violations.append("interrupted turn without playback.clear (rule 6.7.4)")
            self._turn = None
            if self._turn_goal_met():
                self._done.set()
        elif type_ == "session.end":
            self.result.server_end_reason = message.get("reason")
            self._done.set()
        elif type_ == "error":
            self.result.violations.append(f"server error {message.get('code')}")

    def _turn_goal_met(self) -> bool:
        reasons = [t.reason for t in self.result.turns]
        if self.barge_in_ms is None:
            return "completed" in reasons
        return "interrupted" in reasons and reasons[-1] == "completed"

    async def _drain(self, ws):
        """Records what the server sends until it closes (after a fatal error)."""
        try:
            while True:
                message = await asyncio.wait_for(ws.recv(), 5)
                if isinstance(message, str):
                    self._on_control(json.loads(message))
        except (ConnectionClosed, TimeoutError):
            pass
        self.result.close_code = ws.close_code

    async def _hang_up(self, ws):
        """Section 4.3: stop audio, send session.end, wait at most 1 s, close 1000."""
        try:
            if self.result.server_end_reason is None:
                await ws.send(protocol.encode({"type": "session.end",
                                               "protocol_version": protocol.PROTOCOL_VERSION,
                                               "reason": "user_hangup"}))
                deadline = time.monotonic() + 1.0
                while (remaining := deadline - time.monotonic()) > 0:
                    message = await asyncio.wait_for(ws.recv(), remaining)
                    if isinstance(message, str):
                        parsed = json.loads(message)
                        self._event(parsed)
                        if parsed.get("type") == "session.end":
                            self.result.server_end_reason = parsed.get("reason")
                            break
            await ws.close(1000)
        except (ConnectionClosed, TimeoutError):
            pass
        self.result.close_code = ws.close_code


# MARK: - CLI


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws")
    parser.add_argument("--wav", type=Path, required=True, help="speech to send (PCM16 WAV)")
    parser.add_argument("--out", type=Path, help="where to write the reply (24 kHz WAV)")
    parser.add_argument("--barge-in-ms", type=int,
                        help="talk over the first reply this many ms after its first audio")
    parser.add_argument("--after-speech", choices=("silence", "mute"), default="silence",
                        help="send silence after speaking (unmuted), or nothing (muted)")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--codec", choices=(protocol.PCM, protocol.OPUS), default=protocol.PCM,
                        help="audio codec to offer (section 5.6)")
    parser.add_argument("--resume", action="store_true",
                        help="drop the first connection after session.ready, then resume the session")
    args = parser.parse_args()

    token = default_token()
    if not token:
        raise SystemExit("Set WATCHTALK_TOKEN or WATCHTALK_TOKENS in the server .env")
    conversation = Conversation(args.url, token, read_uplink_wav(args.wav), args.barge_in_ms,
                                args.after_speech, args.timeout, resume=args.resume,
                                offer_codec=args.codec)
    result = asyncio.run(conversation.run())
    if args.out:
        write_downlink_wav(args.out, bytes(result.reply_pcm))
    summary = result.summary()
    print(json.dumps(summary, indent=2))
    sys.exit(0 if not summary["violations"] and summary["turns"] else 1)


if __name__ == "__main__":
    main()
