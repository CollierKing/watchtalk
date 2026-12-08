"""Builds the Pipecat pipeline for a profile (SPEC section 8).

The profile kind picks the pipeline shape; the profile's service sections
pick the provider classes and their settings. Nothing here reaches the wire
protocol, so switching profile never changes what the Watch sees.
"""

import importlib
import inspect
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pipecat.frames.frames import Frame, LLMRunFrame, TTSSpeakFrame, TTSUpdateSettingsFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.base_transport import BaseTransport

from watchtalk_server.config import (
    AGENT_SERVICES,
    DEFAULT_MAX_MODEL_CALLS,
    DEFAULT_TOOL_CUE_AFTER_MS,
    DEFAULT_TOOL_TIMEOUT_SECONDS,
    ELUVIX_AGENT_SERVICE,
    ConfigError,
    Profile,
)

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool
    from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregatorParams

    from watchtalk_server.agent import CueClip

    from watchtalk_server.recordings import SegmentRecorder
    from watchtalk_server.tool_settings import ToolSettings
    from watchtalk_server.tracing import TurnTraces

# Provider service classes by profile section and `service` name. Adding a
# provider Pipecat supports is one entry here plus its pipecat-ai extra.
SERVICES: dict[str, dict[str, str]] = {
    "stt": {
        "whisper-mlx": "watchtalk_server.stt:WhisperMLXSTT",
        "eluvix": "watchtalk_server.eluvix:EluvixSTTService",
    },
    "llm": {"ollama": "pipecat.services.ollama.llm:OLLamaLLMService"},
    "tts": {
        "kokoro": "pipecat.services.kokoro.tts:KokoroTTSService",
        "eluvix": "watchtalk_server.eluvix:EluvixTTSService",
    },
}

GREETING_INSTRUCTION = "Greet the user in one short sentence."
# Added to a ring's or call back's opening instruction when the acknowledgment
# clip plays first: the model does not see the clip, so it would greet again.
GREETED_NOTE = "You already greeted them; do not greet again."
# Spoken by a voice preview (section 6.5, `voice.set`); never added to the
# conversation.
PREVIEW_LINE = "Hi, this is how I sound. Tap another voice to compare."
# A user turn with voice but no transcript while the agent was idle: a
# short reply speech-to-text dropped ("No, thank you."). Pipecat adds this as a
# developer message and runs the LLM stage; the agent speaks `agent.UNHEARD_LINE`
# without a model call, and a plain LLM follows the instruction.
UNHEARD_PROMPT = "The user said something that could not be made out. Say only: Sorry, I didn't catch that."

# MARK: - BuiltPipeline


@dataclass
class Opening:
    """Context a session starts with, and its greeting instruction.

    A ring's reason, or a voicemail being called back about; replaces
    `GREETING_INSTRUCTION` for that session's first line.
    """

    messages: list[dict[str, Any]] = field(default_factory=list)
    instruction: str = GREETING_INSTRUCTION
    # The scheduled check-in the call is about (`check_ins.CheckInCall`): its agent gets `close_check_in`.
    check_in: Any = None

    def after_acknowledgment(self):
        """Tells the model the acknowledgment clip has greeted the user already: it never sees the clip."""
        if GREETED_NOTE not in self.instruction:
            self.instruction = f"{self.instruction} {GREETED_NOTE}"


@dataclass
class BuiltPipeline:
    pipeline: Pipeline
    processors: list[FrameProcessor]
    greeting_frames: list[Frame] = field(default_factory=list)
    # The agent's conversation (a cascade's `LLMContext`), for a prepared first line; None for `fake`.
    context: Any = None


def _service_class(section: str, profile: Profile) -> type:
    name = profile.section(section).get("service")
    target = SERVICES.get(section, {}).get(name)
    if target is None:
        raise ConfigError(f"Profile {profile.name}: unknown {section} service {name!r}")
    module, _, attr = target.partition(":")
    return getattr(importlib.import_module(module), attr)


def _service(
    section: str,
    profile: Profile,
    env: Mapping[str, str],
    tool_settings: "ToolSettings | None" = None,
    **settings: Any,
):
    cls = _service_class(section, profile)
    config = profile.section(section)
    merged = {**config.get("settings", {}), **settings}
    params = dict(config.get("params", {}))
    sig = inspect.signature(cls.__init__).parameters
    if "env" in sig:
        params["env"] = env
    if "tool_settings" in sig:
        params["tool_settings"] = tool_settings
    # Every service runs on this Mac and takes no key. `params` holds other
    # constructor arguments, for example an Ollama `base_url`.
    return cls(**params, settings=cls.Settings(**merged))


# MARK: - Builders


def build_pipeline(
    profile: Profile,
    transport: BaseTransport,
    env: Mapping[str, str],
    voice: str | None = None,
    traces: "TurnTraces | None" = None,
    tool_settings: "ToolSettings | None" = None,
    greet: bool | None = None,
    recorder: "SegmentRecorder | None" = None,
    opening: Opening | None = None,
    cue_clip: "CueClip | None" = None,
    call_log: Any = None,
    session_id: str | None = None,
    tier_override: str | None = None,
) -> BuiltPipeline:
    """`voice` is an offered voice id (section 8.3), else the profile's default voice.

    A profile without a voice list keeps the voice in its service settings.
    `traces` records the agent's turns when tracing is on (section 8.6), and
    `tool_settings` is the call's snapshot of the settings page (section 8.7).
    `greet` overrides the profile's `greeting`, for a session that answers a
    ring (section 6.13). `recorder` saves the call's voice segments (section
    8.10).
    `opening` seeds the context and the greeting of a session that answers
    a ring with a reason or calls back about a voicemail (section 6.14).
    `cue_clip` gives the agent's tool cue lines prepared clips.
    `call_log` keeps the agent's turns in the call's chat thread.
    """
    voice = profile.choose_voice(voice)
    greet = profile.greeting if greet is None else greet
    if profile.kind == "pipeline":
        return _cascade(
            profile, transport, env, voice, greet, traces, tool_settings, recorder, opening, cue_clip, call_log,
            session_id, tier_override,
        )
    return _fake(transport, voice, acknowledgment_pieces(profile))


def tts_service(
    profile: Profile,
    env: Mapping[str, str],
    voice: str | None = None,
    tool_settings: "ToolSettings | None" = None,
):
    """The profile's TTS service on its own, speaking in `voice` (voice samples, section 6.12)."""
    voice = profile.choose_voice(voice)
    tts = _service("tts", profile, env, tool_settings=tool_settings, **({"voice": voice} if voice else {}))
    tts.add_text_transformer(spoken_domains)
    return tts


# A period between a name and two or more letters, as in "bluequokka.si" or "yahoo.co.uk".
DOMAIN_DOT = re.compile(r"(?<=[A-Za-z0-9])\.(?=[A-Za-z]{2,24}\b)")


async def spoken_domains(text: str, _text_type: str) -> str:
    """Says the dots of a domain name: espeak-ng reads "bluequokka.si" as "bluequokka, see"."""
    return DOMAIN_DOT.sub(" dot ", text)


def voice_frames(voice: str, preview: bool) -> list[Frame]:
    """Frames that switch the TTS to `voice` and, for a preview, speak the sample line."""
    from pipecat.services.settings import TTSSettings

    frames: list[Frame] = [TTSUpdateSettingsFrame(delta=TTSSettings(voice=voice))]
    if preview:
        frames.append(TTSSpeakFrame(PREVIEW_LINE, append_to_context=False))
    return frames


def _cascade(
    profile, transport, env, voice, greet, traces=None, tool_settings=None, recorder=None, opening=None, cue_clip=None,
    call_log=None, session_id=None, tier_override=None,
) -> BuiltPipeline:
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair

    stt = _service("stt", profile, env, tool_settings=tool_settings)
    if profile.section("llm").get("service") in AGENT_SERVICES:
        llm = agent_service(
            profile, traces, tool_settings, cue_clip, opening.check_in if opening else None, call_log,
            session_id=session_id, tier_override=tier_override,
        )
    else:
        llm = _service("llm", profile, env, tool_settings=tool_settings, system_instruction=profile.system_prompt)
    tts = tts_service(profile, env, voice, tool_settings=tool_settings)
    context = LLMContext()
    user, assistant = LLMContextAggregatorPair(context, user_params=user_params(SileroVADAnalyzer(), tool_settings))
    # The recorder sees the uplink before STT, and the VAD's start and stop as they are broadcast upstream;
    # its tap reads the transcripts before the user aggregator consumes them.
    before_stt = [recorder] if recorder is not None else []
    after_stt = [recorder.transcript_tap] if recorder is not None else []
    processors = [
        transport.input(), *before_stt, stt, *after_stt, user, llm, *reply_pieces(profile), tts,
        *acknowledgment_pieces(profile), transport.output(), assistant,
    ]
    greeting = _greeting(context, greet, opening)
    return BuiltPipeline(Pipeline(processors), processors, greeting, context)


def user_params(vad_analyzer, tool_settings: "ToolSettings | None" = None) -> "LLMUserAggregatorParams":
    """The user aggregator's settings: turn end, turn timeout and the answer to a turn with no transcript.

    The turn end is Pipecat's default, Smart Turn v3, with its decisions on
    the timeline (`smart_turn.SmartTurn`). Its end-of-turn wait and the
    turn timeout come from the call's settings.
    """
    from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregatorParams
    from pipecat.turns.empty_user_turn import EmptyUserTurnConfig
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    from watchtalk_server.smart_turn import stop_strategies
    from watchtalk_server.tool_settings import ToolSettings

    settings = tool_settings or ToolSettings()
    return LLMUserAggregatorParams(
        vad_analyzer=vad_analyzer,
        user_turn_strategies=UserTurnStrategies(stop=stop_strategies(settings.turn_wait / 1000)),
        user_turn_stop_timeout=settings.unheard_timeout / 1000,
        # An empty turn that cut the agent off keeps Pipecat's own prompt (ask
        # the user to repeat); one while it was idle gets UNHEARD_PROMPT.
        empty_user_turn=EmptyUserTurnConfig(idle_prompt=UNHEARD_PROMPT),
    )


def reply_pieces(profile: Profile) -> list[FrameProcessor]:
    """The stage that lets a reply's opening be spoken clause by clause (`[tts] opening_clauses`, section 8.5), if on."""
    if not profile.section("tts").get("opening_clauses", False):
        return []
    from pipecat.processors.aggregators.llm_text_processor import LLMTextProcessor

    from watchtalk_server.clauses import OpeningAggregator

    return [LLMTextProcessor(text_aggregator=OpeningAggregator())]


def acknowledgment_pieces(profile: Profile) -> list[FrameProcessor]:
    """The stage that plays the prepared acknowledgment, right before the output, if the profile speaks one."""
    if not profile.acknowledgment:
        return []
    from watchtalk_server.acknowledgment import AcknowledgmentPlayer

    return [AcknowledgmentPlayer()]


def agent_model(
    profile: Profile,
    tool_settings: "ToolSettings | None" = None,
    session_id: str | None = None,
    tier_override: str | None = None,
):
    """The agent's chat model: `ChatOllama` or `EluvixChatModel` depending on `[llm].service`."""
    from watchtalk_server.toolkit import slim_tools_model

    llm = profile.section("llm")
    params = dict(llm.get("params", {}))
    if llm.get("service") == ELUVIX_AGENT_SERVICE:
        from watchtalk_server.eluvix import EluvixChatModel, resolve_eluvix

        eluvix = resolve_eluvix(
            tool_settings=tool_settings,
            base_url=params.get("base_url"),
            model=params.get("model"),
            tier_override=tier_override,
        )
        return slim_tools_model(EluvixChatModel)(
            base_url=eluvix.base_url,
            model=eluvix.tier,
            api_key=eluvix.api_key,
            max_tokens=params.get("max_tokens", 512),
            temperature=params.get("temperature"),
            reasoning=bool(params.get("reasoning", False)),
            session_id=session_id,
            skip_memory=not eluvix.memory_on,
            verify_tls=eluvix.verify_tls,
        )

    from langchain_ollama import ChatOllama

    # Tools are shown to the model with slim schemas; their arguments are still checked in full.
    return slim_tools_model(ChatOllama)(**params)


def agent_tools(profile: Profile, tool_settings: "ToolSettings") -> list["BaseTool"]:
    """The profile's tools, less those turned off on the settings page (section 8.7)."""
    from watchtalk_server.tools import tools_named

    names = profile.section("llm").get("tools", [])
    return tools_named([t for t in names if t not in tool_settings.disabled_tools])


def call_tools(profile: Profile, tool_settings: "ToolSettings") -> tuple[list["BaseTool"], list[str]]:
    """A Watch call's tools and hints: the profile's, less those turned off, and `close_check_in`.

    Every call lists `close_check_in`, which refuses outside a scheduled
    check-in, so a check-in or call back starts with the same prompt and tools
    as any call and reuses the prompt Ollama has cached. Empty for a profile
    without tools.
    """
    from watchtalk_server.check_ins import CHECK_IN_HINT, close_check_in
    from watchtalk_server.tools import hints_for

    tools = agent_tools(profile, tool_settings)
    if not tools:
        return [], []
    return [*tools, close_check_in], [*hints_for(tools), CHECK_IN_HINT]


def agent_service(
    profile: Profile,
    traces: "TurnTraces | None" = None,
    tool_settings: "ToolSettings | None" = None,
    cue_clip: "CueClip | None" = None,
    check_in: Any = None,
    call_log: Any = None,
    session_id: str | None = None,
    tier_override: str | None = None,
):
    """The agent LLM stage (section 8.5) with the profile's tools, less those turned off (section 8.7).

    A call about a scheduled check-in closes it with `close_check_in`, which every call lists. `call_log`
    (`call_threads.CallLog`) keeps the call's turns in its thread.
    """
    from watchtalk_server.agent import AgentLLMService
    from watchtalk_server.tool_settings import ToolSettings
    from watchtalk_server.tracing import NO_TRACES
    from watchtalk_server.tools import CUES, READ_ONLY, REPLY_HINTS

    llm = profile.section("llm")
    tool_settings = tool_settings or ToolSettings()
    tools, hints = call_tools(profile, tool_settings)
    model = agent_model(profile, tool_settings=tool_settings, session_id=session_id, tier_override=tier_override)
    return AgentLLMService(
        model=model,
        model_name=getattr(model, "model", None) or llm["params"]["model"],
        tools=tools,
        system_prompt=profile.system_prompt,
        tool_hints=hints,
        read_only_tools=READ_ONLY,
        tool_timeout_seconds=llm.get("tool_timeout_seconds", DEFAULT_TOOL_TIMEOUT_SECONDS),
        max_model_calls=llm.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS),
        traces=traces or NO_TRACES,
        tool_settings=tool_settings,
        tool_cues=CUES,
        reply_hints=REPLY_HINTS,
        tool_cue_after_ms=cue_after_ms(profile, tool_settings),
        cue_clip=cue_clip,
        check_in=check_in,
        call_log=call_log,
    )


def cue_after_ms(profile: Profile, tool_settings: "ToolSettings") -> int:
    """The slow-turn line's delay in effect: the settings page's, else the profile's; 0 is off."""
    if tool_settings.cue_after_ms is not None:
        return tool_settings.cue_after_ms
    return profile.section("llm").get("tool_cue_after_ms", DEFAULT_TOOL_CUE_AFTER_MS)


def call_timing(profile: Profile, tool_settings: "ToolSettings") -> dict[str, int]:
    """The call timing in effect, in ms, for the session summary; empty for a profile without turn detection."""
    if profile.kind != "pipeline":
        return {}
    timing = {"turn_wait_ms": tool_settings.turn_wait, "unheard_timeout_ms": tool_settings.unheard_timeout}
    if profile.section("llm").get("service") in AGENT_SERVICES:
        timing["cue_after_ms"] = cue_after_ms(profile, tool_settings)
    return timing


def cue_lines(profile: Profile) -> list[str]:
    """Every tool cue line the profile's agent may speak, to prepare as clips; none without tools.

    Prepared also when the profile turns the line off: the settings page can turn it on.
    """
    llm = profile.section("llm")
    if profile.kind != "pipeline" or llm.get("service") not in AGENT_SERVICES or not llm.get("tools"):
        return []
    from watchtalk_server.agent import DEFAULT_TOOL_CUE
    from watchtalk_server.tools import CUES

    return list(dict.fromkeys([*CUES.values(), DEFAULT_TOOL_CUE]))


def _fake(transport, voice, acknowledgment: list[FrameProcessor]) -> BuiltPipeline:
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.processors.audio.vad_processor import VADProcessor
    from pipecat.turns.user_start import VADUserTurnStartStrategy
    from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
    from pipecat.turns.user_turn_processor import UserTurnProcessor
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    from watchtalk_server.fake import CannedReply, SpeakCannedReplyFrame

    processors = [
        transport.input(),
        # audio_idle_timeout=0: only the section 6.4 gap filler ends speech
        # when the uplink stops, so tests exercise that rule.
        VADProcessor(vad_analyzer=SileroVADAnalyzer(), audio_idle_timeout=0),
        UserTurnProcessor(
            user_turn_strategies=UserTurnStrategies(
                start=[VADUserTurnStartStrategy()],
                stop=[SpeechTimeoutUserTurnStopStrategy(wait_for_transcript=False)],
            )
        ),
        CannedReply(voice=voice),
        *acknowledgment,
        transport.output(),
    ]
    return BuiltPipeline(Pipeline(processors), processors, [SpeakCannedReplyFrame()])


def _greeting(context, greet: bool, opening: Opening | None = None) -> list[Frame]:
    if not greet:
        return []
    opening = opening or Opening()
    for message in opening.messages:
        context.add_message(message)
    context.add_message({"role": "developer", "content": opening.instruction})
    return [LLMRunFrame()]


def opening_frames(built: BuiltPipeline, opening: Opening) -> list[Frame]:
    """The model writes `opening` now: a prepared first line was missing or late. `fake` replies canned."""
    if built.context is None:
        from watchtalk_server.fake import SpeakCannedReplyFrame

        return [SpeakCannedReplyFrame()]
    return _greeting(built.context, True, opening)
