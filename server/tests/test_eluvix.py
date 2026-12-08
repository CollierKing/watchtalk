"""Eluvix Sovereign AI OS integration tests, offline via httpx.MockTransport."""

from __future__ import annotations

import io
import json
import wave
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from langchain_core.messages import HumanMessage
from pipecat.frames.frames import (
    ErrorFrame,
    TTSAudioRawFrame,
    TranscriptionFrame,
)

from watchtalk_server import protocol
from watchtalk_server.agent import AgentLLMService, ModelCallTimer
from watchtalk_server.config import load_profile
from watchtalk_server.frames import AgentEventFrame, RouteInfoFrame
from watchtalk_server.pipelines import agent_model, build_pipeline
from watchtalk_server.stages import model_call_stats
from watchtalk_server.tool_settings import ToolSettings, normalize_eluvix_url
from watchtalk_server.toolkit import AgentContext, ToolUnavailableError
from watchtalk_server.tools import TOOLS as ALL_TOOLS
from watchtalk_server.transport import WatchTalkTransport
from watchtalk_server.eluvix import (
    EluvixChatModel,
    EluvixSettings,
    EluvixSTTService,
    EluvixTTSService,
    ask_eluvix,
    decode_tts_audio,
    eluvix_status,
    merge_chunks,
    probe_eluvix_status,
    recall_memory,
    remember_fact,
    resolve_eluvix,
    sync_thread_summary_to_eluvix,
)

from .test_config import TOKEN, fake_session
from .test_settings import make_app, save


def _wav_bytes(sample_rate: int = 16_000, frames: int = 320, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    samples = np.arange(frames * channels, dtype="<i2") * 25
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _fake_runtime(transport: httpx.MockTransport, *, memory_on: bool = True):
    model = EluvixChatModel(base_url="https://127.0.0.1:3588", transport=transport)
    settings = ToolSettings(
        eluvix_url="https://127.0.0.1:3588",
        eluvix_api_key="elx_secret_key",
        eluvix_tier="auto",
        eluvix_memory_on=memory_on,
    )
    ctx = AgentContext(
        model=model,
        settings=settings,
        memory={"eluvix_transport": transport},
    )
    return SimpleNamespace(context=ctx)


# MARK: - URL normalization & secret safety


def test_normalize_eluvix_url_rewrites_localhost_and_api_suffix():
    assert normalize_eluvix_url("http://localhost:3588/") == "http://127.0.0.1:3588"
    assert normalize_eluvix_url("https://LOCALHOST:3588/api/v1/") == "https://127.0.0.1:3588"
    assert normalize_eluvix_url("https://eluvix.tail.ts.net/v1") == "https://eluvix.tail.ts.net"


def test_eluvix_settings_redacts_api_key():
    settings = resolve_eluvix(
        {"WATCHTALK_ELUVIX_URL": "https://localhost:3588/api/v1", "WATCHTALK_ELUVIX_API_KEY": "elx_super_secret"}
    )
    assert settings.base_url == "https://127.0.0.1:3588"
    assert settings.configured is True
    assert "elx_super_secret" not in repr(settings)
    assert "elx_super_secret" not in str(settings)


# MARK: - Profile & pipeline wiring


def test_eluvix_profile_builds_pipeline_with_all_tools():
    profile = load_profile("eluvix")
    assert len(profile.voices) == 28
    assert profile.default_voice == "af_heart"
    assert not profile.allow_transcripts

    tool_names = set(ALL_TOOLS)
    assert {"remember_fact", "recall_memory", "ask_eluvix", "eluvix_status"} <= tool_names

    built = build_pipeline(profile, WatchTalkTransport(fake_session()), {})
    kinds = [type(p).__name__ for p in built.processors]
    assert kinds[1:6] == [
        "EluvixSTTService",
        "LLMUserAggregator",
        "AgentLLMService",
        "LLMTextProcessor",
        "EluvixTTSService",
    ]
    model = agent_model(profile)
    assert isinstance(model, EluvixChatModel)
    assert model.base_url == "https://127.0.0.1:3588"
    assert model.model == "auto"


# MARK: - Chat model streaming & Switchyard headers


async def test_eluvix_chat_model_streams_sse_tool_calls_and_headers():
    captured_headers: dict[str, str] = {}
    captured_payload: dict[str, object] = {}

    sse = "\n".join(
        [
            'data: {"choices":[{"delta":{"content":"Hello "}}]}',
            'data: {"choices":[{"delta":{"content":"world"}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"recall_memory","arguments":"{\\"query\\":"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"coffee\\"}"}}]}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":5,"total_tokens":17}}',
            "data: [DONE]",
        ]
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_headers, captured_payload
        captured_headers = dict(request.headers)
        captured_payload = json.loads(request.content)
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-eluvix-upstream": "lemonade",
                "x-eluvix-model": "Qwen3-8B-GGUF",
                "x-eluvix-tier": "eluvix/fast-local",
                "x-eluvix-cost-usd": "0.000000",
                "x-eluvix-kv-radix-hit-ratio": "0.875",
            },
            content=sse,
        )

    model = EluvixChatModel(
        base_url="https://localhost:3588",
        model="eluvix/fast-local",
        api_key="elx_tok",
        session_id="sess-99",
        transport=httpx.MockTransport(handler),
    ).bind_tools([recall_memory])

    chunks = [chunk.message async for chunk in model._astream([HumanMessage("hi")])]
    merged = merge_chunks(chunks)

    assert captured_headers.get("authorization") == "Bearer elx_tok"
    assert captured_headers.get("x-eluvix-session") == "sess-99"
    assert captured_payload["reasoning_effort"] == "none"
    assert merged.content == "Hello world"
    assert merged.tool_calls == [{"name": "recall_memory", "args": {"query": "coffee"}, "id": "call_1", "type": "tool_call"}]
    assert merged.response_metadata["eluvix_upstream"] == "lemonade"
    assert merged.response_metadata["cost_usd"] == 0.0
    assert merged.response_metadata["kv_radix_hit_ratio"] == 0.875

    stats = model_call_stats(1.0, 1.1, 1.3, merged.response_metadata, merged.usage_metadata, len(merged.tool_calls))
    assert stats["cost_usd"] == 0.0
    assert stats["kv_hit_ratio"] == 0.875
    assert stats["input_tokens"] == 12
    assert stats["output_tokens"] == 5


async def test_eluvix_chat_model_agenerate_and_route_info_frame():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "x-eluvix-upstream": "anthropic",
                "x-eluvix-model": "claude-sonnet",
                "x-eluvix-tier": "eluvix/heavy-reasoning",
                "x-eluvix-cost-usd": "0.0125",
            },
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Done.",
                            "tool_calls": [
                                {"id": "tc_1", "function": {"name": "eluvix_status", "arguments": '{"aspect":"routing"}'}}
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
            },
        )

    model = EluvixChatModel(
        model="eluvix/heavy-reasoning",
        transport=httpx.MockTransport(handler),
    )
    result = await model._agenerate([HumanMessage("deep question")])
    ai = result.generations[0].message
    assert ai.content == "Done."
    assert ai.tool_calls[0]["name"] == "eluvix_status"
    assert ai.response_metadata["eluvix_upstream"] == "anthropic"
    assert ai.response_metadata["cost_usd"] == 0.0125

    pushed: list[object] = []

    class RecorderService(AgentLLMService):
        def __init__(self):
            pass

        async def push_frame(self, frame, direction=None):
            pushed.append(frame)

    timer = ModelCallTimer(RecorderService())
    meta = {"langgraph_node": "model"}
    await timer.event({"event": "on_chat_model_start", "run_id": "r1", "metadata": meta})
    await timer.event({"event": "on_chat_model_end", "run_id": "r1", "metadata": meta, "data": {"output": ai}})
    route_frames = [f for f in pushed if isinstance(f, RouteInfoFrame)]
    assert len(route_frames) == 1
    rf = route_frames[0]
    assert (rf.upstream, rf.model, rf.tier, rf.local, rf.cost_usd) == (
        "anthropic",
        "claude-sonnet",
        "eluvix/heavy-reasoning",
        False,
        0.0125,
    )


# MARK: - Sovereign STT & TTS


async def test_eluvix_stt_posts_wav_and_handles_empty_segments():
    captured_filename: str | None = None

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_filename
        body = request.content.decode("latin1")
        captured_filename = "audio.wav" if 'filename="audio.wav"' in body else None
        return httpx.Response(200, json={"text": "check status", "segments": [{"text": "check status", "no_speech_prob": 0.02}]})

    stt = EluvixSTTService(transport=httpx.MockTransport(ok_handler))
    stt._sample_rate = 16_000
    frames = [f async for f in stt.run_stt(b"\x00\x00" * 320)]
    assert captured_filename == "audio.wav"
    assert any(isinstance(f, TranscriptionFrame) and f.text == "check status" for f in frames)

    pushed_events: list[object] = []
    stt_empty = EluvixSTTService(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"text": "", "segments": [{"text": "uh", "no_speech_prob": 0.95}]})
        )
    )
    stt_empty._sample_rate = 16_000
    stt_empty.push_frame = lambda frame, direction=None: pushed_events.append(frame) or _noop()  # type: ignore[method-assign]
    empty_frames = [f async for f in stt_empty.run_stt(b"\x00\x00" * 320)]
    assert empty_frames == []
    assert any(isinstance(f, AgentEventFrame) and f.event.startswith("stt_empty:") for f in pushed_events)

    err_stt = EluvixSTTService(transport=httpx.MockTransport(lambda _req: httpx.Response(503)))
    err_stt._sample_rate = 16_000
    err_frames = [f async for f in err_stt.run_stt(b"\x00\x00" * 320)]
    assert any(isinstance(f, ErrorFrame) for f in err_frames)


async def _noop():
    return None


async def test_eluvix_tts_decodes_and_resamples_to_24k():
    wav_16k = _wav_bytes(sample_rate=16_000, frames=320, channels=1)  # 20 ms -> 480 samples @ 24 kHz
    pcm_from_16k = decode_tts_audio(wav_16k, target_rate=24_000)
    assert len(pcm_from_16k) == 480 * 2

    wav_48k_stereo = _wav_bytes(sample_rate=48_000, frames=960, channels=2)  # 20 ms -> 480 samples @ 24 kHz
    pcm_from_48k = decode_tts_audio(wav_48k_stereo, target_rate=24_000)
    assert len(pcm_from_48k) == 480 * 2

    tts = EluvixTTSService(sample_rate=24_000, transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=wav_16k)))
    frames = [f async for f in tts.run_tts("Ready.", "ctx-1")]
    audio_frames = [f for f in frames if isinstance(f, TTSAudioRawFrame)]
    assert audio_frames and all(f.sample_rate == 24_000 and f.num_channels == 1 for f in audio_frames)
    assert all(not isinstance(f, ErrorFrame) for f in frames)


# MARK: - Sovereign tools, episodic sync, protocol, dashboard


async def test_eluvix_tools_and_episodic_sync():
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        if request.url.path == "/api/v1/memory" and request.method == "POST":
            return httpx.Response(201, json={"ok": True})
        if request.url.path == "/api/v1/memory" and request.method == "GET":
            if request.url.params.get("q"):
                return httpx.Response(200, json={"recall": {"text": "Prefers espresso in the morning."}})
            return httpx.Response(200, json={"provider": "eluvix-l0-l4"})
        if request.url.path == "/api/v1/chat/completions":
            return httpx.Response(
                200,
                headers={"x-eluvix-model": "claude-opus"},
                json={"choices": [{"message": {"content": "42 is the answer."}}]},
            )
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}, {"id": "eluvix/fast-local"}]})
        if request.url.path == "/api/v1/route-explain":
            return httpx.Response(
                200,
                json={"chosenUpstreamId": "lemonade", "chosenModel": "Qwen3-8B", "estimatedCostPer1kTokens": 0.0},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    rt = _fake_runtime(transport)

    saved = await remember_fact.coroutine(fact="Likes black coffee", category="preference", runtime=rt)
    assert "preference" in saved
    assert json.loads(calls[-1][2])["level"] == "L2"

    recalled = await recall_memory.coroutine(query="coffee", limit=5, runtime=rt)
    assert "espresso" in recalled

    escalated = await ask_eluvix.coroutine(question="Explain Bell's theorem", tier="eluvix/heavy-reasoning", runtime=rt)
    assert "(claude-opus)" in escalated and "42" in escalated

    status_line = await eluvix_status.coroutine(aspect="summary", runtime=rt)
    assert "2 models" in status_line and "Qwen3-8B" in status_line and "eluvix-l0-l4" in status_line

    eluvix_cfg = EluvixSettings(base_url="https://127.0.0.1:3588", api_key="elx_tok", memory_on=True, configured=True)
    assert await sync_thread_summary_to_eluvix(eluvix_cfg, 42, "watch", "Coffee order", "Ordered black coffee.", transport=transport)
    assert json.loads(calls[-1][2])["uri"] == "watchtalk://thread/42"

    assert not await sync_thread_summary_to_eluvix(
        EluvixSettings(base_url="https://127.0.0.1:3588", memory_on=False, configured=True),
        43,
        "chat",
        "Skipped",
        "Should not sync.",
        transport=transport,
    )

    down_rt = _fake_runtime(httpx.MockTransport(lambda _req: httpx.Response(401)))
    with pytest.raises(ToolUnavailableError):
        await remember_fact.coroutine(fact="nope", category="note", runtime=down_rt)


def test_protocol_and_dashboard_eluvix_routes(tmp_path, monkeypatch):
    valid_start = {
        "type": "session.start",
        "protocol_version": 1,
        "audio": {"uplink": protocol.UPLINK_FORMAT, "downlink": protocol.DOWNLINK_FORMAT},
        "client": {"app": "WatchTalk", "platform": "wearOS"},
        "options": {"transcripts": True, "tier": "eluvix/fast-local"},
    }
    parsed = protocol.parse_start(valid_start)
    assert parsed.tier == "eluvix/fast-local"

    bad_start = {**valid_start, "options": {"transcripts": True, "tier": ""}}
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_start(bad_start)

    route_msg = protocol.agent_route("lemonade", "Qwen3-8B", "eluvix/fast-local", True, 0.0)
    assert route_msg["type"] == "agent.route" and route_msg["local"] is True

    client, _store = make_app(tmp_path)
    monkeypatch.setenv("WATCHTALK_ELUVIX_API_KEY", "elx_env_tok")
    saved = save(
        client,
        eluvix_url="https://localhost:3588/api/v1",
        eluvix_api_key="elx_dash_secret",
        eluvix_tier="eluvix/code-specialist",
        eluvix_memory_on=False,
    )
    assert saved.status_code == 200
    shown = client.get("/api/dashboard/settings").json()
    assert shown["eluvix_url"] == "https://127.0.0.1:3588"
    assert shown["eluvix_key_set"] is True
    assert shown["eluvix_env_set"] is True
    assert shown["eluvix_tier"] == "eluvix/code-specialist"
    assert shown["eluvix_memory_on"] is False
    assert "elx_dash_secret" not in json.dumps(shown)

    cleared = save(client, clear_eluvix_api_key=True)
    assert cleared.status_code == 200
    assert client.get("/api/dashboard/settings").json()["eluvix_key_set"] is False

    bad_tier = save(client, eluvix_tier="eluvix/nonexistent")
    assert bad_tier.status_code == 400

    voices = client.get("/voices", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert voices["eluvix"]["tier"] == "eluvix/code-specialist"
    assert "eluvix/fast-local" in voices["eluvix"]["tiers"]

    def fake_probe_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        if request.url.path == "/api/v1/route-explain":
            return httpx.Response(200, json={"chosenUpstreamId": "lemonade", "chosenModel": "Qwen3-8B", "local": True})
        if request.url.path == "/api/v1/memory":
            return httpx.Response(200, json={"provider": "eluvix"})
        return httpx.Response(404)

    monkeypatch.setattr(
        "watchtalk_server.dashboard.probe_eluvix_status",
        lambda eluvix: probe_eluvix_status(eluvix, transport=httpx.MockTransport(fake_probe_handler)),
    )
    probe = client.get("/api/dashboard/eluvix/status")
    assert probe.status_code == 200
    assert probe.json()["reachable"] is True
    assert probe.json()["chosen_upstream"] == "lemonade"
    assert probe.json()["local_zero_cost"] is True
