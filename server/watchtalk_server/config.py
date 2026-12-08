"""Server settings from the environment and provider profiles from `profiles/` (SPEC section 8)."""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from watchtalk_server.push import ApnsSettings

SERVER_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = SERVER_ROOT / "profiles"

KINDS = ("pipeline", "fake")
MIN_TOKEN_LENGTH = 32
DEFAULT_AUTH_FAILURE_LIMIT = 5
DEFAULT_AUTH_FAILURE_WINDOW_SECONDS = 60
# Section 6.11: how long a dropped session waits for its client to resume it.
DEFAULT_RESUME_WINDOW_SECONDS = 30
# Section 5.6: codecs the server uses when a client offers them, best first.
DEFAULT_AUDIO_CODECS = "opus,pcm_s16le"
# Section 8.3: limits on a profile's offered voices, so `session.ready` stays small.
MAX_VOICES = 40
MAX_VOICE_FIELD_LENGTH = 64
# Section 8.5: the `[llm]` service that runs the agent, and its limits.
AGENT_SERVICE = "ollama-agent"
ELUVIX_AGENT_SERVICE = "eluvix-agent"
AGENT_SERVICES = (AGENT_SERVICE, ELUVIX_AGENT_SERVICE)
DEFAULT_TOOL_TIMEOUT_SECONDS = 10
MAX_TOOL_TIMEOUT_SECONDS = 60
DEFAULT_MAX_MODEL_CALLS = 4
MAX_MODEL_CALLS = 10
# a turn with no answer text this long after it started speaks a short
# line; 0 turns it off. Turns without a tool had text by 1.21 s at most.
DEFAULT_TOOL_CUE_AFTER_MS = 1500
MAX_TOOL_CUE_AFTER_MS = 10_000
# Section 8.6: the MLflow experiment agent turns are traced to.
DEFAULT_MLFLOW_EXPERIMENT = "watchtalk"
# the MLflow experiment that holds one run per session.
DEFAULT_MLFLOW_SESSIONS_EXPERIMENT = "watchtalk-sessions"
# Section 8.7: the settings page's store, next to `.env` (git-ignored).
SETTINGS_FILE = SERVER_ROOT / "settings.local.json"
DEFAULT_TENANTS_DIR = Path.home() / ".local" / "state" / "watchtalk" / "tenants"


class ConfigError(Exception):
    """Configuration that the server cannot start with. Messages never contain secrets."""


# MARK: - Voice


@dataclass(frozen=True)
class Voice:
    """One offered voice: an opaque `id` the TTS backend understands and a display `name`."""

    id: str
    name: str


# MARK: - Profile


@dataclass
class Profile:
    """One provider profile, `profiles/<name>.toml`."""

    name: str
    kind: str
    system_prompt: str
    greeting: bool = False
    # speaks the settings page's acknowledgment as soon as a call connects.
    acknowledgment: bool = False
    max_duration_seconds: int = 1800
    allow_transcripts: bool = False
    sections: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Section 8.3: voices the client may choose from, and the one used when
    # it names none or one not offered. Empty: the backend's own voice.
    voices: list[Voice] = field(default_factory=list)
    default_voice: str | None = None

    @property
    def voice_changes_in_call(self) -> bool:
        return bool(self.voices)

    def offers_voice(self, voice_id: str | None) -> bool:
        return any(v.id == voice_id for v in self.voices)

    def choose_voice(self, requested: str | None) -> str | None:
        """The requested voice if offered, else the default (`None` without a voice list)."""
        return requested if self.offers_voice(requested) else self.default_voice

    def section(self, name: str) -> dict[str, Any]:
        return self.sections.get(name, {})


def load_profile(name: str, profiles_dir: Path = PROFILES_DIR) -> Profile:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ConfigError(f"Invalid profile name {name!r}")
    path = profiles_dir / f"{name}.toml"
    if not path.is_file():
        raise ConfigError(f"No profile file profiles/{name}.toml")
    with path.open("rb") as f:
        data = tomllib.load(f)

    kind = data.get("kind")
    if kind not in KINDS:
        raise ConfigError(f"Profile {name}: kind must be one of {', '.join(KINDS)}")

    prompt_file = data.get("system_prompt_file")
    if not isinstance(prompt_file, str):
        raise ConfigError(f"Profile {name}: system_prompt_file is required")
    prompt_path = (profiles_dir.parent / prompt_file).resolve()
    if not prompt_path.is_file():
        raise ConfigError(f"Profile {name}: system prompt {prompt_file} not found")

    max_duration = data.get("max_duration_seconds", 1800)
    if not isinstance(max_duration, int) or max_duration <= 0:
        raise ConfigError(f"Profile {name}: max_duration_seconds must be a positive integer")

    voices, default_voice = _parse_voices(name, data)
    _check_agent(name, kind, data.get("llm"))
    acknowledgment = data.get("acknowledgment", False)
    if not isinstance(acknowledgment, bool):
        raise ConfigError(f"Profile {name}: acknowledgment must be true or false")
    return Profile(
        name=name,
        kind=kind,
        system_prompt=prompt_path.read_text().strip(),
        greeting=bool(data.get("greeting", False)),
        acknowledgment=acknowledgment,
        max_duration_seconds=max_duration,
        allow_transcripts=bool(data.get("allow_transcripts", False)),
        sections={k: v for k, v in data.items() if isinstance(v, dict)},
        voices=voices,
        default_voice=default_voice,
    )


def _parse_voices(name: str, data: dict[str, Any]) -> tuple[list[Voice], str | None]:
    """`voices = [{id, name}, ...]` and `default_voice` (section 8.3); both or neither."""
    raw, default = data.get("voices"), data.get("default_voice")
    if raw is None and default is None:
        return [], None

    def short_text(value: Any) -> bool:
        return isinstance(value, str) and 0 < len(value) <= MAX_VOICE_FIELD_LENGTH

    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_VOICES:
        raise ConfigError(f"Profile {name}: voices must list 1 to {MAX_VOICES} voices")
    voices = []
    for entry in raw:
        if not isinstance(entry, dict) or not short_text(entry.get("id")) or not short_text(entry.get("name")):
            raise ConfigError(
                f"Profile {name}: each voice needs an id and a name of at most {MAX_VOICE_FIELD_LENGTH} characters"
            )
        voices.append(Voice(entry["id"], entry["name"]))
    if len({v.id for v in voices}) != len(voices):
        raise ConfigError(f"Profile {name}: voice ids must be unique")
    if not any(v.id == default for v in voices):
        raise ConfigError(f"Profile {name}: default_voice must be one of the voices")
    return voices, default


def _check_agent(name: str, kind: str, llm: Any):
    """`[llm] service = "ollama-agent" | "eluvix-agent"` (section 8.5): known tools, sane limits, a model."""
    if not isinstance(llm, dict) or llm.get("service") not in AGENT_SERVICES:
        return
    if kind != "pipeline":
        raise ConfigError(f"Profile {name}: the agent needs kind = \"pipeline\"")
    from watchtalk_server.tools import TOOLS

    tools = llm.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ConfigError(f"Profile {name}: [llm] tools must be a list of tool names")
    unknown = [t for t in tools if t not in TOOLS]
    if unknown or len(set(tools)) != len(tools):
        raise ConfigError(
            f"Profile {name}: [llm] tools must name each of {', '.join(sorted(TOOLS))} at most once"
        )
    timeout = llm.get("tool_timeout_seconds", DEFAULT_TOOL_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_TOOL_TIMEOUT_SECONDS:
        raise ConfigError(f"Profile {name}: tool_timeout_seconds must be above 0 and at most {MAX_TOOL_TIMEOUT_SECONDS}")
    calls = llm.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS)
    if isinstance(calls, bool) or not isinstance(calls, int) or not 0 < calls <= MAX_MODEL_CALLS:
        raise ConfigError(f"Profile {name}: max_model_calls must be an integer from 1 to {MAX_MODEL_CALLS}")
    cue = llm.get("tool_cue_after_ms", DEFAULT_TOOL_CUE_AFTER_MS)
    if isinstance(cue, bool) or not isinstance(cue, int) or not 0 <= cue <= MAX_TOOL_CUE_AFTER_MS:
        raise ConfigError(f"Profile {name}: tool_cue_after_ms must be an integer from 0 to {MAX_TOOL_CUE_AFTER_MS}")
    model = llm.get("params", {}).get("model") if isinstance(llm.get("params"), dict) else None
    if not isinstance(model, str) or not model:
        raise ConfigError(f"Profile {name}: [llm.params] model is required")


# MARK: - Settings


@dataclass
class Settings:
    """Process-wide settings, read from the environment (the server's `.env`)."""

    profile: Profile
    tokens: list[str]
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "INFO"
    auth_failure_limit: int = DEFAULT_AUTH_FAILURE_LIMIT
    auth_failure_window_seconds: int = DEFAULT_AUTH_FAILURE_WINDOW_SECONDS
    resume_window_seconds: int = DEFAULT_RESUME_WINDOW_SECONDS
    audio_codecs: list[str] = field(default_factory=lambda: parse_codecs(DEFAULT_AUDIO_CODECS))
    # Section 8.6: the MLflow server agent turns are traced to; None turns tracing off.
    mlflow_tracking_uri: str | None = None
    mlflow_experiment: str = DEFAULT_MLFLOW_EXPERIMENT
    # where each session is logged as one run (same tracking URI).
    mlflow_sessions_experiment: str = DEFAULT_MLFLOW_SESSIONS_EXPERIMENT
    # Base of the trace links tools save; defaults to the tracking URI.
    mlflow_ui_url: str | None = None
    # Section 8.7: the settings store.
    settings_file: Path = SETTINGS_FILE
    # Section 6.13: APNs settings (None turns ringing off) and the VoIP device store.
    apns: "ApnsSettings | None" = None
    push_store: Path | None = None
    # Section 8.10: where recorded voice segments go; None is the default folder.
    recordings_dir: Path | None = None
    # Section 6.14: the voicemail folder; None is the default folder.
    voicemail_store: Path | None = None
    # Section 6.16: what the check-in calls have run; None is the default file.
    check_in_state: Path | None = None
    # the chat thread's database; None is the default file.
    chat_db: Path | None = None
    # Multi-tenant user workspaces & devices (VoxNexus); None uses DEFAULT_TENANTS_DIR.
    tenants_dir: Path | None = None
    # Control-plane bearer token for `/api/admin/*` (VoxNexus); None turns `/api/admin/*` off.
    admin_token: str | None = field(default=None, repr=False)

    @property
    def profile_tools(self) -> list[str]:
        llm = self.profile.section("llm")
        return list(llm.get("tools", [])) if llm.get("service") in AGENT_SERVICES else []


def _optional_path(env: dict[str, str], key: str) -> Path | None:
    raw = env.get(key, "").strip()
    return Path(os.path.expanduser(raw)) if raw else None


def parse_tokens(raw: str) -> list[str]:
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if not tokens:
        raise ConfigError("WATCHTALK_TOKENS is empty; set at least one bearer token")
    if any(len(t) < MIN_TOKEN_LENGTH for t in tokens):
        raise ConfigError(
            f"Every WATCHTALK_TOKENS entry must be at least {MIN_TOKEN_LENGTH} characters "
            "(use `openssl rand -base64 32`)"
        )
    return tokens


def positive_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) <= 0:
        raise ConfigError(f"{key} must be a positive integer")
    return int(raw)


def parse_codecs(raw: str) -> list[str]:
    """`WATCHTALK_AUDIO_CODECS`: a comma-separated preference list (section 5.6)."""
    from watchtalk_server.protocol import SUPPORTED_CODECS

    codecs = [c.strip() for c in raw.split(",") if c.strip()]
    unknown = [c for c in codecs if c not in SUPPORTED_CODECS]
    if not codecs or unknown:
        raise ConfigError(
            f"WATCHTALK_AUDIO_CODECS must list codecs from {', '.join(SUPPORTED_CODECS)}"
        )
    return codecs


def parse_http_url(env: dict[str, str], key: str) -> str | None:
    """An optional http(s) URL setting, such as `WATCHTALK_MLFLOW_TRACKING_URI`; empty means unset."""
    url = env.get(key, "").strip()
    if not url:
        return None
    if not re.fullmatch(r"https?://[^\s/]+(/\S*)?", url):
        raise ConfigError(f"{key} must be an http:// or https:// URL")
    return url.rstrip("/")


def parse_admin_token(raw: str) -> str | None:
    token = raw.strip()
    if not token:
        return None
    if len(token) < MIN_TOKEN_LENGTH or any(ch.isspace() for ch in token):
        raise ConfigError(
            f"WATCHTALK_ADMIN_TOKEN must be at least {MIN_TOKEN_LENGTH} non-whitespace characters "
            "(use `openssl rand -base64 32`)"
        )
    return token


def load_settings(env: dict[str, str] | None = None) -> Settings:
    from watchtalk_server.push import load_apns_settings

    env = dict(os.environ) if env is None else env
    profile = load_profile(env.get("WATCHTALK_PROFILE", "").strip() or "missing")
    return Settings(
        profile=profile,
        tokens=parse_tokens(env.get("WATCHTALK_TOKENS", "")),
        host=env.get("WATCHTALK_HOST", "127.0.0.1"),
        port=int(env.get("WATCHTALK_PORT", "8765")),
        log_level=env.get("WATCHTALK_LOG_LEVEL", "INFO").upper(),
        auth_failure_limit=positive_int(env, "WATCHTALK_AUTH_FAILURE_LIMIT", DEFAULT_AUTH_FAILURE_LIMIT),
        auth_failure_window_seconds=positive_int(
            env, "WATCHTALK_AUTH_FAILURE_WINDOW_SECONDS", DEFAULT_AUTH_FAILURE_WINDOW_SECONDS
        ),
        resume_window_seconds=positive_int(
            env, "WATCHTALK_RESUME_WINDOW_SECONDS", DEFAULT_RESUME_WINDOW_SECONDS
        ),
        audio_codecs=parse_codecs(env.get("WATCHTALK_AUDIO_CODECS", DEFAULT_AUDIO_CODECS)),
        mlflow_tracking_uri=parse_http_url(env, "WATCHTALK_MLFLOW_TRACKING_URI"),
        mlflow_experiment=env.get("WATCHTALK_MLFLOW_EXPERIMENT", "").strip() or DEFAULT_MLFLOW_EXPERIMENT,
        mlflow_sessions_experiment=env.get("WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT", "").strip()
        or DEFAULT_MLFLOW_SESSIONS_EXPERIMENT,
        mlflow_ui_url=parse_http_url(env, "WATCHTALK_MLFLOW_UI_URL"),
        apns=load_apns_settings(env),
        push_store=_optional_path(env, "WATCHTALK_PUSH_STORE"),
        recordings_dir=_optional_path(env, "WATCHTALK_RECORDINGS_DIR"),
        voicemail_store=_optional_path(env, "WATCHTALK_VOICEMAIL_STORE"),
        check_in_state=_optional_path(env, "WATCHTALK_CHECK_IN_STATE"),
        chat_db=_optional_path(env, "WATCHTALK_CHAT_DB"),
        tenants_dir=_optional_path(env, "WATCHTALK_TENANTS_DIR"),
        admin_token=parse_admin_token(env.get("WATCHTALK_ADMIN_TOKEN", "")),
    )
