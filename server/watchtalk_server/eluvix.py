"""Eluvix Sovereign AI OS integration: Switchyard LLM, STT, TTS, memory tools, and health/routing probes."""

from __future__ import annotations

import io
import json
import os
import ssl
import wave
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx
import numpy as np
import soxr
from langchain.tools import ToolRuntime, tool
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    ToolCall,
    UsageMetadata,
    convert_to_openai_messages,
)
from langchain_core.messages.ai import add_ai_message_chunks
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from loguru import logger
from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame, TranscriptionFrame
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.tracing.service_decorators import traced_stt, traced_tts
from pydantic import BaseModel, Field

from watchtalk_server import protocol
from watchtalk_server.frames import AgentEventFrame
from watchtalk_server.stt import transcript as stt_transcript
from watchtalk_server.tool_settings import ELUVIX_TIERS as ELUVIX_TIERS
from watchtalk_server.tool_settings import normalize_eluvix_url
from watchtalk_server.toolkit import AgentContext, ToolUnavailableError

if TYPE_CHECKING:
    from watchtalk_server.tool_settings import ToolSettings

# MARK: - Constants

ELUVIX_AGENT_SERVICE = "eluvix-agent"
DEFAULT_ELUVIX_URL = "https://127.0.0.1:3588"
MKCERT_CA_PATH = Path.home() / ".local" / "share" / "mkcert" / "rootCA.pem"
TTS_CHUNK_BYTES = protocol.DOWNLINK_SAMPLE_RATE * 2 // 25  # 40 ms @ 24 kHz mono PCM16


def resolve_tls_verify(env: Mapping[str, str] | None, base_url: str) -> bool | str | ssl.SSLContext:
    """Resolves TLS verification, honoring WATCHTALK_ELUVIX_* and mkcert rootCA.pem for local HTTPS."""
    env = os.environ if env is None else env
    raw_verify = env.get("WATCHTALK_ELUVIX_TLS_VERIFY", "").strip().lower()
    if raw_verify in ("0", "false", "no", "off"):
        return False
    ca_cert = env.get("WATCHTALK_ELUVIX_CA_CERT", "").strip()
    if ca_cert:
        expanded = Path(os.path.expanduser(ca_cert))
        if expanded.is_file():
            return str(expanded)
    if base_url.lower().startswith("https://") and MKCERT_CA_PATH.is_file():
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(cafile=str(MKCERT_CA_PATH))
        return ctx
    return True


@dataclass(frozen=True)
class EluvixSettings:
    """Resolved Eluvix gateway connection & routing settings. Never prints or logs `api_key`."""

    base_url: str = DEFAULT_ELUVIX_URL
    api_key: str | None = field(default=None, repr=False)
    tier: str = "auto"
    memory_on: bool = True
    verify_tls: bool | str | ssl.SSLContext = field(default=True, repr=False)
    configured: bool = False

    def api_v1_url(self, path: str) -> str:
        return f"{self.base_url}/api/v1/{path.lstrip('/')}"

    def headers(self, session_id: str | None = None) -> dict[str, str]:
        headers = {"x-eluvix-origin": "client"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if session_id:
            headers["x-eluvix-session"] = session_id
        if not self.memory_on:
            headers["x-eluvix-skip-memory"] = "1"
        return headers

    def __str__(self) -> str:
        return f"EluvixSettings(base_url={self.base_url!r}, tier={self.tier!r}, configured={self.configured})"


def resolve_eluvix(
    env: Mapping[str, str] | None = None,
    tool_settings: ToolSettings | None = None,
    base_url: str | None = None,
    model: str | None = None,
    tier_override: str | None = None,
) -> EluvixSettings:
    """Resolves Eluvix settings with dashboard settings taking precedence over environment and profile defaults."""
    env_map = os.environ if env is None else env
    env_url = env_map.get("WATCHTALK_ELUVIX_URL", "").strip()
    env_key = env_map.get("WATCHTALK_ELUVIX_API_KEY", "").strip()

    ts_url = getattr(tool_settings, "eluvix_url", None) if tool_settings is not None else None
    ts_key = getattr(tool_settings, "eluvix_api_key", None) if tool_settings is not None else None
    ts_tier = getattr(tool_settings, "eluvix_tier", None) if tool_settings is not None else None
    ts_memory = getattr(tool_settings, "eluvix_memory_on", True) if tool_settings is not None else True

    raw_url = (ts_url or env_url or base_url or DEFAULT_ELUVIX_URL).strip()
    resolved_url = normalize_eluvix_url(raw_url)
    resolved_key = (ts_key or env_key or "").strip() or None
    resolved_tier = (tier_override or ts_tier or model or "auto").strip() or "auto"
    configured = bool(ts_url or ts_key or env_url or env_key or base_url)
    verify_tls = resolve_tls_verify(env_map, resolved_url)

    return EluvixSettings(
        base_url=resolved_url,
        api_key=resolved_key,
        tier=resolved_tier,
        memory_on=bool(ts_memory),
        verify_tls=verify_tls,
        configured=configured,
    )


def _extract_eluvix_headers(headers: httpx.Headers) -> dict[str, Any]:
    """Extracts content-free Switchyard routing and cost metadata from response headers."""
    meta: dict[str, Any] = {}
    str_map = (
        ("x-eluvix-upstream", "eluvix_upstream"),
        ("x-eluvix-model", "eluvix_model"),
        ("x-eluvix-tier", "eluvix_tier"),
        ("x-eluvix-trace-id", "eluvix_trace_id"),
        ("x-eluvix-cache", "eluvix_cache"),
        ("x-eluvix-budget-fallback", "eluvix_budget_fallback"),
        ("x-eluvix-output-guard", "eluvix_output_guard"),
    )
    for header_name, key in str_map:
        val = headers.get(header_name)
        if val:
            meta[key] = val
    for header_name, key in (
        ("x-eluvix-cost-usd", "cost_usd"),
        ("x-eluvix-kv-radix-hit-ratio", "kv_radix_hit_ratio"),
    ):
        raw = headers.get(header_name)
        if raw is not None:
            try:
                meta[key] = float(raw)
            except ValueError:
                pass
    return meta


# MARK: - LangChain Chat Model


class EluvixChatModel(BaseChatModel):
    """Streaming LangChain chat model routed through Eluvix `/api/v1/chat/completions`."""

    base_url: str = DEFAULT_ELUVIX_URL
    model: str = "auto"
    api_key: str | None = Field(default=None, repr=False)
    max_tokens: int = 512
    temperature: float | None = None
    reasoning: bool = False
    session_id: str | None = None
    skip_memory: bool = False
    timeout_seconds: float = 30.0
    verify_tls: Any = Field(default=True, exclude=True, repr=False)
    transport: Any = Field(default=None, exclude=True, repr=False)
    bound_tools: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    tool_choice: Any = Field(default=None, exclude=True)

    @property
    def _llm_type(self) -> str:
        return "eluvix-chat"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"base_url": self.base_url, "model": self.model}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable:
        converted = [t if isinstance(t, dict) else convert_to_openai_tool(t) for t in tools]
        return self.model_copy(update={"bound_tools": converted, "tool_choice": tool_choice})

    def _request_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "x-eluvix-origin": "client"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.session_id:
            headers["x-eluvix-session"] = self.session_id
        if self.skip_memory:
            headers["x-eluvix-skip-memory"] = "1"
        return headers

    def _endpoint(self) -> str:
        return f"{normalize_eluvix_url(self.base_url)}/api/v1/chat/completions"

    def _payload(self, messages: list[BaseMessage], *, stream: bool) -> dict[str, Any]:
        oai_messages = convert_to_openai_messages(messages)
        for msg in oai_messages:
            if msg.get("content") is None:
                msg["content"] = ""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": oai_messages,
            "max_tokens": self.max_tokens,
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if not self.reasoning and self.model != "eluvix/heavy-reasoning":
            payload["reasoning_effort"] = "none"
        if self.bound_tools:
            payload["tools"] = self.bound_tools
            if self.tool_choice is not None:
                payload["tool_choice"] = self.tool_choice
        return payload

    def _client_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"timeout": self.timeout_seconds}
        if self.transport is not None:
            kwargs["transport"] = self.transport
        else:
            kwargs["verify"] = self.verify_tls
        return kwargs

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        payload = self._payload(messages, stream=True)
        if stop:
            payload["stop"] = stop
        emitted = False
        header_meta: dict[str, Any] = {}

        async with httpx.AsyncClient(**self._client_kwargs()) as client:
            async with client.stream(
                "POST",
                self._endpoint(),
                headers=self._request_headers(),
                json=payload,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise RuntimeError(f"Eluvix gateway returned HTTP {response.status_code}")
                header_meta = _extract_eluvix_headers(response.headers)
                attached_meta = False

                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        event = json.loads(data_str)
                    except ValueError:
                        continue

                    usage_meta = _parse_usage(event.get("usage"))
                    choices = event.get("choices") or []
                    delta = choices[0].get("delta", {}) if choices else {}
                    text = delta.get("content") or ""
                    raw_tool_calls = delta.get("tool_calls") or []
                    tool_call_chunks = [
                        {
                            "index": tc.get("index", idx),
                            "id": tc.get("id"),
                            "name": (tc.get("function") or {}).get("name"),
                            "args": (tc.get("function") or {}).get("arguments"),
                        }
                        for idx, tc in enumerate(raw_tool_calls)
                    ]

                    if not text and not tool_call_chunks and usage_meta is None:
                        continue

                    chunk_kwargs: dict[str, Any] = {"content": text}
                    if tool_call_chunks:
                        chunk_kwargs["tool_call_chunks"] = tool_call_chunks
                    if usage_meta is not None:
                        chunk_kwargs["usage_metadata"] = usage_meta
                    if not attached_meta and header_meta:
                        chunk_kwargs["response_metadata"] = header_meta
                        attached_meta = True

                    gen_chunk = ChatGenerationChunk(message=AIMessageChunk(**chunk_kwargs))
                    emitted = True
                    if text and run_manager is not None:
                        await run_manager.on_llm_new_token(text, chunk=gen_chunk)
                    yield gen_chunk

        if not emitted:
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", response_metadata=header_meta)
            )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        # Delegate to _astream when streaming callbacks or consistency are desired, or execute JSON POST
        payload = self._payload(messages, stream=False)
        if stop:
            payload["stop"] = stop
        async with httpx.AsyncClient(**self._client_kwargs()) as client:
            response = await client.post(
                self._endpoint(),
                headers=self._request_headers(),
                json=payload,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"Eluvix gateway returned HTTP {response.status_code}")
        return self._chat_result_from_response(response)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        payload = self._payload(messages, stream=False)
        if stop:
            payload["stop"] = stop
        with httpx.Client(**self._client_kwargs()) as client:
            response = client.post(
                self._endpoint(),
                headers=self._request_headers(),
                json=payload,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"Eluvix gateway returned HTTP {response.status_code}")
        return self._chat_result_from_response(response)

    @staticmethod
    def _chat_result_from_response(response: httpx.Response) -> ChatResult:
        data = response.json()
        header_meta = _extract_eluvix_headers(response.headers)
        choices = data.get("choices") or []
        message_data = choices[0].get("message", {}) if choices else {}
        content = message_data.get("content") or ""
        tool_calls: list[ToolCall] = []
        for idx, tc in enumerate(message_data.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except ValueError:
                parsed_args = {}
            tool_calls.append(
                ToolCall(
                    name=fn.get("name") or "",
                    args=parsed_args if isinstance(parsed_args, dict) else {},
                    id=tc.get("id") or f"call_{idx}",
                )
            )
        usage_meta = _parse_usage(data.get("usage"))
        ai = AIMessage(
            content=content,
            tool_calls=tool_calls,
            usage_metadata=usage_meta,
            response_metadata=header_meta,
        )
        return ChatResult(generations=[ChatGeneration(message=ai)])


def _parse_usage(raw: Any) -> UsageMetadata | None:
    if not isinstance(raw, dict):
        return None
    prompt = raw.get("prompt_tokens")
    completion = raw.get("completion_tokens")
    total = raw.get("total_tokens")
    if not isinstance(prompt, int) and not isinstance(completion, int):
        return None
    inp = int(prompt or 0)
    out = int(completion or 0)
    return UsageMetadata(
        input_tokens=inp,
        output_tokens=out,
        total_tokens=int(total) if isinstance(total, int) else inp + out,
    )


# Helper re-export so tests can merge streamed chunks identically to LangChain's runtime
def merge_chunks(chunks: list[AIMessageChunk]) -> AIMessageChunk:
    return add_ai_message_chunks(*chunks)


# MARK: - Sovereign STT & TTS Services


def _pcm16_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def decode_tts_audio(raw_bytes: bytes, target_rate: int = protocol.DOWNLINK_SAMPLE_RATE) -> bytes:
    """Decodes WAV or raw PCM16 bytes from `/api/v1/audio/speech` into mono `target_rate` PCM16LE."""
    if not raw_bytes:
        return b""
    if raw_bytes[:4] == b"RIFF":
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if sampwidth != 2 or not frames:
            return b""
        samples = np.frombuffer(frames, dtype="<i2")
        if channels > 1:
            usable = len(samples) - (len(samples) % channels)
            samples = samples[:usable].reshape(-1, channels).mean(axis=1).astype("<i2")
        if framerate != target_rate and len(samples) > 0:
            resampled = soxr.resample(samples.astype(np.float32) / 32768.0, framerate, target_rate)
            samples = np.clip(np.round(resampled * 32768.0), -32768, 32767).astype("<i2")
        return samples.tobytes()
    usable = len(raw_bytes) - (len(raw_bytes) % 2)
    return raw_bytes[:usable]


@dataclass
class EluvixSTTSettings(STTSettings):
    no_speech_prob: float | None = 0.6
    temperature: float = 0.0


class EluvixSTTService(SegmentedSTTService):
    """Speech-to-text service routing segments through Eluvix `/api/v1/audio/transcriptions`."""

    Settings = EluvixSTTSettings
    _settings: EluvixSTTSettings

    def __init__(
        self,
        *,
        base_url: str | None = None,
        tool_settings: ToolSettings | None = None,
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        settings: EluvixSTTSettings | None = None,
        **kwargs: Any,
    ):
        merged = EluvixSTTSettings(model="auto", language=Language.EN)
        if settings is not None:
            merged.apply_update(settings)
        super().__init__(settings=merged, **kwargs)
        self._eluvix = resolve_eluvix(env=env, tool_settings=tool_settings, base_url=base_url)
        self._transport = transport

    @traced_stt
    async def _handle_transcription(self, transcript: str, is_final: bool, language: Language | None = None):
        pass

    async def run_stt(self, audio: bytes) -> AsyncIterator[Frame]:
        sample_rate = self.sample_rate or protocol.UPLINK_SAMPLE_RATE
        wav_bytes = _pcm16_to_wav(audio, sample_rate)
        lang_val = self._settings.language
        lang_code = lang_val.value if isinstance(lang_val, Language) else (str(lang_val) if lang_val else "en")
        lang_short = lang_code.split("-")[0].lower()

        data = {
            "model": str(self._settings.model or "auto"),
            "language": lang_short,
            "response_format": "verbose_json",
            "temperature": str(self._settings.temperature),
        }

        client_kwargs: dict[str, Any] = {"timeout": 30.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        else:
            client_kwargs["verify"] = self._eluvix.verify_tls

        try:
            await self.start_processing_metrics()
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.post(
                    self._eluvix.api_v1_url("audio/transcriptions"),
                    headers=self._eluvix.headers(),
                    files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                    data=data,
                )
            await self.stop_processing_metrics()
            if response.status_code >= 400:
                yield ErrorFrame(error=f"Eluvix STT error (HTTP {response.status_code})")
                return

            payload = response.json()
            segments = payload.get("segments")
            if isinstance(segments, list) and segments:
                result = stt_transcript(segments, self._settings.no_speech_prob)
                if result.text is None:
                    await self.push_frame(AgentEventFrame(result.event))
                    return
                text = result.text.strip()
            else:
                text = str(payload.get("text") or "").strip()
                if not text:
                    await self.push_frame(AgentEventFrame("stt_empty:blank:0.00"))
                    return

            await self._handle_transcription(text, True, lang_val if isinstance(lang_val, Language) else None)
            yield TranscriptionFrame(
                text,
                self._user_id,
                time_now_iso8601(),
                lang_val if isinstance(lang_val, Language) else None,
            )
        except Exception as e:  # noqa: BLE001
            yield ErrorFrame(error=f"Eluvix STT error ({type(e).__name__})")


@dataclass
class EluvixTTSSettings(TTSSettings):
    speed: float | None = None
    response_format: str = "wav"


class EluvixTTSService(TTSService):
    """Text-to-speech service routing synthesis through Eluvix `/api/v1/audio/speech`."""

    Settings = EluvixTTSSettings
    _settings: EluvixTTSSettings

    def __init__(
        self,
        *,
        base_url: str | None = None,
        tool_settings: ToolSettings | None = None,
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sample_rate: int | None = None,
        settings: EluvixTTSSettings | None = None,
        **kwargs: Any,
    ):
        merged = EluvixTTSSettings(model="kokoro", voice="af_heart", language=Language.EN)
        if settings is not None:
            merged.apply_update(settings)
        super().__init__(
            sample_rate=sample_rate or protocol.DOWNLINK_SAMPLE_RATE,
            push_start_frame=True,
            push_stop_frames=True,
            settings=merged,
            **kwargs,
        )
        self._eluvix = resolve_eluvix(env=env, tool_settings=tool_settings, base_url=base_url)
        self._transport = transport

    def can_generate_metrics(self) -> bool:
        return True

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[Frame]:
        body: dict[str, Any] = {
            "model": str(self._settings.model or "kokoro"),
            "input": text,
            "voice": str(self._settings.voice or "af_heart"),
            "response_format": self._settings.response_format,
        }
        if self._settings.speed is not None:
            body["speed"] = self._settings.speed

        client_kwargs: dict[str, Any] = {"timeout": 30.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        else:
            client_kwargs["verify"] = self._eluvix.verify_tls

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.post(
                    self._eluvix.api_v1_url("audio/speech"),
                    headers={**self._eluvix.headers(), "Content-Type": "application/json"},
                    json=body,
                )
            if response.status_code >= 400:
                yield ErrorFrame(error=f"Eluvix TTS error (HTTP {response.status_code})")
                return

            pcm = decode_tts_audio(response.content, target_rate=self.sample_rate or protocol.DOWNLINK_SAMPLE_RATE)
            if not pcm:
                return

            await self.start_tts_usage_metrics(text)
            await self.stop_ttfb_metrics()
            rate = self.sample_rate or protocol.DOWNLINK_SAMPLE_RATE
            for start in range(0, len(pcm), TTS_CHUNK_BYTES):
                yield TTSAudioRawFrame(
                    pcm[start : start + TTS_CHUNK_BYTES],
                    rate,
                    1,
                    context_id=context_id,
                )
        except Exception as e:  # noqa: BLE001
            yield ErrorFrame(error=f"Eluvix TTS error ({type(e).__name__})")


# MARK: - Sovereign Memory Sync & Status Probe


def _async_client(eluvix: EluvixSettings, timeout: float, transport: Any = None) -> httpx.AsyncClient:
    if transport is not None:
        return httpx.AsyncClient(timeout=timeout, transport=transport)
    return httpx.AsyncClient(timeout=timeout, verify=eluvix.verify_tls)


async def sync_thread_summary_to_eluvix(
    eluvix: EluvixSettings,
    thread_id: int,
    origin: str,
    title: str,
    summary: str,
    transport: Any = None,
) -> bool:
    """Pushes a quiet conversation thread summary into Eluvix's T5-gated sovereign memory."""
    if not eluvix.configured or not eluvix.memory_on:
        return False
    payload = {
        "content": f"[{title}] {summary}",
        "level": "L1",
        "uri": f"watchtalk://thread/{thread_id}",
        "metadata": {
            "source": "watchtalk",
            "origin": origin,
            "thread_id": thread_id,
            "title": title,
        },
    }
    try:
        async with _async_client(eluvix, timeout=5.0, transport=transport) as client:
            response = await client.post(
                eluvix.api_v1_url("memory"),
                headers={**eluvix.headers(), "Content-Type": "application/json"},
                json=payload,
            )
        if response.status_code >= 400:
            logger.warning(f"Eluvix memory sync returned HTTP {response.status_code}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Eluvix memory sync failed ({type(e).__name__})")
        return False


async def probe_eluvix_status(eluvix: EluvixSettings, transport: Any = None) -> dict[str, Any]:
    """Probes Eluvix `/models`, `/route-explain`, and `/memory` without invoking any model."""
    status: dict[str, Any] = {
        "configured": eluvix.configured,
        "reachable": False,
        "url": eluvix.base_url,
        "tier": eluvix.tier,
        "memory_on": eluvix.memory_on,
        "model_count": 0,
        "chosen_upstream": None,
        "chosen_model": None,
        "local_zero_cost": None,
        "memory_provider": None,
        "error": None,
    }
    try:
        async with _async_client(eluvix, timeout=4.0, transport=transport) as client:
            models_resp = await client.get(eluvix.api_v1_url("models"), headers=eluvix.headers())
            if models_resp.status_code in (401, 403):
                status["error"] = f"Rejected (HTTP {models_resp.status_code})"
                return status
            if models_resp.status_code >= 400:
                status["error"] = f"Gateway error (HTTP {models_resp.status_code})"
                return status

            status["reachable"] = True
            models_json = models_resp.json()
            data_list = models_json.get("data") if isinstance(models_json, dict) else None
            if isinstance(data_list, list):
                status["model_count"] = len(data_list)

            explain_resp = await client.post(
                eluvix.api_v1_url("route-explain"),
                headers={**eluvix.headers(), "Content-Type": "application/json"},
                json={
                    "model": eluvix.tier,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )
            if explain_resp.status_code == 200:
                exp = explain_resp.json()
                status["chosen_upstream"] = exp.get("chosenUpstreamId") or exp.get("upstreamId")
                status["chosen_model"] = exp.get("chosenModel") or exp.get("model")
                est_cost = exp.get("estimatedCostPer1kTokens")
                if isinstance(est_cost, (int, float)):
                    status["local_zero_cost"] = est_cost <= 0
                elif isinstance(exp.get("local"), bool):
                    status["local_zero_cost"] = exp["local"]

            mem_resp = await client.get(
                eluvix.api_v1_url("memory"),
                headers=eluvix.headers(),
                params={"limit": "1"},
            )
            if mem_resp.status_code == 200:
                mem = mem_resp.json()
                status["memory_provider"] = mem.get("provider")
    except httpx.HTTPError as e:
        status["error"] = f"Unreachable ({type(e).__name__})"
    except Exception as e:  # noqa: BLE001
        status["error"] = f"Probe failed ({type(e).__name__})"
    return status


# MARK: - Sovereign Agent Tools


class RememberFactArgs(BaseModel):
    fact: str = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="The fact, preference, or decision to store in long-term sovereign memory.",
    )
    category: Literal["preference", "note", "decision"] = Field(
        "note",
        description="Memory category: 'preference', 'note', or 'decision'.",
    )


class RecallMemoryArgs(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        max_length=400,
        description="Topic or keywords to search in long-term sovereign memory.",
    )
    limit: int = Field(
        5,
        ge=1,
        le=15,
        description="Maximum number of memory entries to retrieve.",
    )


class AskEluvixArgs(BaseModel):
    question: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="The complex coding, math, or deep reasoning question to escalate to Eluvix Switchyard.",
    )
    tier: Literal[
        "eluvix/heavy-reasoning",
        "eluvix/code-specialist",
        "eluvix/frontier-verified",
    ] = Field(
        "eluvix/heavy-reasoning",
        description="Switchyard virtual tier: 'eluvix/heavy-reasoning', 'eluvix/code-specialist', or 'eluvix/frontier-verified'.",
    )


class EluvixStatusArgs(BaseModel):
    aspect: Literal["summary", "routing", "spend"] = Field(
        "summary",
        description="Which part of Eluvix status to check: 'summary', 'routing', or 'spend'.",
    )


def _runtime_eluvix(runtime: ToolRuntime[AgentContext]) -> EluvixSettings:
    ctx_settings = getattr(runtime.context, "settings", None) if runtime.context is not None else None
    return resolve_eluvix(os.environ, ctx_settings)


def _tool_transport(runtime: ToolRuntime[AgentContext]) -> Any:
    memory = getattr(runtime.context, "memory", None) if runtime.context is not None else None
    if isinstance(memory, dict):
        return memory.get("eluvix_transport")
    return None


@tool(args_schema=RememberFactArgs)
async def remember_fact(
    fact: str,
    category: Literal["preference", "note", "decision"] = "note",
    *,
    runtime: ToolRuntime[AgentContext],
) -> str:
    """Saves a user preference, note, or decision into Eluvix's T5-gated sovereign memory."""
    eluvix = _runtime_eluvix(runtime)
    transport = _tool_transport(runtime)
    level = "L2" if category == "preference" else "L1"
    try:
        async with _async_client(eluvix, timeout=8.0, transport=transport) as client:
            response = await client.post(
                eluvix.api_v1_url("memory"),
                headers={**eluvix.headers(), "Content-Type": "application/json"},
                json={
                    "content": fact,
                    "level": level,
                    "metadata": {"source": "watchtalk", "category": category},
                },
            )
    except httpx.HTTPError as e:
        raise ToolUnavailableError(f"Eluvix memory is unreachable ({type(e).__name__}).") from None
    if response.status_code in (401, 403):
        raise ToolUnavailableError("Eluvix rejected the API key.")
    if response.status_code >= 400:
        raise ToolUnavailableError(f"Eluvix memory returned HTTP {response.status_code}.")
    return f"Saved to sovereign memory ({category})."


@tool(args_schema=RecallMemoryArgs)
async def recall_memory(
    query: str,
    limit: int = 5,
    *,
    runtime: ToolRuntime[AgentContext],
) -> str:
    """Searches Eluvix sovereign memory for stored facts, preferences, or past conversations."""
    eluvix = _runtime_eluvix(runtime)
    transport = _tool_transport(runtime)
    try:
        async with _async_client(eluvix, timeout=8.0, transport=transport) as client:
            response = await client.get(
                eluvix.api_v1_url("memory"),
                headers=eluvix.headers(),
                params={"q": query, "limit": str(limit)},
            )
    except httpx.HTTPError as e:
        raise ToolUnavailableError(f"Eluvix memory is unreachable ({type(e).__name__}).") from None
    if response.status_code in (401, 403):
        raise ToolUnavailableError("Eluvix rejected the API key.")
    if response.status_code >= 400:
        raise ToolUnavailableError(f"Eluvix memory returned HTTP {response.status_code}.")

    data = response.json()
    recall = data.get("recall")
    if isinstance(recall, dict):
        if isinstance(recall.get("text"), str) and recall["text"].strip():
            return recall["text"].strip()
        recall_items = recall.get("items")
        if isinstance(recall_items, list) and recall_items:
            lines = [str(item.get("content", item)).strip() for item in recall_items[:limit]]
            return "\n".join(f"- {line}" for line in lines if line) or "No matching memories stored."
    items = data.get("items")
    if isinstance(items, list) and items:
        lines = [str(item.get("content", "")).strip() for item in items[:limit]]
        joined = "\n".join(f"- {line}" for line in lines if line)
        if joined:
            return joined
    return "No matching memories stored."


@tool(args_schema=AskEluvixArgs)
async def ask_eluvix(
    question: str,
    tier: Literal[
        "eluvix/heavy-reasoning",
        "eluvix/code-specialist",
        "eluvix/frontier-verified",
    ] = "eluvix/heavy-reasoning",
    *,
    runtime: ToolRuntime[AgentContext],
) -> str:
    """Escalates a complex question to an Eluvix Switchyard specialist tier."""
    eluvix = _runtime_eluvix(runtime)
    transport = _tool_transport(runtime)
    try:
        async with _async_client(eluvix, timeout=20.0, transport=transport) as client:
            response = await client.post(
                eluvix.api_v1_url("chat/completions"),
                headers={**eluvix.headers(), "Content-Type": "application/json"},
                json={
                    "model": tier,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Answer concisely and accurately for a voice assistant.",
                        },
                        {"role": "user", "content": question},
                    ],
                    "max_tokens": 600,
                    "stream": False,
                },
            )
    except httpx.HTTPError as e:
        raise ToolUnavailableError(f"Eluvix Switchyard is unreachable ({type(e).__name__}).") from None
    if response.status_code in (401, 403):
        raise ToolUnavailableError("Eluvix rejected the API key.")
    if response.status_code >= 400:
        raise ToolUnavailableError(f"Eluvix Switchyard returned HTTP {response.status_code}.")

    data = response.json()
    choices = data.get("choices") or []
    answer = ""
    if choices:
        answer = str((choices[0].get("message") or {}).get("content") or "").strip()
    if not answer:
        raise ToolUnavailableError("Eluvix returned an empty answer.")
    model_used = response.headers.get("x-eluvix-model") or tier
    return f"({model_used}) {answer}"


@tool(args_schema=EluvixStatusArgs)
async def eluvix_status(
    aspect: Literal["summary", "routing", "spend"] = "summary",
    *,
    runtime: ToolRuntime[AgentContext],
) -> str:
    """Checks Eluvix gateway health, available models, and current Switchyard routing."""
    eluvix = _runtime_eluvix(runtime)
    transport = _tool_transport(runtime)
    status = await probe_eluvix_status(eluvix, transport=transport)
    if not status["reachable"]:
        raise ToolUnavailableError(status.get("error") or "Eluvix gateway is unreachable.")

    parts = [f"Eluvix is live with {status['model_count']} models"]
    if status.get("chosen_upstream"):
        cost_label = "at zero cost locally" if status.get("local_zero_cost") else "via cloud"
        model_label = status.get("chosen_model") or status["chosen_upstream"]
        parts.append(f"routing {eluvix.tier} to {model_label} ({cost_label})")
    if aspect in ("summary", "spend") and status.get("memory_provider"):
        parts.append(f"memory provider is {status['memory_provider']}")
    return ", ".join(parts) + "."


TOOLS = (remember_fact, recall_memory, ask_eluvix, eluvix_status)
HINTS = {
    "remember_fact": "Call remember_fact when the user asks you to remember a preference, note, or decision.",
    "recall_memory": "Call recall_memory when the user asks what you remember about a past topic or preference.",
    "ask_eluvix": "Call ask_eluvix to escalate deep reasoning or coding questions to an Eluvix Switchyard specialist tier.",
    "eluvix_status": "Call eluvix_status when the user asks about Eluvix gateway health, local routing, or models.",
}
CUES = {
    "remember_fact": "Saving.",
    "recall_memory": "Checking.",
    "ask_eluvix": "Checking.",
    "eluvix_status": "Checking.",
}
REPLY_HINTS = {
    "remember_fact": "\n(Confirm briefly in one short sentence.)",
    "recall_memory": "\n(Summarize what was remembered in two short sentences.)",
    "ask_eluvix": "\n(Answer directly in two short spoken sentences.)",
    "eluvix_status": "\n(Give the status concisely in one or two short sentences.)",
}
READ_ONLY = {"recall_memory", "ask_eluvix", "eluvix_status"}
