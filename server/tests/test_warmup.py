"""Startup warm-up of a local profile's models, without network."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from typing import ClassVar

import pytest

from watchtalk_server import warmup
from watchtalk_server.agent import agent_prompt
from watchtalk_server.config import ConfigError, load_profile
from watchtalk_server.pipelines import agent_service, call_tools
from watchtalk_server.tool_settings import ToolSettings

from .test_config import write_profile

# MARK: - Fakes


class FakeOpenAI:
    """Records the warm-up request instead of calling Ollama."""

    requests: ClassVar[list[dict]] = []
    error: ClassVar[Exception | None] = None

    def __init__(self, **kwargs):
        self.base_url = kwargs["base_url"]
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        if FakeOpenAI.error:
            raise FakeOpenAI.error
        FakeOpenAI.requests.append(kwargs)


class FakeChatOllama:
    """Records the agent's warm-up call instead of calling Ollama."""

    calls: ClassVar[list[tuple[dict, list, list[str]]]] = []
    error: ClassVar[Exception | None] = None

    def invoke(self, prompt, config=None, **kwargs):
        if FakeChatOllama.error:
            raise FakeChatOllama.error
        arguments = {"model": self.model, "num_predict": self.num_predict, "keep_alive": self.keep_alive}
        tools = [t["function"]["name"] for t in kwargs.get("tools", [])]
        FakeChatOllama.calls.append((arguments, prompt, tools))


@pytest.fixture
def fakes(monkeypatch):
    import langchain_ollama
    import openai

    transcribed = []
    # MLX Whisper installs only on Apple Silicon; a stand-in lets these run in CI on Linux.
    mlx_whisper = ModuleType("mlx_whisper")
    mlx_whisper.transcribe = lambda audio, **kwargs: transcribed.append(kwargs)
    monkeypatch.setitem(sys.modules, "mlx_whisper", mlx_whisper)
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(langchain_ollama.ChatOllama, "invoke", FakeChatOllama.invoke)
    FakeOpenAI.requests, FakeOpenAI.error = [], None
    FakeChatOllama.calls, FakeChatOllama.error = [], None
    return transcribed


PLAIN_OLLAMA = """
[llm]
service = "ollama"
[llm.params]
base_url = "http://127.0.0.1:11434/v1"
[llm.settings]
model = "m"
extra = { reasoning_effort = "none", extra_body = { keep_alive = -1 } }
"""


# MARK: - Tests


def test_the_fake_profile_loads_nothing(fakes):
    warmup.warm_up(load_profile("fake"))
    assert fakes == [] and FakeOpenAI.requests == [] and FakeChatOllama.calls == []


def test_local_profile_loads_whisper_and_the_agent_model_with_the_session_arguments(fakes):
    profile = load_profile("local")
    warmup.warm_up(profile)
    assert fakes == [{"path_or_hf_repo": "mlx-community/whisper-large-v3-turbo", "language": "en"}]
    arguments = {"model": "qwen3.6:35b-mlx", "num_predict": 1, "keep_alive": -1}
    assert [c[0] for c in FakeChatOllama.calls] == [arguments, arguments]
    assert FakeOpenAI.requests == []


def test_the_agents_prompt_and_tools_are_warmed_with_two_different_turns(fakes):
    profile = load_profile("local")
    service = agent_service(profile)
    warmup.warm_up(profile)
    names = [*profile.section("llm")["tools"], "close_check_in"]
    prompts = [prompt for _, prompt, _ in FakeChatOllama.calls]
    tools, hints = call_tools(profile, ToolSettings())
    expected = agent_prompt(profile.system_prompt, tools, hints)
    # What a session sends, so Ollama can reuse it: the same system prompt and tools, then the user's words.
    assert service.system_prompt == expected
    assert [p[0].content for p in prompts] == [expected, expected]
    assert len({p[1].content for p in prompts}) == 2
    assert [tools for _, _, tools in FakeChatOllama.calls] == [names, names]


def test_tools_turned_off_on_the_settings_page_are_not_warmed(fakes):
    profile = load_profile("local")
    warmup.warm_up(profile, ToolSettings(disabled_tools=("log_workout",)))
    for _, prompt, tools in FakeChatOllama.calls:
        assert "log_workout" not in tools and "log_meal" in tools
        assert "call log_workout" not in prompt[0].content


def test_plain_ollama_loads_with_the_pipeline_arguments(fakes, tmp_path):
    profile = load_profile(write_profile(tmp_path, PLAIN_OLLAMA), profiles_dir=tmp_path / "profiles")
    warmup.warm_up(profile)
    (request,) = FakeOpenAI.requests
    assert request["model"] == "m" and request["max_tokens"] == 1
    assert request["reasoning_effort"] == "none" and request["extra_body"] == {"keep_alive": -1}


def test_missing_ollama_model_names_the_pull_command(fakes, tmp_path):
    import openai

    FakeChatOllama.error = ConnectionError("refused")
    with pytest.raises(ConfigError, match=r"ollama pull qwen3\.6:35b-mlx"):
        warmup.warm_up(load_profile("local"))
    FakeOpenAI.error = openai.APIConnectionError(request=None)
    profile = load_profile(write_profile(tmp_path, PLAIN_OLLAMA), profiles_dir=tmp_path / "profiles")
    with pytest.raises(ConfigError, match=r"ollama pull m"):
        warmup.warm_up(profile)


# MARK: - Call primer


async def test_a_connect_primes_the_call_prompt_with_the_current_settings():
    primed = []
    settings = ToolSettings(disabled_tools=["weather"])
    primer = warmup.CallPrimer(primed.append, lambda: settings)
    await primer.connected()
    assert primed == [settings]


async def test_no_second_prime_while_one_runs():
    release = asyncio.Event()
    calls = []

    def prime(snapshot):
        calls.append(snapshot)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result()

    loop = asyncio.get_running_loop()
    primer = warmup.CallPrimer(prime, ToolSettings)
    first = primer.connected()
    while not calls:
        await asyncio.sleep(0.01)
    assert primer.connected() is None
    release.set()
    await first
    await primer.connected()
    assert len(calls) == 2


async def test_a_failed_prime_is_logged_and_the_next_call_primes_again():
    calls = []

    def prime(snapshot):
        calls.append(snapshot)
        raise ConnectionError("ollama down")

    primer = warmup.CallPrimer(prime, ToolSettings)
    await primer.connected()
    await primer.connected()
    assert len(calls) == 2


def test_only_an_agent_profile_primes(tmp_path):
    agent = warmup.CallPrimer.for_profile(load_profile("local"), ToolSettings)
    assert agent._prime is not None
    name = write_profile(tmp_path, '[llm]\nservice = "ollama"\n[llm.settings]\nmodel = "m"\n')
    plain = warmup.CallPrimer.for_profile(load_profile(name, profiles_dir=tmp_path / "profiles"), ToolSettings)
    assert plain.connected() is None
