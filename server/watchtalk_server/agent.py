"""The agent LLM stage: a LangChain `create_agent` that can call tools (SPEC section 8.5).

`AgentLLMService` takes the place of the plain LLM service in a pipeline
profile. It subclasses Pipecat's OpenAI service only for its frame handling,
context aggregation and metrics; it never calls OpenAI. Each turn runs the
agent on the conversation so far and speaks only the text the model streams
as its answer, so tool calls and tool results are never spoken.

```text
[user agg] -> AgentLLMService: create_agent(ChatOllama, tools) -> LLMTextFrame -> [TTS]
                    |                     |
                    |               ToolGuard: time limit, errors -> AgentEventFrame -> timeline
                    |               retries: model call (before speech), read-only tools
                    |               ToolCue: no answer text soon after the turn starts and no tool done -> short line
                    +-- Pipecat's LLMContext is the only history (no checkpointer)
```

`build_agent` makes the agent with its limits, retries and notes; chat in the
web app (`chat.py`) builds the same agent with its own prompt.

Tools get the model through `ToolRuntime.context` (`toolkit.AgentContext`)
for structured calls of their own; those calls are never spoken.

With tracing on (section 8.6), each turn runs inside a `turn` span from
`tracing.TurnTraces`, and MLflow's LangChain autolog records the run under it.
"""

import asyncio
import time
from datetime import datetime
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware, ToolRetryMiddleware
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    convert_to_messages,
    convert_to_openai_messages,
)
from langchain_core.tools import BaseTool
from loguru import logger
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.utils.tracing.service_decorators import traced_llm

from watchtalk_server.acknowledgment import SpeakAcknowledgmentFrame
from watchtalk_server.frames import AgentEventFrame, ModelCallFrame
from watchtalk_server.pipelines import UNHEARD_PROMPT
from watchtalk_server.stages import model_call_stats
from watchtalk_server.toolkit import (
    MODEL_RETRY_DELAY_SECONDS,
    AgentContext,
    ToolInputError,
    ToolUnavailableError,
    model_retry,
)
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.tracing import NO_TRACES, TurnSpan, TurnTraces

# `create_agent` names the node that calls the model `model`; only its
# streamed text is the spoken answer, and only at the top level: a tool's own
# structured call also runs in a node named `model`, nested under `tools`.
SPOKEN_NODE = "model"
# Spoken when a turn ends without an answer, for example when it reached the
# model call limit or the model call failed, so the caller never waits on
# silence.
NO_ANSWER_LINE = "Sorry, I couldn't finish that."
# Spoken, with no model call, for a user turn speech-to-text could not make out
# while the agent was idle (`pipelines.UNHEARD_PROMPT`).
UNHEARD_LINE = "Sorry, I didn't catch that."
# A turn's outcome in a call's thread when the user spoke over it.
BARGE_IN = "barge_in"
# Added to the system prompt when the profile enables tools, followed by each
# enabled tool's hint (`tools.HINTS`).
TOOL_INSTRUCTION = (
    "You have tools. Use a tool whenever it can answer or do what the user asks, instead of guessing. "
    "Before each of the user's turns, a note gives the time it was said, e.g. '(Time: Sunday 06 December 2026, "
    "14:05.)': answer questions about the time, day or date from the latest one, and work out 'yesterday' or "
    "'last night' from it. "
    "Leave out arguments whose default fits. "
    "Never say you did, logged, changed or removed something unless a tool did it in this turn and returned without "
    "an error, and never say you will do something without calling its tool in the same turn; when no tool can do "
    "what the user asks, say so. "
    "When the user names only what they want to do, without the details, ask one short question and stop: "
    "no examples, formats, lists or advice on what to include. For example, 'I'd like to log some meals' or "
    "'log my dinner': 'What did you have?'; 'I want to log a workout': 'What did you do?'; 'add a todo': "
    "'What should I add?'; 'check off some todos': 'Which ones?'; 'search a domain for me': 'Which name?'."
)
# Added to a successful tool's result. Kokoro returns audio only once a whole
# sentence is synthesized, so the answer should open with a short one.
# In the system prompt the model mostly ignored it; next to the result it does not.
# A tool whose answer has more to say replaces it (`tools.REPLY_HINTS`), with
# a fixed hint or one chosen from the result.
# It also says that only what the result says was done: with the rule in the
# system prompt alone, the model still told the user an entry was removed
# right after a result that said nothing was changed.
OPENING_HINT = (
    "\n(Say only what this result says was done. Reply in two short sentences. The first has at most four words, such as 'Done.' or 'Lunch is logged.'; the "
    "second gives the total or the details in a few words.)"
)
# Added to a tool's error result, for the same reason.
ERROR_HINT = "\n(Nothing was done. Never say it was.)"
# Spoken by `ToolCue` for a tool without a line of its own (`tools.CUES`).
DEFAULT_TOOL_CUE = "One sec."
# A read-only tool that raised is run once more before its failure goes to the
# model. Tools that write are never retried, so nothing is saved twice.
TOOL_RETRIES = 1

# MARK: - ToolGuard

Report = Callable[[str, str, int], Awaitable[None]]
Started = Callable[[str], None]
# A tool's own reply hint: fixed, or chosen from the result's text.
ReplyHint = str | Callable[[str], str]


class ToolObserver(Protocol):
    """Hears each tool call with its arguments and its result as the tool gave it, before any hint (chat)."""

    def started(self, call: dict[str, Any]) -> None: ...

    async def finished(self, call: dict[str, Any], outcome: str, ms: int, text: str) -> None: ...


# Tools whose results carry text that people other than the owner can write: an
# article anyone can edit, a sheet the owner may share, a place name from the
# geocoder. Text there can read like an instruction, so once one returns, with
# a result or an error, a tool that changes something waits for the user to ask
# for it in a later turn. The reading ones are never refused themselves.
OUTSIDE_TEXT_READS = frozenset({"wikipedia", "chore_status", "weather"})
OUTSIDE_TEXT_TOOLS = OUTSIDE_TEXT_READS | {"log_chore", "change_chore"}
OUTSIDE_TEXT_REFUSAL = (
    "Not done: this turn read outside text ({tools}), so changes wait for the user. Tell the user what you would "
    "change and ask them to say so."
)
# A turn that no words of the user started: a call's opening line, whose context
# can hold a check-in's text or a voicemail, or a turn whose speech was not heard.
UNASKED_REFUSAL = (
    "Not done: the user has not asked for anything yet in this turn, so changes wait for them. Tell the user what "
    "you would change and ask them to say so."
)


def outside_text_read(messages: list[BaseMessage]) -> list[str]:
    """The outside-text tools that returned, with a result or an error, since the user last spoke."""
    names: set[str] = set()
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage) and message.name in OUTSIDE_TEXT_TOOLS:
            names.add(message.name)
    return sorted(names)


def asked_by_user(messages: list[BaseMessage]) -> bool:
    """Whether the turn answers the user's words: the newest message that is not the agent's own is theirs."""
    for message in reversed(messages):
        if not isinstance(message, (AIMessage, ToolMessage)):
            return isinstance(message, HumanMessage)
    return False


class ToolGuard(AgentMiddleware):
    """Gives every tool call a time limit, turns failures into error results, and reports each call.

    A failed or timed-out tool gives the model an error result, so the model
    can fix the call or tell the caller, and the call goes on. Outcomes:

    - `ok`;
    - `invalid_args`: the arguments did not match the tool's schema, and
      LangChain sent the model the validation error;
    - `input_error`: the tool raised `ToolInputError`, whose text the model gets;
    - `unavailable`: the tool raised `ToolUnavailableError` (a service it
      needs is not set up or not answering), whose text the model gets;
    - `error`: any other failure (the model gets only the error type), or a
      tool name the model made up;
    - `timeout`.

    Cancellation (barge-in) is not caught: it ends the run. `started` hears
    of each call as it begins, so `ToolCue` knows which tools are running.
    `default_hint` follows a successful result of a tool without its own
    reply hint. `observer` hears every call with its arguments and its result
    as the tool gave it, without the hint (chat). With `read_only` set, a tool
    outside it is refused (`input_error`) in a turn that the user's words did
    not start (an opening line), and once an outside-text tool has returned in
    the same turn (`OUTSIDE_TEXT_TOOLS`).
    """

    def __init__(
        self,
        report: Report,
        timeout_seconds: float,
        tool_names: set[str],
        reply_hints: dict[str, ReplyHint] | None = None,
        started: Started | None = None,
        default_hint: str = "",
        observer: ToolObserver | None = None,
        read_only: set[str] | None = None,
    ):
        super().__init__()
        self._read_only = read_only
        self._reply_hints = reply_hints or {}
        self._default_hint = default_hint
        self._report = report
        self._started = started
        self._observer = observer
        self._timeout = timeout_seconds
        self._names = tool_names

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        # A name the model made up is model output, so it is not logged.
        known = call["name"] in self._names
        name = call["name"] if known else "unknown"
        if self._started is not None:
            self._started(name)
        if self._observer is not None:
            self._observer.started(call)
        started = time.monotonic()
        text = ""
        try:
            if self._read_only is not None and known and name not in self._read_only | OUTSIDE_TEXT_READS:
                state = request.state if isinstance(request.state, dict) else {}
                messages = state.get("messages", [])
                if not asked_by_user(messages):
                    raise ToolInputError(UNASKED_REFUSAL)
                if read := outside_text_read(messages):
                    raise ToolInputError(OUTSIDE_TEXT_REFUSAL.format(tools=", ".join(read)))
            result = await asyncio.wait_for(handler(request), self._timeout)
            outcome = "ok"
            text = result.content if isinstance(getattr(result, "content", None), str) else ""
            if getattr(result, "status", None) == "error":
                outcome = "invalid_args" if known else "error"
            elif isinstance(result, ToolMessage) and isinstance(result.content, str):
                hint = self._reply_hints.get(name, self._default_hint)
                if callable(hint):
                    hint = hint(result.content)
                result = result.model_copy(update={"content": result.content + hint})
        except TimeoutError:
            text = "The tool took too long and was stopped."
            result, outcome = _error_result(call, text), "timeout"
        except ToolInputError as e:
            text = str(e)
            result, outcome = _error_result(call, text), "input_error"
        except ToolUnavailableError as e:
            text = str(e)
            result, outcome = _error_result(call, text), "unavailable"
        except Exception as e:  # noqa: BLE001 - any tool failure becomes an error result
            text = f"The tool failed ({type(e).__name__})."
            result, outcome = _error_result(call, text), "error"
        ms = round((time.monotonic() - started) * 1000)
        await self._report(name, outcome, ms)
        if self._observer is not None:
            await self._observer.finished(call, outcome, ms, text)
        return result


def _error_result(call: dict[str, Any], text: str) -> ToolMessage:
    return ToolMessage(content=text + ERROR_HINT, tool_call_id=call["id"], name=call["name"], status="error")


# MARK: - ToolCue

# The prepared clip of a cue line in the call's current voice, or None.
CueClip = Callable[[str], bytes | None]


class ToolCue:
    """Speaks one short line while a turn works on its answer, so the caller does not hear silence.

    The line is the line of the turn's first tool, spoken the moment that tool
    starts: Ollama sends a tool call only once it is fully written, so
    the tool starting is the earliest sign of one. A timer that starts with the
    turn covers the model writing the call: if neither answer text nor a tool
    has come after it, the line is `DEFAULT_TOOL_CUE`. Both run beside the
    agent, so the model and the tools never wait on them. At most one line per
    turn; answer text, the end of the turn or barge-in stops the cue (a line
    queued after answer text would play behind the answer). The line is kept
    out of the context. A prepared clip of the line (`cue_clip`, from
    `acknowledgment.Acknowledgments`) plays without the TTS wait; without one,
    the line goes through the TTS.
    """

    def __init__(
        self,
        service: "AgentLLMService",
        after_seconds: float,
        lines: dict[str, str],
        tool_names: set[str],
        cue_clip: CueClip | None = None,
    ):
        self._service = service
        self._after = after_seconds
        self._lines = lines
        self._names = tool_names
        self._clip = cue_clip
        self._task: asyncio.Task | None = None
        self._armed = False
        self._fired = False
        self._stopped = False

    def start(self):
        """Arms the cue at the beginning of the turn, and starts the timer for the default line."""
        if self._after > 0 and not self._armed and not self._stopped:
            self._armed = True
            self._task = self._service.create_task(self._speak_later(), "tool_cue")

    def tool_started(self, tool: str | None):
        """Speaks the first tool's line at once, unless the turn already had its line or answer text."""
        if not self._armed or self._fired or self._stopped:
            return
        self._fired = True
        # A name the model made up is model output, so it is not logged.
        name = tool if tool in self._names else "unknown"
        self._service.create_task(self._speak(name), "tool_cue_line")

    async def _speak_later(self):
        await asyncio.sleep(self._after)
        if self._fired or self._stopped:
            return
        self._fired = True
        await self._speak(None)

    async def _speak(self, tool: str | None):
        await self._service.push_frame(AgentEventFrame(f"tool_cue:{tool or 'none'}"))
        line = self._lines.get(tool, DEFAULT_TOOL_CUE) if tool else DEFAULT_TOOL_CUE
        clip = self._clip(line) if self._clip is not None else None
        if clip:
            await self._service.push_frame(SpeakAcknowledgmentFrame(audio=clip))
        else:
            await self._service.push_frame(TTSSpeakFrame(line, append_to_context=False))

    async def stop(self):
        """Cancels the timer's line not yet spoken, for the rest of the turn; a line already on its way is left to finish."""
        self._stopped = True
        if self._task is not None and not self._fired and not self._task.done():
            await self._service.cancel_task(self._task)


# MARK: - SpeechMarker


class SpeechMarker(AsyncCallbackHandler):
    """Notes, as it streams, whether the agent's current model call has produced spoken text.

    A failed model call is retried only if it said nothing yet, so the caller
    never hears the same words twice. This runs in the model call itself, so
    it is up to date when the failure reaches the retry, unlike the event
    stream the service reads.
    """

    def __init__(self):
        self.spoke = False
        self._runs: set = set()

    async def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
        if is_spoken_node(metadata):
            self._runs.add(run_id)
            self.spoke = False

    async def on_llm_new_token(self, token, *, run_id, **kwargs):
        if token and run_id in self._runs:
            self.spoke = True


# MARK: - AgentLLMService


class AgentLLMService(OpenAILLMService):
    """Runs a LangChain agent as the pipeline's LLM stage."""

    def __init__(
        self,
        *,
        model: BaseChatModel,
        model_name: str,
        tools: list[BaseTool],
        system_prompt: str,
        tool_hints: list[str] | None = None,
        read_only_tools: set[str] | None = None,
        tool_timeout_seconds: float,
        max_model_calls: int,
        traces: TurnTraces = NO_TRACES,
        tool_settings: ToolSettings | None = None,
        tool_cues: dict[str, str] | None = None,
        reply_hints: dict[str, ReplyHint] | None = None,
        tool_cue_after_ms: int = 0,
        cue_clip: CueClip | None = None,
        check_in: Any = None,
        call_log: Any = None,
        clock: Callable[[], datetime] | None = None,
        **kwargs,
    ):
        # The OpenAI client the parent creates is never used.
        super().__init__(api_key="unused", settings=OpenAILLMService.Settings(model=model_name), **kwargs)
        self._context = AgentContext(
            model=model, trace_link=traces.link, settings=tool_settings or ToolSettings(), check_in=check_in
        )
        self._marker = SpeechMarker()
        self._clock = clock
        self._traces = traces
        self._tool_names = {t.name for t in tools}
        self._cue_lines = tool_cues or {}
        self._cue_after = tool_cue_after_ms / 1000
        self._cue_clip = cue_clip
        self._cue: ToolCue | None = None
        self.system_prompt = agent_prompt(system_prompt, tools, tool_hints)
        # the call's thread (`call_threads.CallLog`), which keeps each turn's words and steps.
        self._call_log = call_log
        self._voice_turn: Any = None
        # A call rung from a thread starts with the thread's own user messages, already in it.
        self._users_logged = getattr(call_log, "seeded_users", 0)
        self._agent = build_agent(
            model,
            tools,
            self.system_prompt,
            read_only_tools=read_only_tools or set(),
            tool_timeout_seconds=tool_timeout_seconds,
            max_model_calls=max_model_calls,
            report=self._tool_finished,
            may_retry_model=self._may_retry_model,
            reply_hints=reply_hints,
            default_hint=OPENING_HINT,
            started=self._tool_started,
            observer=_CurrentTurn(self) if call_log is not None else None,
        )

    def _now(self) -> datetime:
        """Now in the owner's time zone from the settings page, else the server's: it runs on the owner's Mac."""
        if self._clock is not None:
            return self._clock()
        zone = self._context.settings.zone()
        return datetime.now(zone) if zone else datetime.now().astimezone()

    def _may_retry_model(self, error: Exception) -> bool:
        return not self._marker.spoke

    def _tool_started(self, tool: str):
        if self._cue is not None:
            self._cue.tool_started(tool)

    async def _tool_finished(self, tool: str, outcome: str, ms: int):
        await self.push_frame(AgentEventFrame(f"tool:{tool}:{outcome}:{ms}ms"))

    @traced_llm
    async def _process_context(self, context: LLMContext):
        if (noted := with_time_note(context.get_messages(), self._now())) is not None:
            context.set_messages(noted)
        messages = history(context.get_messages())
        if is_unheard_turn(messages):
            await self.push_frame(AgentEventFrame("unheard_turn"))
            await self._push_llm_text(UNHEARD_LINE)
            return
        with self._traces.turn() as turn:
            turn.inputs(last_user_text(messages))
            await self._run_turn(context, messages, turn)

    async def _run_turn(self, context: LLMContext, messages: list[BaseMessage], turn: TurnSpan):
        await self.start_ttfb_metrics()
        spoke = False
        spoken: list[str] = []
        final: list | None = None
        cue = self._cue = ToolCue(self, self._cue_after, self._cue_lines, self._tool_names, self._cue_clip)
        calls = ModelCallTimer(self)
        steps = TurnSteps()
        opening = is_opening_turn(messages)
        logged = None
        if self._call_log is not None:
            words, self._users_logged = new_user_text(messages, self._users_logged)
            logged = self._voice_turn = self._call_log.begin(words)
        # An opening line (a ring's reason, a call back) answers no one: a cue before it is only noise.
        if not opening:
            cue.start()
        try:
            async for event in self._agent.astream_events(
                {"messages": messages},
                {"callbacks": [self._marker]},
                version="v2",
                context=self._context,
            ):
                await calls.event(event)
                steps.event(event)
                if logged is not None:
                    logged.event(event)
                if event["event"] == "on_chain_end":
                    final = _longest_messages(event, final)
                elif text := spoken_text(event):
                    if not spoke:
                        await cue.stop()
                        await self.stop_ttfb_metrics()
                        await self.push_frame(AgentEventFrame("agent_first_text"))
                        spoke = True
                        if logged is not None:
                            logged.first_text()
                    spoken.append(text)
                    await self._push_llm_text(text)
        except asyncio.CancelledError:
            # Barge-in cancels the turn before its end event. The tools that already ran stay in the
            # context, or the next turn runs them again: a meal logged twice.
            exchange = steps.exchange()
            if exchange:
                context.add_messages(convert_to_openai_messages(exchange))
            if logged is not None:
                logged.finish(BARGE_IN, "".join(spoken), exchange, self._traces.link())
                self._voice_turn = None
            raise
        except Exception as e:  # noqa: BLE001 - a failed turn is spoken as such; the call goes on
            # For example Ollama rejecting a malformed tool call. The text can
            # quote model output, so only the type is logged.
            logger.warning(f"{self}: agent turn failed ({type(e).__name__})")
            await self.push_frame(AgentEventFrame(f"agent_error:{type(e).__name__}"))
            outcome = f"error:{type(e).__name__}"
            turn.outcome(outcome, error=True)
            final = None
        else:
            outcome = "answered" if spoke else "no_answer"
            turn.outcome(outcome)
        finally:
            # Also on barge-in, which cancels the turn: no line after it.
            await cue.stop()
            self._cue = None
        turn.stages(calls.stats)
        if not spoke:
            await self.stop_ttfb_metrics()
            spoken.append(NO_ANSWER_LINE)
            await self._push_llm_text(NO_ANSWER_LINE)
        turn.outputs("".join(spoken))
        # Keep this turn's tool calls and results in the context, so the model
        # sees them next turn. The assistant aggregator adds the spoken answer
        # after them.
        exchange = tool_exchange(messages, final or [])
        if exchange:
            context.add_messages(convert_to_openai_messages(exchange))
        if logged is not None:
            logged.finish(outcome, "".join(spoken), exchange, self._traces.link())
            self._voice_turn = None


class _CurrentTurn:
    """The tool observer of a call's agent: it hands each tool call to the turn being logged."""

    def __init__(self, service: AgentLLMService):
        self._service = service

    def started(self, call: dict[str, Any]):
        if (turn := self._service._voice_turn) is not None:
            turn.started(call)

    async def finished(self, call: dict[str, Any], outcome: str, ms: int, text: str):
        if (turn := self._service._voice_turn) is not None:
            await turn.finished(call, outcome, ms, text)


# MARK: - Agent


def build_agent(
    model: BaseChatModel,
    tools: list[BaseTool],
    system_prompt: str,
    *,
    read_only_tools: set[str],
    tool_timeout_seconds: float,
    max_model_calls: int,
    report: Report,
    may_retry_model: Callable[[Exception], bool],
    reply_hints: dict[str, ReplyHint] | None = None,
    default_hint: str = "",
    started: Started | None = None,
    observer: ToolObserver | None = None,
):
    """The agent Watch calls and chat both run: the tool loop with its limits, retries and notes.

    `system_prompt` is the whole prompt (`agent_prompt`). `may_retry_model`
    says whether a failed model call may run again: a voice turn not once it
    has spoken.
    """
    # The call limit counts model steps, so a retried call counts once. The
    # guard sits outside the tool retry: one time limit and one report for
    # a tool and its retry.
    names = {t.name for t in tools}
    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(run_limit=max_model_calls, exit_behavior="end"),
        model_retry(retry_on=may_retry_model),
        ToolGuard(report, tool_timeout_seconds, names, reply_hints, started, default_hint, observer, read_only_tools),
    ]
    if retry_tools := [t.name for t in tools if t.name in read_only_tools]:
        middleware.append(
            ToolRetryMiddleware(
                max_retries=TOOL_RETRIES,
                tools=retry_tools,
                retry_on=lambda e: not isinstance(e, (ToolInputError, ToolUnavailableError)),
                on_failure="error",
                initial_delay=MODEL_RETRY_DELAY_SECONDS,
                jitter=False,
            )
        )
    return create_agent(
        model,
        tools=tools,
        system_prompt=system_prompt,
        middleware=middleware,
        context_schema=AgentContext,
    )


# MARK: - TurnSteps


class TurnSteps:
    """The agent's tool calls in one turn and the results back so far: what a turn cut off by barge-in keeps.

    A call whose tool has not finished is left out with the rest of its turn: the model would need a result
    for it, and the tool was cancelled with the turn.
    """

    def __init__(self):
        self._calls: list[AIMessage] = []
        self._results: dict[str, ToolMessage] = {}

    def event(self, event: dict[str, Any]):
        output = event.get("data", {}).get("output")
        if event.get("event") == "on_chat_model_end" and is_spoken_node(event.get("metadata")):
            if isinstance(output, AIMessage) and output.tool_calls:
                self._calls.append(output)
        elif event.get("event") == "on_tool_end" and isinstance(output, ToolMessage):
            self._results[output.tool_call_id] = output

    def exchange(self) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        for call in self._calls:
            done = [c for c in call.tool_calls if c["id"] in self._results]
            if done:
                messages.append(AIMessage(content="", tool_calls=done))
                messages.extend(self._results[c["id"]] for c in done)
        return messages


# MARK: - ModelCallTimer


class ModelCallTimer:
    """Times the agent's own model calls in one turn and reports each as a `ModelCallFrame`.

    A call runs from its `on_chat_model_start` to its `on_chat_model_end`; its
    first token is the first stream chunk of any kind, text or tool call. A
    tool's nested model call is not the agent's and is not timed.
    """

    def __init__(self, service: FrameProcessor, clock: Callable[[], float] = time.monotonic):
        self._service = service
        self._clock = clock
        self._open: dict[str, list[float | None]] = {}
        self.stats: list[dict[str, float]] = []

    async def event(self, event: dict[str, Any]):
        kind = event.get("event")
        if kind not in ("on_chat_model_start", "on_chat_model_stream", "on_chat_model_end"):
            return
        if not is_spoken_node(event.get("metadata")):
            return
        run_id = str(event.get("run_id"))
        now = self._clock()
        if kind == "on_chat_model_start":
            self._open[run_id] = [now, None]
        elif kind == "on_chat_model_stream":
            if (times := self._open.get(run_id)) is not None and times[1] is None:
                times[1] = now
        elif (times := self._open.pop(run_id, None)) is not None:
            output = event.get("data", {}).get("output")
            stats = model_call_stats(
                started=times[0],
                first_chunk=times[1],
                ended=now,
                response=getattr(output, "response_metadata", None),
                usage=getattr(output, "usage_metadata", None),
                tool_calls=len(getattr(output, "tool_calls", None) or []),
            )
            self.stats.append(stats)
            await self._service.push_frame(ModelCallFrame(stats))


# MARK: - Messages and events


def agent_prompt(system_prompt: str, tools: list[BaseTool], tool_hints: list[str] | None = None) -> str:
    """The agent's system prompt: with tools, the profile's prompt, the tool instruction and the enabled hints."""
    if not tools:
        return system_prompt
    return "\n\n".join([system_prompt, " ".join([TOOL_INSTRUCTION, *(tool_hints or [])])])


# MARK: - Time notes

# Put before each user turn, in the call's or thread's history, so the model
# knows the time and day it was said. Kept in the history once added,
# so the prompt Ollama has cached stays the same from one model call to the
# next; the time changing in the system prompt would void the whole cache.
TIME_NOTE = "(Time: {when}.)"
TIME_NOTE_START = "(Time: "


def time_note(now: datetime) -> dict[str, Any]:
    """The note for a user turn said at `now`, as a context message."""
    return {"role": "developer", "content": TIME_NOTE.format(when=now.strftime("%A %d %B %Y, %H:%M"))}


def _is_time_note(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return message.get("role") in ("developer", "system") and isinstance(content, str) and content.startswith(
        TIME_NOTE_START
    )


def with_time_note(messages: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]] | None:
    """`messages` with a time note before the user turn they end with, or `None` when it has one or ends otherwise."""
    start = len(messages)
    while start > 0 and messages[start - 1].get("role") == "user":
        start -= 1
    if start == len(messages) or (start > 0 and _is_time_note(messages[start - 1])):
        return None
    return [*messages[:start], time_note(now), *messages[start:]]


def with_time_notes(messages: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """`messages` with a time note before every user turn that has none (the regression suite's histories)."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "user" and not (out and (out[-1].get("role") == "user" or _is_time_note(out[-1]))):
            out.append(time_note(now))
        out.append(m)
    return out


def history(messages: list[dict[str, Any]]) -> list[BaseMessage]:
    """Pipecat's context as LangChain messages, without system messages: the agent has its own prompt."""
    return convert_to_messages([m for m in messages if m.get("role") != "system"])


def is_unheard_turn(messages: list[BaseMessage]) -> bool:
    """Whether the turn answers a user turn with no transcript (`pipelines.UNHEARD_PROMPT`)."""
    return bool(messages) and isinstance(messages[-1], SystemMessage) and messages[-1].content == UNHEARD_PROMPT


def is_opening_turn(messages: list[BaseMessage]) -> bool:
    """Whether the turn is the agent's own first line, before the user has said anything."""
    return not any(isinstance(m, HumanMessage) for m in messages)


def new_user_text(messages: list[BaseMessage], logged: int) -> tuple[str | None, int]:
    """The user's messages after the first `logged`, joined, and how many there are now: what a turn
    answers, each said once in the call's thread even when a turn spoken over never answered it."""
    users = [m for m in messages if isinstance(m, HumanMessage)]
    words = [m.text.strip() for m in users[logged:] if isinstance(m.text, str) and m.text.strip()]
    return " ".join(words) or None, len(users)


def last_user_text(messages: list[BaseMessage]) -> str | None:
    """The newest user message's text: the turn's input in a trace."""
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            return m.text if isinstance(m.text, str) else None
    return None


def is_spoken_node(metadata: dict[str, Any] | None) -> bool:
    """Whether a model call is the agent's own (top-level `model` node), not a tool's nested call."""
    metadata = metadata or {}
    namespace = metadata.get("langgraph_checkpoint_ns") or ""
    return metadata.get("langgraph_node") == SPOKEN_NODE and "|" not in namespace


def spoken_text(event: dict[str, Any]) -> str | None:
    """The text to speak from a stream event: non-empty text deltas from the agent's own model calls."""
    if event.get("event") != "on_chat_model_stream" or not is_spoken_node(event.get("metadata")):
        return None
    text = getattr(event.get("data", {}).get("chunk"), "text", None)
    return text if isinstance(text, str) and text else None


def _longest_messages(event: dict[str, Any], best: list | None) -> list | None:
    """The run's full message list: the root run's end event has the longest one."""
    output = event.get("data", {}).get("output")
    if isinstance(output, dict) and isinstance(output.get("messages"), list):
        if best is None or len(output["messages"]) > len(best):
            return output["messages"]
    return best


def tool_exchange(sent: list[BaseMessage], final: list[BaseMessage]) -> list[BaseMessage]:
    """The tool calls and tool results the run added after `sent`, without the spoken answer."""
    exchange: list[BaseMessage] = []
    for m in final[len(sent) :]:
        if isinstance(m, ToolMessage):
            exchange.append(m)
        elif isinstance(m, AIMessage) and m.tool_calls:
            # Text the model said alongside the call was spoken, so the
            # aggregator records it with the answer; keep only the calls.
            exchange.append(AIMessage(content="", tool_calls=m.tool_calls))
    return exchange
