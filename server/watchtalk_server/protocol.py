"""WatchTalk wire protocol v1 (SPEC section 6): constants, message builders, parsing.

Pure functions only. No I/O, no Pipecat imports, so the rules can be unit
tested in isolation.
"""

import re
import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

# MARK: - Constants

PROTOCOL_VERSION = 1

UPLINK_FORMAT = {"encoding": "pcm_s16le", "sample_rate": 16000, "channels": 1}
DOWNLINK_FORMAT = {"encoding": "pcm_s16le", "sample_rate": 24000, "channels": 1}

UPLINK_SAMPLE_RATE = UPLINK_FORMAT["sample_rate"]
DOWNLINK_SAMPLE_RATE = DOWNLINK_FORMAT["sample_rate"]

# Section 5.6: Opus, one 20 ms packet per binary message, when both sides
# offer it. PCM (above) is the default and always supported.
PCM = "pcm_s16le"
OPUS = "opus"
OPUS_UPLINK_FORMAT = {"encoding": OPUS, "sample_rate": UPLINK_SAMPLE_RATE, "channels": 1, "frame_duration_ms": 20}
OPUS_DOWNLINK_FORMAT = {"encoding": OPUS, "sample_rate": DOWNLINK_SAMPLE_RATE, "channels": 1, "frame_duration_ms": 20}
OPUS_DOWNLINK_BIT_RATE = 32000
SUPPORTED_CODECS = (OPUS, PCM)
MAX_OFFERED_CODECS = 8

# 20 ms of uplink audio: 320 samples, 640 bytes.
UPLINK_FRAME_SECONDS = 0.02
UPLINK_FRAME_BYTES = 640

# Section 6.3 size limits.
MAX_UPLINK_BINARY = 3200
MAX_DOWNLINK_BINARY = 4800
MAX_TEXT_BYTES = 16384

START_TIMEOUT_SECONDS = 5.0
READY_TIMEOUT_SECONDS = 10.0
# Section 6.4: an uplink gap longer than this counts as silence.
UPLINK_GAP_SECONDS = 0.2
# Section 6.11: longest resume token and session ID the server reads.
MAX_RESUME_FIELD_LENGTH = 128

# Section 6.5: longest voice id the server reads from a client.
MAX_VOICE_ID_LENGTH = 64
# Section 6.5: longest `options.call_id` (a VoIP push's call id, section 6.13).
MAX_CALL_ID_LENGTH = 64
# Section 6.5: longest `options.voicemail_id` (a voicemail being called back about, section 6.14).
MAX_VOICEMAIL_ID_LENGTH = 64
# Optional Eluvix Switchyard tier override in `options.tier`.
MAX_TIER_LENGTH = 64

CLIENT_TYPES = {"session.start", "session.end", "voice.set"}
CLIENT_END_REASONS = {"user_hangup", "client_error"}


# MARK: - Close codes


class CloseCode(IntEnum):
    """WebSocket close codes from section 6.10."""

    NORMAL = 1000
    GOING_AWAY = 1001
    PROTOCOL_ERROR = 1002
    MESSAGE_TOO_BIG = 1009
    INTERNAL_ERROR = 1011
    UNSUPPORTED_PROTOCOL_VERSION = 4001
    UNSUPPORTED_AUDIO_FORMAT = 4002
    START_TIMEOUT = 4008


# MARK: - Error codes


@dataclass(frozen=True)
class ErrorSpec:
    """One row of the section 6.5 error table."""

    fatal: bool
    close_code: CloseCode | None
    message: str


ERRORS: dict[str, ErrorSpec] = {
    "invalid_message": ErrorSpec(False, None, "The message was not understood."),
    "unexpected_message": ErrorSpec(False, None, "The message was not expected now."),
    "session_not_started": ErrorSpec(
        True, CloseCode.PROTOCOL_ERROR, "The session was not started."
    ),
    "unsupported_protocol_version": ErrorSpec(
        True, CloseCode.UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version."
    ),
    "unsupported_audio_format": ErrorSpec(
        True, CloseCode.UNSUPPORTED_AUDIO_FORMAT, "Unsupported audio format."
    ),
    "start_timeout": ErrorSpec(True, CloseCode.START_TIMEOUT, "The session was not started in time."),
    "provider_unavailable": ErrorSpec(
        True, CloseCode.INTERNAL_ERROR, "The agent is unavailable."
    ),
    "provider_error": ErrorSpec(True, CloseCode.INTERNAL_ERROR, "The agent stopped responding."),
    "internal_error": ErrorSpec(True, CloseCode.INTERNAL_ERROR, "The server hit an error."),
}


class ProtocolError(Exception):
    """A client message violated the protocol; `code` is a section 6.5 error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
        self.spec = ERRORS[code]


# MARK: - Server -> client builders


def encode(message: dict[str, Any]) -> str:
    """Serializes a control message as compact JSON."""
    return json.dumps(message, separators=(",", ":"))


def _message(type_: str, **fields: Any) -> dict[str, Any]:
    return {"type": type_, "protocol_version": PROTOCOL_VERSION, **fields}


def audio_formats(codec: str) -> dict[str, Any]:
    """The `audio` object for the codec in effect (sections 5.3, 5.4, 5.6)."""
    if codec == OPUS:
        return {"uplink": dict(OPUS_UPLINK_FORMAT), "downlink": dict(OPUS_DOWNLINK_FORMAT)}
    return {"uplink": dict(UPLINK_FORMAT), "downlink": dict(DOWNLINK_FORMAT)}


@dataclass(frozen=True)
class VoiceState:
    """The `session.ready` voice fields (section 6.5): offered voices as `(id, name)`, the voice in use."""

    voices: list[tuple[str, str]]
    current: str
    changes_in_call: bool


def session_ready(
    session_id: str,
    transcripts: bool,
    resume_token: str,
    resumed: bool = False,
    codec: str = PCM,
    voice: VoiceState | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if voice is not None:
        fields = {
            "voices": [{"id": id_, "name": name} for id_, name in voice.voices],
            "voice": voice.current,
            "voice_changes_in_call": voice.changes_in_call,
        }
    return _message(
        "session.ready",
        session_id=session_id,
        audio=audio_formats(codec),
        transcripts=transcripts,
        resume_token=resume_token,
        resumed=resumed,
        **fields,
    )


def speaking_started() -> dict[str, Any]:
    return _message("agent.speaking.started")


def speaking_stopped(reason: str) -> dict[str, Any]:
    assert reason in ("completed", "interrupted")
    return _message("agent.speaking.stopped", reason=reason)


def playback_clear() -> dict[str, Any]:
    return _message("playback.clear")


def transcript(role: str, text: str, final: bool) -> dict[str, Any]:
    assert role in ("user", "agent")
    return _message("transcript", role=role, text=text, final=final)


def agent_route(upstream: str, model: str, tier: str, local: bool, cost_usd: float) -> dict[str, Any]:
    return _message(
        "agent.route",
        upstream=upstream,
        model=model,
        tier=tier,
        local=local,
        cost_usd=round(cost_usd, 6),
    )


def session_end(reason: str) -> dict[str, Any]:
    assert reason in ("client_requested", "agent_ended", "max_duration", "server_shutdown", "error")
    return _message("session.end", reason=reason)


def error(code: str) -> dict[str, Any]:
    spec = ERRORS[code]
    return _message("error", code=code, message=spec.message, fatal=spec.fatal)


# MARK: - Client -> server parsing


@dataclass(frozen=True)
class ResumeRequest:
    """The optional `resume` field of `session.start` (section 6.11)."""

    session_id: str
    token: str


@dataclass
class StartRequest:
    """A validated `session.start`."""

    client: dict[str, str] = field(default_factory=dict)
    transcripts: bool = False
    resume: ResumeRequest | None = None
    # `options.audio_codecs`, in the client's order of preference (section 5.6).
    codecs: list[str] = field(default_factory=list)
    # `options.voice`: an id from an earlier `session.ready`, or None.
    voice: str | None = None
    # `options.call_id`: the VoIP push this session answers (section 6.13), or None.
    call_id: str | None = None
    # `options.voicemail_id`: the voicemail this session calls back about (section 6.14), or None.
    voicemail_id: str | None = None
    # `options.acknowledged`: the Watch already played the acknowledgment it keeps (section 6.12).
    acknowledged: bool = False
    # `options.opening_played`: the Watch played the ring's or call back's prepared first line (section 6.17).
    opening_played: bool = False
    # `options.tier`: optional Eluvix Switchyard virtual tier override.
    tier: str | None = None


def text_too_large(text: str) -> bool:
    return len(text.encode("utf-8")) > MAX_TEXT_BYTES


def valid_audio_frame(data: bytes, limit: int, codec: str = PCM) -> bool:
    """Section 6.4: non-empty, within the limit, and for PCM a whole number of 16-bit samples."""
    return 0 < len(data) <= limit and (codec == OPUS or len(data) % 2 == 0)


def choose_codec(offered: list[str], preference: list[str]) -> str:
    """The first codec in the server's `preference` that the client offered; PCM otherwise."""
    return next((c for c in preference if c in offered or c == PCM), PCM)


def decode_object(text: str) -> dict[str, Any] | None:
    """Returns the JSON object in `text`, or None if it is not one."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def message_type(message: dict[str, Any] | None) -> str | None:
    if message is None:
        return None
    value = message.get("type")
    return value if isinstance(value, str) else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_start(message: dict[str, Any]) -> StartRequest:
    """Validates a `session.start` (type already checked). Raises ProtocolError."""
    if "protocol_version" not in message:
        raise ProtocolError("invalid_message")
    if message["protocol_version"] != PROTOCOL_VERSION or not _is_int(message["protocol_version"]):
        raise ProtocolError("unsupported_protocol_version")

    audio = message.get("audio")
    if (
        not isinstance(audio, dict)
        or audio.get("uplink") != UPLINK_FORMAT
        or audio.get("downlink") != DOWNLINK_FORMAT
    ):
        raise ProtocolError("unsupported_audio_format")

    client = message.get("client")
    if not isinstance(client, dict):
        raise ProtocolError("invalid_message")

    options = message.get("options", {})
    if not isinstance(options, dict):
        raise ProtocolError("invalid_message")
    transcripts = options.get("transcripts", False)
    if not isinstance(transcripts, bool):
        raise ProtocolError("invalid_message")
    codecs = options.get("audio_codecs", [])
    if (
        not isinstance(codecs, list)
        or len(codecs) > MAX_OFFERED_CODECS
        or not all(isinstance(c, str) and 0 < len(c) <= 32 for c in codecs)
    ):
        raise ProtocolError("invalid_message")
    voice = options.get("voice")
    if voice is not None and not _voice_id(voice):
        raise ProtocolError("invalid_message")
    call_id = options.get("call_id")
    if call_id is not None and not (isinstance(call_id, str) and 0 < len(call_id) <= MAX_CALL_ID_LENGTH):
        raise ProtocolError("invalid_message")
    voicemail_id = options.get("voicemail_id")
    if voicemail_id is not None and not (
        isinstance(voicemail_id, str) and 0 < len(voicemail_id) <= MAX_VOICEMAIL_ID_LENGTH
    ):
        raise ProtocolError("invalid_message")
    acknowledged = options.get("acknowledged", False)
    opening_played = options.get("opening_played", False)
    if not isinstance(acknowledged, bool) or not isinstance(opening_played, bool):
        raise ProtocolError("invalid_message")
    tier = options.get("tier")
    if tier is not None and not (isinstance(tier, str) and 0 < len(tier) <= MAX_TIER_LENGTH):
        raise ProtocolError("invalid_message")

    # Client info is informational: keep short string values only.
    info = {
        key: value[:64]
        for key in ("app", "app_version", "platform", "os_version", "device_model")
        if isinstance(value := client.get(key), str)
    }
    return StartRequest(
        client=info,
        transcripts=transcripts,
        resume=_parse_resume(message),
        codecs=list(codecs),
        voice=voice,
        call_id=call_id,
        voicemail_id=voicemail_id,
        acknowledged=acknowledged,
        opening_played=opening_played,
        tier=tier,
    )


def _voice_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_VOICE_ID_LENGTH


def _parse_resume(message: dict[str, Any]) -> ResumeRequest | None:
    if "resume" not in message:
        return None
    resume = message["resume"]
    if not isinstance(resume, dict):
        raise ProtocolError("invalid_message")
    session_id, token = resume.get("session_id"), resume.get("token")
    if not all(
        isinstance(value, str) and 0 < len(value) <= MAX_RESUME_FIELD_LENGTH
        for value in (session_id, token)
    ):
        raise ProtocolError("invalid_message")
    return ResumeRequest(session_id=session_id, token=token)  # type: ignore[arg-type]


def check_envelope(message: dict[str, Any] | None) -> str:
    """Checks a post-start message's envelope and returns its type.

    Raises ProtocolError("invalid_message") for a non-object, a missing type,
    or a missing or mismatched `protocol_version`. Unknown types are returned
    unchanged so the caller can ignore them (section 6.9) before the version
    check applies.
    """
    type_ = message_type(message)
    if type_ is None:
        raise ProtocolError("invalid_message")
    if type_ not in CLIENT_TYPES:
        return type_
    version = message.get("protocol_version")  # type: ignore[union-attr]
    if not _is_int(version) or version != PROTOCOL_VERSION:
        raise ProtocolError("invalid_message")
    return type_


def parse_end_reason(message: dict[str, Any]) -> str:
    reason = message.get("reason")
    if reason not in CLIENT_END_REASONS:
        raise ProtocolError("invalid_message")
    return reason


def parse_voice_set(message: dict[str, Any]) -> tuple[str, bool]:
    """A `voice.set`: the voice id and whether to speak a preview (section 6.5)."""
    voice, preview = message.get("voice"), message.get("preview", False)
    if not _voice_id(voice) or not isinstance(preview, bool):
        raise ProtocolError("invalid_message")
    return voice, preview


MAX_CLIENT_STATS = 48
MAX_CLIENT_STAT_TEXT = 64
_STAT_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def parse_client_stats(message: dict[str, Any]) -> dict[str, Any] | None:
    """The Watch's optional content-free call counters in `session.end` (sections 6.5, 8.4).

    Kept only if every entry is a short snake_case key with a number,
    boolean, or short string; anything else drops the whole field, never the
    message.
    """
    stats = message.get("stats")
    if not isinstance(stats, dict) or not stats or len(stats) > MAX_CLIENT_STATS:
        return None
    for key, value in stats.items():
        if not isinstance(key, str) or not _STAT_KEY.match(key):
            return None
        if isinstance(value, str):
            if len(value) > MAX_CLIENT_STAT_TEXT:
                return None
        elif not isinstance(value, (bool, int, float)):
            return None
    return stats
