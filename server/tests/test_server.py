"""End to end against a running server process (`fake` profile) over real WebSockets."""

import asyncio
import json
from array import array
import signal
import urllib.error
import urllib.request

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from watchtalk_server.commit import commit_label, server_commit, server_version
from watchtalk_server.testclient import Conversation, read_uplink_wav

from .conftest import (
    FIXTURES,
    RESUME_WINDOW_SECONDS,
    connect_ws,
    expect_closed,
    recv_json,
    start_message,
    start_server,
    start_session,
)

SPEECH = read_uplink_wav(FIXTURES / "question.wav")

# MARK: - Authentication (section 7)


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token-wrong-token-wrong-token"}, {"Authorization": "Basic abc"}],
)
async def test_bad_or_missing_token_gets_401_before_upgrade(server, headers):
    with pytest.raises(InvalidStatus) as e:
        async with connect(server.url, additional_headers=headers):
            pass
    assert e.value.response.status_code == 401


async def test_token_in_url_is_not_accepted(server):
    with pytest.raises(InvalidStatus) as e:
        async with connect(f"{server.url}?token={server.token}"):
            pass
    assert e.value.response.status_code == 401


async def test_second_configured_token_is_accepted(server):
    async with connect_ws(server) as ws:
        await start_session(ws)


async def test_repeated_bad_tokens_get_429_even_with_a_valid_token(tmp_path):
    server = start_server(tmp_path, WATCHTALK_AUTH_FAILURE_LIMIT="3")
    try:
        bad = {"Authorization": "Bearer wrong-token-wrong-token-wrong-token"}
        for _ in range(3):
            with pytest.raises(InvalidStatus) as e:
                async with connect(server.url, additional_headers=bad):
                    pass
            assert e.value.response.status_code == 401
        with pytest.raises(InvalidStatus) as e:
            async with connect_ws(server):
                pass
        assert e.value.response.status_code == 429
        assert 1 <= int(e.value.response.headers["Retry-After"]) <= 60
        # A different client, as identified by Cloudflare's edge, is not blocked.
        headers = {"Authorization": f"Bearer {server.token}", "CF-Connecting-IP": "203.0.113.7"}
        async with connect(server.url, additional_headers=headers) as ws:
            await start_session(ws)
        assert "too many failed token checks" in server.log_text()
        assert server.token not in server.log_text()
    finally:
        server.stop()


def test_healthz(server):
    with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/healthz") as r:
        assert json.load(r) == {"status": "ok", "version": server_version(), "commit": commit_label(server_commit())}
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"http://127.0.0.1:{server.port}/docs")


# MARK: - Session start (sections 6.5, 6.7)


async def expect_fatal(ws, code: str, close_code: int, timeout: float = 5.0):
    error = await recv_json(ws, timeout)
    assert (error["type"], error["code"], error["fatal"]) == ("error", code, True)
    end = await recv_json(ws)
    assert (end["type"], end["reason"]) == ("session.end", "error")
    assert await expect_closed(ws) == close_code


async def test_first_message_not_session_start_is_fatal(server):
    async with connect_ws(server) as ws:
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        await expect_fatal(ws, "session_not_started", 1002)


async def test_first_message_not_json_is_fatal(server):
    async with connect_ws(server) as ws:
        await ws.send("hello")
        await expect_fatal(ws, "session_not_started", 1002)


async def test_unsupported_version_closes_4001(server):
    async with connect_ws(server) as ws:
        await ws.send(json.dumps(start_message(protocol_version=2)))
        await expect_fatal(ws, "unsupported_protocol_version", 4001)


async def test_unsupported_audio_closes_4002(server):
    async with connect_ws(server) as ws:
        audio = {"uplink": {"encoding": "pcm_s16le", "sample_rate": 48000, "channels": 1},
                 "downlink": {"encoding": "pcm_s16le", "sample_rate": 24000, "channels": 1}}
        await ws.send(json.dumps(start_message(audio=audio)))
        await expect_fatal(ws, "unsupported_audio_format", 4002)


async def test_no_start_within_5_s_closes_4008(server):
    async with connect_ws(server) as ws:
        loop = asyncio.get_running_loop()
        began = loop.time()
        await expect_fatal(ws, "start_timeout", 4008, timeout=8)
        assert 4.5 < loop.time() - began < 7


async def test_audio_before_ready_is_dropped_silently(server):
    async with connect_ws(server) as ws:
        await ws.send(bytes(640))
        await start_session(ws)  # session.ready is the first message: no error.


async def test_invalid_start_is_non_fatal_then_valid_start_works(server):
    async with connect_ws(server) as ws:
        await ws.send(json.dumps(start_message(client="bad")))
        assert (await recv_json(ws))["code"] == "invalid_message"
        await start_session(ws)


# MARK: - After ready (sections 6.3, 6.4, 6.9, 6.10)


async def test_control_messages_after_ready(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        assert ready["transcripts"] is False and "provider" not in ready
        # Unknown type: ignored, no reply.
        await ws.send(json.dumps({"type": "future.feature", "protocol_version": 1}))
        # Invalid frames: dropped, connection stays open.
        await ws.send(b"\x00")
        await ws.send(b"")
        # Non-fatal errors.
        await ws.send("not json")
        assert (await recv_json(ws))["code"] == "invalid_message"
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 7, "reason": "user_hangup"}))
        assert (await recv_json(ws))["code"] == "invalid_message"
        await ws.send(json.dumps(start_message()))
        assert (await recv_json(ws))["code"] == "unexpected_message"
        # Keepalive: the server answers pings.
        await asyncio.wait_for(await ws.ping(), 5)
        # Hang-up handshake.
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        end = await recv_json(ws)
        assert (end["type"], end["reason"]) == ("session.end", "client_requested")
        assert await expect_closed(ws) == 1000
    summary = server.summary_for(ready["session_id"])
    assert summary["ended_by"] == "client:user_hangup" and summary["close_code"] == 1000


async def test_watch_call_stats_reach_the_summary(server):
    stats = {"ready_ms": 812, "downlink_packets": 250, "output_route": "Speaker", "engine_running": True}
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup", "stats": stats}))
        assert (await recv_json(ws))["reason"] == "client_requested"
        assert await expect_closed(ws) == 1000
    assert server.summary_for(ready["session_id"])["client_stats"] == stats


async def test_session_end_during_setup_is_answered(server):
    async with connect_ws(server) as ws:
        await ws.send(json.dumps(start_message()))
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        messages = [await recv_json(ws)]
        if messages[0]["type"] == "session.ready":
            messages.append(await recv_json(ws))
        assert messages[-1] == {"type": "session.end", "protocol_version": 1, "reason": "client_requested"}
        assert await expect_closed(ws) == 1000


@pytest.mark.parametrize("payload", [bytes(3202), "x" * 16385])
async def test_oversized_message_closes_1009(server, payload):
    async with connect_ws(server) as ws:
        await start_session(ws)
        await ws.send(payload)
        assert await expect_closed(ws) == 1009


async def test_client_drop_ends_session_normally_once_the_resume_window_passes(server):
    loop = asyncio.get_running_loop()
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        ws.transport.abort()  # No close frame: 1006 on the server side.
        dropped = loop.time()
    server.wait_for_log(f'"session_id":"{ready["session_id"]}"', timeout=RESUME_WINDOW_SECONDS + 5)
    assert loop.time() - dropped >= RESUME_WINDOW_SECONDS - 0.5
    summary = server.summary_for(ready["session_id"])
    assert (summary["ended_by"], summary["end_reason"], summary["resumes"]) == ("client", "", 0)


async def test_hang_up_is_not_resumable(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        assert await expect_closed(ws) == 1000
    async with connect_ws(server) as ws:
        again = await start_session(ws, resume=resume_of(ready))
        assert again["resumed"] is False and again["session_id"] != ready["session_id"]


# MARK: - Resume (section 6.11)


def resume_of(ready: dict) -> dict:
    return {"session_id": ready["session_id"], "token": ready["resume_token"]}


async def test_dropped_session_resumes_on_a_new_connection(server):
    async with connect_ws(server) as ws:
        first = await start_session(ws)
        assert first["resumed"] is False and len(first["resume_token"]) >= 32
        ws.transport.abort()
    async with connect_ws(server) as ws:
        second = await start_session(ws, resume=resume_of(first))
        assert (second["session_id"], second["resumed"]) == (first["session_id"], True)
        assert second["resume_token"] != first["resume_token"]
        # The resumed session still converses.
        for start in range(0, len(SPEECH), 640):
            await ws.send(SPEECH[start : start + 640])
            await asyncio.sleep(0.02)
        for _ in range(25):
            await ws.send(bytes(640))
            await asyncio.sleep(0.02)
        assert (await recv_json(ws, timeout=10))["type"] == "agent.speaking.started"
        await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        assert (await recv_json(ws))["reason"] == "client_requested"
    summary = server.summary_for(first["session_id"])
    assert (summary["resumes"], summary["ended_by"]) == (1, "client:user_hangup")
    log = server.log_text()
    assert first["resume_token"] not in log and second["resume_token"] not in log


async def test_test_client_resumes_and_converses(server):
    conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                after_speech="silence", timeout=20, resume=True)
    summary = (await conversation.run()).summary()
    assert summary["violations"] == [] and summary["resumed"] is True
    assert [t["reason"] for t in summary["turns"]] == ["completed"]


# MARK: - Opus (section 5.6)


async def test_conversation_with_interruption_over_opus(server):
    conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=800,
                                after_speech="silence", timeout=40, offer_codec="opus")
    summary = (await conversation.run()).summary()
    assert summary["violations"] == [] and summary["codec"] == "opus"
    assert [t["reason"] for t in summary["turns"]] == ["interrupted", "completed"]
    assert summary["turns"][1]["audio_s"] == pytest.approx(3.0, abs=0.1)
    assert all(t["max_ahead_ms"] <= 120 for t in summary["turns"])


async def test_opus_resumes_with_opus(server):
    conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                after_speech="silence", timeout=20, resume=True, offer_codec="opus")
    summary = (await conversation.run()).summary()
    assert summary["violations"] == [] and summary["resumed"] is True and summary["codec"] == "opus"


async def test_pcm_unless_opus_is_offered(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        assert ready["audio"]["uplink"]["encoding"] == "pcm_s16le"
    async with connect_ws(server) as ws:
        ready = await start_session(ws, options={"transcripts": False, "audio_codecs": ["flac", "opus"]})
        assert ready["audio"] == {
            "uplink": {"encoding": "opus", "sample_rate": 16000, "channels": 1, "frame_duration_ms": 20},
            "downlink": {"encoding": "opus", "sample_rate": 24000, "channels": 1, "frame_duration_ms": 20},
        }


async def test_server_can_turn_opus_off(tmp_path):
    server = start_server(tmp_path, WATCHTALK_AUDIO_CODECS="pcm_s16le")
    try:
        async with connect_ws(server) as ws:
            ready = await start_session(ws, options={"transcripts": False, "audio_codecs": ["opus"]})
            assert ready["audio"]["downlink"]["encoding"] == "pcm_s16le"
    finally:
        server.stop()


async def test_old_token_or_unknown_session_starts_a_new_session(server):
    async with connect_ws(server) as ws:
        first = await start_session(ws)
        ws.transport.abort()
    async with connect_ws(server) as ws:
        wrong = await start_session(ws, resume={"session_id": first["session_id"], "token": "x" * 32})
        assert wrong["resumed"] is False and wrong["session_id"] != first["session_id"]
    async with connect_ws(server) as ws:
        unknown = await start_session(ws, resume={"session_id": "no-such-session", "token": "x" * 32})
        assert unknown["resumed"] is False


async def test_resume_takes_over_a_socket_the_server_still_thinks_is_open(server):
    async with connect_ws(server) as old:
        first = await start_session(old)
        async with connect_ws(server) as new:
            second = await start_session(new, resume=resume_of(first))
            assert (second["session_id"], second["resumed"]) == (first["session_id"], True)
            assert await expect_closed(old) == 1001
            await new.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
            assert (await recv_json(new))["reason"] == "client_requested"


async def test_agent_turn_cut_off_by_a_drop_is_not_continued(server):
    async with connect_ws(server) as ws:
        first = await start_session(ws)
        for start in range(0, len(SPEECH), 640):
            await ws.send(SPEECH[start : start + 640])
            await asyncio.sleep(0.02)
        for _ in range(25):
            await ws.send(bytes(640))
            await asyncio.sleep(0.02)
        assert (await recv_json(ws, timeout=10))["type"] == "agent.speaking.started"
        await asyncio.wait_for(ws.recv(), 5)  # Some of the 3 s reply.
        ws.transport.abort()
    async with connect_ws(server) as ws:
        await start_session(ws, resume=resume_of(first))
        # No audio or turn messages left over from the interrupted reply.
        received = []
        with pytest.raises(TimeoutError):
            while True:
                received.append(await asyncio.wait_for(ws.recv(), 3.5))
        assert received == []


async def test_server_shutdown_sends_session_end(fresh_server):
    async with connect_ws(fresh_server) as ws:
        await start_session(ws)
        fresh_server.process.send_signal(signal.SIGINT)
        end = await recv_json(ws)
        assert (end["type"], end["reason"]) == ("session.end", "server_shutdown")
        assert await expect_closed(ws) == 1000
    assert fresh_server.process.wait(timeout=10) == 0
    assert "Traceback" not in fresh_server.log_text()


# MARK: - Conversation (sections 6.4, 6.6, 6.7, 8.4)


async def test_conversation_with_interruption(server):
    conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=800,
                                after_speech="silence", timeout=40)
    result = await conversation.run()
    summary = result.summary()
    assert summary["violations"] == []
    sequence = [(e["type"], e.get("reason")) for e in summary["events"]]
    assert sequence == [
        ("session.ready", None),
        ("agent.speaking.started", None),
        ("playback.clear", None),
        ("agent.speaking.stopped", "interrupted"),
        ("agent.speaking.started", None),
        ("agent.speaking.stopped", "completed"),
        ("session.end", "client_requested"),
    ]
    first, second = summary["turns"]
    assert first["cleared"] and first["audio_s"] < 2.5
    assert second["audio_s"] == pytest.approx(3.0, abs=0.05)
    # Downlink paced at real time: never more than ~100 ms ahead (section 6.4).
    assert all(t["max_ahead_ms"] <= 120 for t in summary["turns"])
    assert summary["close_code"] == 1000

    ready_id = None
    # The metrics line (section 8.4).
    log = server.wait_for_log('"interruptions":1')
    for line in log.splitlines():
        if '"event":"session_summary"' in line and '"interruptions":1' in line:
            ready_id = json.loads(line[line.index("{"):])
    assert ready_id and len(ready_id["first_audio_ms"]) == 2
    assert all(0 < ms < 3000 for ms in ready_id["first_audio_ms"])
    # Nothing secret in the log, and no DEBUG output by default.
    assert server.token not in log and "Bearer" not in log and "| DEBUG" not in log


async def test_muted_uplink_ends_the_user_turn(server):
    # The client stops sending entirely after speaking (mute). Only the
    # gap-as-silence rule can end the turn: the fake profile's VAD has no
    # idle timeout of its own.
    conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                after_speech="mute", timeout=20)
    summary = (await conversation.run()).summary()
    assert summary["violations"] == []
    assert [t["reason"] for t in summary["turns"]] == ["completed"]


# MARK: - Voices (sections 6.5, 8.3)


def tone_hz(pcm: bytes) -> float:
    """Average pitch of PCM16 audio from its zero crossings."""
    samples = array("h", pcm)
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return crossings / 2 / (len(samples) / 24000)


async def read_turn(ws, timeout: float = 5.0) -> tuple[list[tuple[str, str | None]], bytes]:
    """Messages and audio up to and including the next `agent.speaking.stopped`."""
    events, audio = [], b""
    while True:
        message = await asyncio.wait_for(ws.recv(), timeout)
        if isinstance(message, bytes):
            audio += message
            continue
        event = json.loads(message)
        events.append((event["type"], event.get("reason")))
        if event["type"] == "agent.speaking.stopped":
            return events, audio


async def hang_up(ws):
    await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
    assert await expect_closed(ws) == 1000


def voice_set(voice, **fields) -> str:
    return json.dumps({"type": "voice.set", "protocol_version": 1, "voice": voice, **fields})


async def test_ready_offers_voices_and_start_picks_one(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws, options={"voice": "high"})
        assert ready["voices"] == [{"id": "low", "name": "Low chime"}, {"id": "high", "name": "High chime"}]
        assert (ready["voice"], ready["voice_changes_in_call"]) == ("high", True)
        await hang_up(ws)
    assert server.summary_for(ready["session_id"])["voice"] == "high"


async def test_unknown_start_voice_falls_back_to_the_default(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws, options={"voice": "gone"})
        assert ready["voice"] == "low"
        await hang_up(ws)


async def test_invalid_voice_set_is_non_fatal(server):
    async with connect_ws(server) as ws:
        await start_session(ws)
        for bad in (voice_set("gone"), voice_set("high", preview="yes"), voice_set(7)):
            await ws.send(bad)
            assert (await recv_json(ws))["code"] == "invalid_message"
        await hang_up(ws)


async def test_preview_speaks_in_the_new_voice_and_the_choice_sticks(server):
    async with connect_ws(server) as ws:
        ready = await start_session(ws)
        await ws.send(voice_set("high", preview=True))
        events, audio = await read_turn(ws)
        assert events == [("agent.speaking.started", None), ("agent.speaking.stopped", "completed")]
        assert len(audio) == pytest.approx(24000 * 2, rel=0.05)  # The 1 s preview tone.
        assert tone_hz(audio) > 900  # High chime: 880 and 1320 Hz.
        await ws.send(voice_set("low", preview=True))
        _, audio = await read_turn(ws)
        assert tone_hz(audio) < 700  # Low chime: 440 and 660 Hz.
        await ws.send(voice_set("high"))  # No preview: nothing is spoken.
        await hang_up(ws)
    summary = server.summary_for(ready["session_id"])
    assert (summary["voice"], summary["voice_changes"]) == ("high", 3)
    assert [e for _, e in summary["timeline"] if e.startswith("voice")] == ["voice_preview", "voice_preview", "voice_set"]


async def test_preview_interrupts_the_agent_turn(server):
    async with connect_ws(server) as ws:
        await start_session(ws)
        await ws.send(voice_set("high", preview=True))
        assert (await recv_json(ws))["type"] == "agent.speaking.started"
        while not isinstance(await asyncio.wait_for(ws.recv(), 5), bytes):
            pass
        await ws.send(voice_set("low", preview=True))
        events, audio = await read_turn(ws)
        assert events[:2] == [("playback.clear", None), ("agent.speaking.stopped", "interrupted")]
        events, audio = await read_turn(ws)
        assert events == [("agent.speaking.started", None), ("agent.speaking.stopped", "completed")]
        assert tone_hz(audio) < 700
        await hang_up(ws)


async def test_resumed_session_keeps_its_voice(server):
    async with connect_ws(server) as ws:
        first = await start_session(ws)
        await ws.send(voice_set("high"))
        await asyncio.sleep(0.2)
        ws.transport.abort()
    async with connect_ws(server) as ws:
        # The resume's own voice option does not apply to a resumed session.
        second = await start_session(ws, resume=resume_of(first), options={"voice": "low"})
        assert (second["resumed"], second["voice"]) == (True, "high")
        await hang_up(ws)


# MARK: - Voice samples between calls (section 6.12)


def http_get(server, path: str, token: str | None = None):
    request = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}")
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    return urllib.request.urlopen(request, timeout=10)


def test_voice_list_over_http(server):
    with http_get(server, "/voices", server.token) as r:
        body = json.load(r)
    assert body == {
        "voices": [{"id": "low", "name": "Low chime"}, {"id": "high", "name": "High chime"}],
        "voice": "low",
        "samples": True,
        "eluvix": {
            "enabled": False,
            "tier": "auto",
            "tiers": [
                "auto",
                "eluvix/fast-local",
                "eluvix/code-specialist",
                "eluvix/heavy-reasoning",
                "eluvix/frontier-verified",
            ],
        },
    }


@pytest.mark.parametrize("path", ["/voices", "/voices/high/sample"])
@pytest.mark.parametrize("token", [None, "wrong-token-wrong-token-wrong-token"])
def test_voice_endpoints_need_the_token(server, path, token):
    with pytest.raises(urllib.error.HTTPError) as e:
        http_get(server, path, token)
    assert e.value.code == 401


def test_voice_sample_is_a_wav_in_that_voice(server):
    import io
    import wave

    with http_get(server, "/voices/high/sample", server.token) as r:
        assert r.headers["Content-Type"] == "audio/wav"
        data = r.read()
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 24000)
        pcm = w.readframes(w.getnframes())
    assert len(pcm) == 48000 and tone_hz(pcm) > 900
    with http_get(server, "/voices/low/sample", server.token) as r:
        with wave.open(io.BytesIO(r.read())) as w:
            assert tone_hz(w.readframes(w.getnframes())) < 700


def test_unknown_voice_sample_is_404(server):
    with pytest.raises(urllib.error.HTTPError) as e:
        http_get(server, "/voices/gone/sample", server.token)
    assert e.value.code == 404
