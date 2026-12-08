"""Loads a local profile's models at startup (README "Local profile").

Without this the first turn of the first session waits for MLX Whisper and
the Ollama model to load (several seconds each), and for Ollama to read the
agent's prompt and tool schemas (about 2 800 tokens, 2.3 s). Hosted profiles
need nothing.
"""

import asyncio
import time
from collections.abc import Callable

from loguru import logger

from watchtalk_server.config import AGENT_SERVICES, ELUVIX_AGENT_SERVICE, ConfigError, Profile
from watchtalk_server.tool_settings import ToolSettings

# Two turns with different words: Ollama's MLX cache keeps a prompt only up to
# where it ended, so the first turn after a change leaves nothing a turn with
# other words can reuse. The second makes it keep the part they share, the
# prompt and the tools.
WARM_UP_TURNS = ("Hi", "Good morning")

# MARK: - Warm-up


def warm_up(profile: Profile, tool_settings: ToolSettings | None = None):
    """Loads every local model the profile uses. Raises ConfigError if one is unavailable.

    `tool_settings` are the settings page's values: the tools turned off there
    are not in the agent's prompt.
    """
    stt = profile.section("stt")
    if stt.get("service") == "whisper-mlx":
        _whisper_mlx(profile.name, stt)
    llm = profile.section("llm")
    if llm.get("service") == "ollama":
        _ollama(profile.name, llm)
    elif llm.get("service") in AGENT_SERVICES:
        _ollama_agent(profile, tool_settings or ToolSettings())


def _whisper_mlx(name: str, stt: dict):
    import mlx_whisper
    import numpy as np

    model = stt.get("settings", {}).get("model", "")
    logger.info(f"Profile {name}: loading MLX Whisper {model}")
    try:
        # One second of silence loads (and on first use downloads) the model
        # into mlx_whisper's in-process cache, which sessions then reuse.
        mlx_whisper.transcribe(np.zeros(16000, dtype=np.float32), path_or_hf_repo=model, language="en")
    except Exception as e:  # noqa: BLE001 - any load failure stops startup with its reason
        raise ConfigError(f"Profile {name}: cannot load MLX Whisper model {model!r} ({type(e).__name__})") from None


def _ollama(name: str, llm: dict):
    from openai import OpenAI, OpenAIError

    base_url = llm.get("params", {}).get("base_url", "http://localhost:11434/v1")
    settings = llm.get("settings", {})
    model = settings.get("model", "")
    logger.info(f"Profile {name}: loading Ollama model {model}")
    client = OpenAI(base_url=base_url, api_key="ollama", max_retries=0)
    try:
        client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=1,
            timeout=120,
            # The same extra request arguments the pipeline sends.
            **settings.get("extra", {}),
        )
    except OpenAIError as e:
        raise ConfigError(
            f"Profile {name}: Ollama at {base_url} did not answer for {model!r} ({type(e).__name__}). "
            f"Is Ollama running, and has `ollama pull {model}` run?"
        ) from None


def _ollama_agent(profile: Profile, tool_settings: ToolSettings):
    """Loads the agent's model with the same `ChatOllama` arguments, prompt and tools its sessions use."""
    from watchtalk_server.pipelines import agent_model

    model = agent_model(profile, tool_settings=tool_settings)
    service_name = profile.section("llm").get("service")
    if service_name == ELUVIX_AGENT_SERVICE:
        logger.info(f"Profile {profile.name}: probing Eluvix Switchyard ({model.model})")
        try:
            prime_agent(profile, tool_settings)
        except Exception as e:  # noqa: BLE001 - non-fatal warning if gateway starts later
            logger.warning(f"Profile {profile.name}: Eluvix warm-up skipped ({type(e).__name__})")
        return

    logger.info(f"Profile {profile.name}: loading Ollama model {model.model} for the agent")
    try:
        prime_agent(profile, tool_settings)
    except Exception as e:  # noqa: BLE001 - any load failure stops startup with its reason
        raise ConfigError(
            f"Profile {profile.name}: Ollama did not answer for {model.model!r} ({type(e).__name__}). "
            f"Is Ollama running, and has `ollama pull {model.model}` run?"
        ) from None


def prime_agent(profile: Profile, tool_settings: ToolSettings, system_prompt: str | None = None):
    """Has Ollama keep the agent's prompt and tool schemas cached, so the next turn does not read them again.

    `system_prompt` is the profile's (a call's) unless given: chat primes its
    own when its page opens, and the call's again once chat goes quiet.
    Blocks; raises what the model call raised.
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    from watchtalk_server.agent import agent_prompt
    from watchtalk_server.pipelines import agent_model, agent_tools, call_tools
    from watchtalk_server.tools import hints_for

    if system_prompt is None:
        tools, hints = call_tools(profile, tool_settings)
    else:
        tools = agent_tools(profile, tool_settings)
        hints = hints_for(tools)
    prompt = SystemMessage(agent_prompt(system_prompt or profile.system_prompt, tools, hints))
    model = agent_model(profile, tool_settings=tool_settings)
    limit_field = "max_tokens" if hasattr(model, "max_tokens") and not hasattr(model, "num_predict") else "num_predict"
    warm = model.model_copy(update={limit_field: 1}).bind_tools(tools)
    for text in WARM_UP_TURNS:
        warm.invoke([prompt, HumanMessage(text)])


# MARK: - CallPrimer


class CallPrimer:
    """Has Ollama read a call's prompt again as the call connects.

    Ollama's MLX runner drops cached prompts while it is idle, so a call
    after a quiet spell read the whole prompt (about 4,400 tokens, 3 to 4 s)
    in its first model call, and again in the second. Priming as the call
    connects does that while the wearer is still speaking. One prime at a
    time; a failure is logged and changes nothing for the call.
    """

    def __init__(self, prime: Callable[[ToolSettings], None] | None, settings: Callable[[], ToolSettings]):
        self._prime = prime
        self._settings = settings
        self._task: asyncio.Task | None = None

    @classmethod
    def for_profile(cls, profile: Profile, settings: Callable[[], ToolSettings]) -> "CallPrimer":
        """Primes only a profile whose calls run the agent; others have nothing to prime."""
        agent = profile.section("llm").get("service") in AGENT_SERVICES
        return cls((lambda snapshot: prime_agent(profile, snapshot)) if agent else None, settings)

    def connected(self) -> asyncio.Task | None:
        """Starts a prime in the background, unless one is running; returns it, for tests."""
        if self._prime is None or self._task is not None:
            return None
        self._task = asyncio.create_task(self._run(self._prime))
        return self._task

    async def _run(self, prime: Callable[[ToolSettings], None]):
        started = time.monotonic()
        try:
            await asyncio.to_thread(prime, self._settings())
            logger.info(f"Call prompt primed in {round((time.monotonic() - started) * 1000)} ms")
        except Exception as e:  # noqa: BLE001 - the call goes on; its first turn reads the prompt itself
            logger.warning(f"Call prompt not primed ({type(e).__name__})")
        finally:
            self._task = None
