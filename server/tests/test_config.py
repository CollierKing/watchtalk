"""Auth, settings, and profile selection (SPEC sections 7 and 8), without network."""

from types import SimpleNamespace

import pytest

from watchtalk_server.auth import FailureLimiter, authorized, bearer_token, client_key
from watchtalk_server.config import ConfigError, Voice, load_profile, load_settings, parse_tokens
from watchtalk_server.pipelines import (
    PREVIEW_LINE,
    UNHEARD_PROMPT,
    agent_model,
    build_pipeline,
    voice_frames,
)
from watchtalk_server.serializer import WatchTalkSerializer
from watchtalk_server.smart_turn import SmartTurn
from watchtalk_server.tool_settings import DEFAULT_TURN_WAIT_MS, DEFAULT_UNHEARD_TIMEOUT_MS
from watchtalk_server.testclient import access_headers
from watchtalk_server.transport import WatchTalkOutputTransport, WatchTalkTransport

TOKEN = "t" * 44

# MARK: - Auth


def test_bearer_parsing():
    assert bearer_token(f"Bearer {TOKEN}") == TOKEN
    assert bearer_token(f"bearer {TOKEN}") == TOKEN
    for bad in (None, "", TOKEN, f"Basic {TOKEN}", "Bearer ", f"Bearer {TOKEN} extra"):
        assert bearer_token(bad) is None


def test_authorized_checks_every_token():
    tokens = ["a" * 44, TOKEN]
    assert authorized(f"Bearer {TOKEN}", tokens)
    assert not authorized(f"Bearer {TOKEN[:-1]}", tokens)
    assert not authorized(None, tokens)
    assert not authorized("Bearer ", [""])


def test_tokens_must_be_long():
    assert parse_tokens(f" {TOKEN} , {'b' * 40}") == [TOKEN, "b" * 40]
    with pytest.raises(ConfigError):
        parse_tokens("short")
    with pytest.raises(ConfigError):
        parse_tokens(" , ")


# MARK: - Settings


def test_unknown_or_unsafe_profile_name():
    for name in ("nope", "../profiles/fake", ""):
        with pytest.raises(ConfigError):
            load_settings({"WATCHTALK_PROFILE": name, "WATCHTALK_TOKENS": TOKEN})


def test_profiles_never_contain_keys():
    for name in ("local", "fake", "eluvix"):
        profile = load_profile(name)
        text = str(profile.sections)
        assert "sk-" not in text and "api_key" not in text
        assert profile.max_duration_seconds == 1800 and not profile.allow_transcripts


# MARK: - Failed-attempt limit


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_limiter_blocks_after_the_limit_until_failures_age_out():
    clock = FakeClock()
    limiter = FailureLimiter(limit=3, window_seconds=60, clock=clock)
    for _ in range(2):
        limiter.record_failure("a")
        assert limiter.retry_after("a") is None
    clock.now += 10
    limiter.record_failure("a")
    # Blocked until the oldest failure is 60 s old.
    assert limiter.retry_after("a") == 50
    assert limiter.retry_after("b") is None
    clock.now += 30
    assert limiter.retry_after("a") == 20
    clock.now += 20  # The first two failures age out.
    assert limiter.retry_after("a") is None


def test_limiter_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(FailureLimiter, "MAX_CLIENTS", 3)
    limiter = FailureLimiter(limit=1, window_seconds=60, clock=FakeClock())
    for client in "abcd":
        limiter.record_failure(client)
    assert limiter.retry_after("a") is None
    assert all(limiter.retry_after(c) is not None for c in "bcd")


def test_client_key_prefers_cloudflare_connecting_ip():
    assert client_key({"cf-connecting-ip": "203.0.113.7"}, "127.0.0.1") == "203.0.113.7"
    assert client_key({}, "127.0.0.1") == "127.0.0.1"
    assert client_key({}, None) == "unknown"


def test_test_client_sends_access_headers_only_when_both_are_set():
    assert access_headers({}) == {}
    assert access_headers({"WATCHTALK_ACCESS_CLIENT_ID": "id.access", "WATCHTALK_ACCESS_CLIENT_SECRET": "s"}) == {
        "CF-Access-Client-Id": "id.access",
        "CF-Access-Client-Secret": "s",
    }
    with pytest.raises(SystemExit):
        access_headers({"WATCHTALK_ACCESS_CLIENT_ID": "id.access"})


def test_failure_limit_settings():
    base = {"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": TOKEN}
    settings = load_settings(base)
    assert (settings.auth_failure_limit, settings.auth_failure_window_seconds) == (5, 60)
    settings = load_settings(
        base | {"WATCHTALK_AUTH_FAILURE_LIMIT": "10", "WATCHTALK_AUTH_FAILURE_WINDOW_SECONDS": "300"}
    )
    assert (settings.auth_failure_limit, settings.auth_failure_window_seconds) == (10, 300)
    for bad in ("0", "-1", "five"):
        with pytest.raises(ConfigError, match="WATCHTALK_AUTH_FAILURE_LIMIT"):
            load_settings(base | {"WATCHTALK_AUTH_FAILURE_LIMIT": bad})


def test_audio_codec_setting():
    base = {"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": TOKEN}
    assert load_settings(base).audio_codecs == ["opus", "pcm_s16le"]
    assert load_settings(base | {"WATCHTALK_AUDIO_CODECS": "pcm_s16le"}).audio_codecs == ["pcm_s16le"]
    for bad in ("", "flac", "opus,mp3"):
        with pytest.raises(ConfigError, match="WATCHTALK_AUDIO_CODECS"):
            load_settings(base | {"WATCHTALK_AUDIO_CODECS": bad})


def test_resume_window_setting():
    base = {"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": TOKEN}
    assert load_settings(base).resume_window_seconds == 30
    assert load_settings(base | {"WATCHTALK_RESUME_WINDOW_SECONDS": "5"}).resume_window_seconds == 5
    with pytest.raises(ConfigError, match="WATCHTALK_RESUME_WINDOW_SECONDS"):
        load_settings(base | {"WATCHTALK_RESUME_WINDOW_SECONDS": "0"})


# MARK: - Profile selection


def fake_session():
    return SimpleNamespace(websocket=SimpleNamespace(headers={}), closed=False)


def kinds(built):
    return [type(p).__name__ for p in built.processors]


@pytest.fixture(autouse=True)
def no_kokoro_files(monkeypatch):
    """Kokoro loads (and on first use downloads) its model when built; tests stay offline."""
    import pipecat.services.kokoro.tts as kokoro

    monkeypatch.setattr(kokoro, "_ensure_model_files", lambda *paths: None)
    monkeypatch.setattr(kokoro, "Kokoro", lambda *paths: SimpleNamespace(voices=["af_heart", "bm_george"]))


@pytest.mark.parametrize("name", ["local", "fake"])
def test_every_profile_uses_the_same_transport_and_serializer(name):
    transport = WatchTalkTransport(fake_session())
    built = build_pipeline(load_profile(name), transport, {})
    assert built.processors[0] is transport.input()
    assert isinstance(built.processors[-1 if name == "fake" else -2], WatchTalkOutputTransport)
    assert isinstance(transport.input()._params.serializer, WatchTalkSerializer)


def test_local_profile_builds_whisper_ollama_kokoro_without_keys():
    profile = load_profile("local")
    assert load_settings({"WATCHTALK_PROFILE": "local", "WATCHTALK_TOKENS": TOKEN}).profile.name == "local"
    built = build_pipeline(profile, WatchTalkTransport(fake_session()), {})
    assert kinds(built)[1:6] == [
        "WhisperMLXSTT",
        "LLMUserAggregator",
        "AgentLLMService",
        "LLMTextProcessor",
        "KokoroTTSService",
    ]
    assert built.processors[1]._settings.model == "mlx-community/whisper-large-v3-turbo"
    # A turn speech-to-text could not make out is answered, and sooner than Pipecat's 5 s.
    user_params = built.processors[2]._params
    assert user_params.empty_user_turn.idle_prompt == UNHEARD_PROMPT
    assert user_params.user_turn_stop_timeout == DEFAULT_UNHEARD_TIMEOUT_MS / 1000
    # Smart Turn's decisions reach the timeline.
    assert [type(s._turn_analyzer) for s in user_params.user_turn_strategies.stop] == [SmartTurn]
    # The end-of-turn wait on an unfinished turn is 2 s, not Pipecat's 3 s.
    assert user_params.user_turn_strategies.stop[0]._turn_analyzer.params.stop_secs == DEFAULT_TURN_WAIT_MS / 1000 == 2.0
    assert built.processors[3]._settings.model == "qwen3.6:35b-mlx"
    model = agent_model(profile)
    assert (model.base_url, model.model, model.num_predict) == ("http://127.0.0.1:11434", "qwen3.6:35b-mlx", 512)
    assert model.reasoning is False and model.keep_alive == -1
    assert built.processors[5]._settings.voice == "af_heart"


def test_greeting_is_a_profile_setting():
    profile = load_profile("local")
    assert build_pipeline(profile, WatchTalkTransport(fake_session()), {}).greeting_frames == []
    profile.greeting = True
    frames = build_pipeline(profile, WatchTalkTransport(fake_session()), {}).greeting_frames
    assert [type(f).__name__ for f in frames] == ["LLMRunFrame"]


# MARK: - Voices (sections 6.5, 8.3)


def test_profile_voice_lists():
    local = load_profile("local")
    assert len(local.voices) == 28 and local.default_voice == "af_heart"
    assert local.voices[0] == Voice("af_heart", "Heart (US)") and local.voice_changes_in_call
    assert all(v.id[:3] in ("af_", "am_", "bf_", "bm_") for v in local.voices)
    fake = load_profile("fake")
    assert [v.id for v in fake.voices] == ["low", "high"] and fake.voice_changes_in_call
    local.voices, local.default_voice = [], None
    assert not local.voice_changes_in_call and local.choose_voice("af_heart") is None


def test_choose_voice_falls_back_to_the_default():
    local = load_profile("local")
    assert local.choose_voice("bm_george") == "bm_george"
    assert local.choose_voice("nope") == "af_heart"
    assert local.choose_voice(None) == "af_heart"


def write_profile(tmp_path, body: str) -> str:
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "agent.md").write_text("Be brief.")
    (tmp_path / "profiles").mkdir(exist_ok=True)
    (tmp_path / "profiles" / "test.toml").write_text(
        'kind = "pipeline"\nsystem_prompt_file = "prompts/agent.md"\n' + body
    )
    return "test"


@pytest.mark.parametrize(
    "body",
    [
        'voices = [{ id = "a", name = "A" }]\n',  # no default
        'default_voice = "a"\n',  # no list
        'default_voice = "b"\nvoices = [{ id = "a", name = "A" }]\n',  # default not listed
        'default_voice = "a"\nvoices = []\n',
        'default_voice = "a"\nvoices = [{ id = "a" }]\n',
        'default_voice = "a"\nvoices = [{ id = "a", name = "A" }, { id = "a", name = "B" }]\n',
        f'default_voice = "a"\nvoices = [{{ id = "a", name = "{"n" * 65}" }}]\n',
    ],
)
def test_invalid_voice_lists_are_config_errors(tmp_path, body):
    name = write_profile(tmp_path, body)
    with pytest.raises(ConfigError, match="voice"):
        load_profile(name, profiles_dir=tmp_path / "profiles")


def test_local_tts_uses_the_chosen_voice():
    profile = load_profile("local")
    tts = build_pipeline(profile, WatchTalkTransport(fake_session()), {}, voice="bm_george").processors[5]
    assert tts._settings.voice == "bm_george"
    tts = build_pipeline(profile, WatchTalkTransport(fake_session()), {}, voice="nope").processors[5]
    assert tts._settings.voice == "af_heart"


def test_voice_frames():
    update, speak = voice_frames("bm_george", preview=True)
    assert update.delta.voice == "bm_george"
    assert (speak.text, speak.append_to_context) == (PREVIEW_LINE, False)
    assert [type(f).__name__ for f in voice_frames("bm_george", preview=False)] == ["TTSUpdateSettingsFrame"]


# MARK: - Voice samples (section 6.12)


async def test_samples_need_a_voice_list_and_a_local_tts():
    from watchtalk_server.samples import SampleUnavailable, VoiceSamples

    assert VoiceSamples(load_profile("local")).available
    assert VoiceSamples(load_profile("fake")).available
    no_voices = load_profile("local")
    no_voices.voices, no_voices.default_voice = [], None
    assert not VoiceSamples(no_voices).available
    with pytest.raises(SampleUnavailable):
        await VoiceSamples(no_voices).sample("af_heart")
    with pytest.raises(SampleUnavailable):
        await VoiceSamples(load_profile("fake")).sample("gone")


async def test_fake_samples_are_cached_wavs():
    from watchtalk_server.samples import VoiceSamples

    samples = VoiceSamples(load_profile("fake"))
    first = await samples.sample("high")
    assert first[:4] == b"RIFF" and await samples.sample("high") is first
