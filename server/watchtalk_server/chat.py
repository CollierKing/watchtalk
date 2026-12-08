"""Text chat with the agent in the web app, in threads.

The same agent, tools and model as a Watch call (`agent.build_agent`), with
its own prompt for written replies. Threads are kept in
`chat_store.ChatStore`: written ones, and each Watch call's
(`call_threads.py`), which can be continued in writing. Each turn sends the
model the thread's newest turns that fit a budget, then the new message.

```text
POST message {thread?} -> turn task -> build_agent(profile model, tools) -> events: user / step / text / done
                              |                                                  |
                              +-> store: user message, reply, turn, steps        +-> page (SSE), any number of followers
[quiet thread] -> summarizer (no call, no turn running) -> title + summary -> contents
```

A turn runs as a task of its own: a page that goes away does not stop it,
and its reply is saved. One turn runs at a time.
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, convert_to_messages, convert_to_openai_messages
from langchain_core.tools import BaseTool
from loguru import logger
from pydantic import BaseModel, Field

from watchtalk_server.agent import (
    NO_ANSWER_LINE,
    SpeechMarker,
    TurnSteps,
    _longest_messages,
    agent_prompt,
    build_agent,
    is_spoken_node,
    spoken_text,
    time_note,
    tool_exchange,
)
from watchtalk_server.chat_store import ChatStore, Step, Thread, iso
from watchtalk_server.config import AGENT_SERVICES, SERVER_ROOT, Profile
from watchtalk_server.eluvix import resolve_eluvix, sync_thread_summary_to_eluvix
from watchtalk_server.stages import model_call_stats
from watchtalk_server.tool_settings import ToolSettings, ToolSettingsStore
from watchtalk_server.toolkit import AgentContext, structured
from watchtalk_server.tracing import NO_TRACES, Tracer, TurnTraces

# MARK: - Constants

# A thread gets its title and summary once it has been quiet this long, and again after it goes on.
QUIET_MS = 15 * 60 * 1000
# What the model gets of the thread before the new message: the newest
# finished turns, at most this many characters (about 6k tokens of the
# model's 16k context) and this many turns.
HISTORY_CHARS = 24_000
HISTORY_TURNS = 40
MAX_MESSAGE_CHARS = 8_000
# A tool's result as the page keeps it.
MAX_RESULT_CHARS = 20_000
MAX_PAGE = 200
MAX_SEARCH = 50
# The summarizer looks for quiet threads this often, and gives up on one after this many failures.
SUMMARY_POLL_SECONDS = 60
SUMMARY_ATTEMPTS = 3
SUMMARY_TIMEOUT_SECONDS = 120
SUMMARY_INPUT_CHARS = 12_000
# Followers of a turn get a comment line this often, so proxies keep the stream open.
PING_SECONDS = 15
# Ollama keeps only a few prompts cached. Opening the page primes chat's prompt
# unless chat used the model this recently; once chat has been quiet this long,
# a call's prompt is primed again, so a Watch call's first reply does not read
# it again (about a second).
CHAT_WARM_FRESH_SECONDS = 300
VOICE_REWARM_SECONDS = 60
CHAT_PROMPT_FILE = SERVER_ROOT / "prompts" / "chat.md"
CHAT_SESSION = "chat"
# Added to a successful tool result in chat, in place of the voice hint that asks for two short sentences.
RESULT_HINT = "\n(Say only what this result says was done.)"
STOPPED = "stopped"

SUMMARY_INSTRUCTIONS = (
    "You write the table of contents of the conversations between the user and their assistant, WatchTalk, "
    "written or spoken on a call. Given one conversation, give it a title of at most six words naming what it "
    "was about, and a summary of one short sentence: what was asked and what was done or found. "
    "Plain words; no quotes, no emoji."
)


class ChatUnavailable(Exception):
    """Chat cannot run with this server's profile."""


class ChatBusy(Exception):
    """A turn is already running."""


class ThreadOnCall(Exception):
    """The thread's call is ringing or open: its words come from the call until it ends."""


class ThreadNotFound(Exception):
    """No thread has this id."""


# MARK: - Agent parts


@dataclass(frozen=True)
class AgentParts:
    """What a chat turn builds its agent from: the profile's model and tools, less those turned off."""

    model: BaseChatModel
    tools: list[BaseTool]
    hints: list[str]
    read_only: set[str]
    tool_timeout_seconds: float
    max_model_calls: int


def profile_parts(profile: Profile) -> Callable[[ToolSettings], AgentParts]:
    """Agent parts from the profile, as a Watch call has them (`pipelines.agent_service`)."""
    from watchtalk_server.config import DEFAULT_MAX_MODEL_CALLS, DEFAULT_TOOL_TIMEOUT_SECONDS
    from watchtalk_server.pipelines import agent_model, agent_tools
    from watchtalk_server.tools import READ_ONLY, hints_for

    llm = profile.section("llm")

    def parts(settings: ToolSettings) -> AgentParts:
        tools = agent_tools(profile, settings)
        return AgentParts(
            model=agent_model(profile, tool_settings=settings),
            tools=tools,
            hints=hints_for(tools),
            read_only=READ_ONLY,
            tool_timeout_seconds=llm.get("tool_timeout_seconds", DEFAULT_TOOL_TIMEOUT_SECONDS),
            max_model_calls=llm.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS),
        )

    return parts


def chat_available(profile: Profile) -> bool:
    return profile.kind == "pipeline" and profile.section("llm").get("service") in AGENT_SERVICES


# MARK: - TurnRun


@dataclass
class TurnRun:
    """A running turn's events, kept so a page that opens meanwhile can follow it from the start."""

    turn_id: int
    thread_id: int
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    done: bool = False
    task: asyncio.Task | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    def emit(self, name: str, data: dict[str, Any]):
        self.events.append((name, data))
        self._changed.set()

    def finish(self):
        self.done = True
        self._changed.set()

    async def follow(self) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Every event from the start, then each new one until the turn ends; `ping` while it is quiet."""
        seen = 0
        while True:
            while seen < len(self.events):
                yield self.events[seen]
                seen += 1
            if self.done:
                return
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), PING_SECONDS)
            except TimeoutError:
                yield ("ping", {})


# MARK: - StepRecorder


class StepRecorder:
    """The turn's model calls and tool calls as steps, sent to followers as they start and end."""

    def __init__(self, emit: Callable[[str, dict[str, Any]], None], clock: Callable[[], float] = time.monotonic):
        self._emit = emit
        self._clock = clock
        self.steps: list[Step] = []
        self._model_runs: dict[str, tuple[int, float, float | None]] = {}
        self._tools: dict[str, int] = {}
        self.first_text_at: float | None = None

    # Model calls, from the agent's event stream.

    def event(self, event: dict[str, Any]):
        kind = event.get("event")
        if kind not in ("on_chat_model_start", "on_chat_model_stream", "on_chat_model_end"):
            return
        if not is_spoken_node(event.get("metadata")):
            return
        run_id = str(event.get("run_id"))
        now = self._clock()
        if kind == "on_chat_model_start":
            seq = self._add(Step(seq=len(self.steps) + 1, kind="model", name="model"))
            self._model_runs[run_id] = (seq, now, None)
        elif kind == "on_chat_model_stream":
            if (open_run := self._model_runs.get(run_id)) is not None and open_run[2] is None:
                self._model_runs[run_id] = (open_run[0], open_run[1], now)
        elif (open_run := self._model_runs.pop(run_id, None)) is not None:
            seq, started, first = open_run
            output = event.get("data", {}).get("output")
            stats = model_call_stats(
                started=started,
                first_chunk=first,
                ended=now,
                response=getattr(output, "response_metadata", None),
                usage=getattr(output, "usage_metadata", None),
                tool_calls=len(getattr(output, "tool_calls", None) or []),
            )
            self._update(seq, outcome="ok", ms=int(stats["call_ms"]), stats=stats)

    # Tool calls, from `ToolGuard` (`agent.ToolObserver`).

    def started(self, call: dict[str, Any]):
        seq = self._add(Step(seq=len(self.steps) + 1, kind="tool", name=call["name"], args=call.get("args")))
        self._tools[call["id"]] = seq

    async def finished(self, call: dict[str, Any], outcome: str, ms: int, text: str):
        if (seq := self._tools.pop(call["id"], None)) is not None:
            self._update(seq, outcome=outcome, ms=ms, result=text[:MAX_RESULT_CHARS])

    def stop_open(self):
        """Marks the steps a stopped turn left running."""
        for step in self.steps:
            if step.outcome is None:
                self._update(step.seq, outcome=STOPPED)

    def _add(self, step: Step) -> int:
        self.steps.append(step)
        self._emit("step", step.as_dict())
        return step.seq

    def _update(self, seq: int, **changes):
        step = self.steps[seq - 1]
        step = Step(**{**step.as_dict(), **changes})
        self.steps[seq - 1] = step
        self._emit("step", step.as_dict())


def turn_stats(steps: list[Step], total_ms: int, first_text_ms: int | None) -> dict[str, float]:
    """A turn's numbers for the page: model calls, tokens, first token, tool time, total."""
    calls = [s.stats for s in steps if s.kind == "model" and s.stats]
    tools = [s for s in steps if s.kind == "tool"]
    stats: dict[str, float] = {"ms": total_ms, "model_calls": len(calls), "tool_calls": len(tools)}
    if first_text_ms is not None:
        stats["first_text_ms"] = first_text_ms
    if calls and "ttft_ms" in calls[0]:
        stats["ttft_ms"] = calls[0]["ttft_ms"]
    for key in ("input_tokens", "output_tokens", "eval_ms", "prompt_eval_ms", "load_ms", "cost_usd"):
        values = [c[key] for c in calls if key in c]
        if values:
            stats[key] = sum(values)
    stats["model_ms"] = sum(c.get("call_ms", 0) for c in calls)
    stats["tool_ms"] = sum(s.ms or 0 for s in tools)
    if stats.get("eval_ms") and "output_tokens" in stats:
        stats["tokens_per_s"] = round(stats["output_tokens"] / stats["eval_ms"] * 1000, 1)
    return stats


# MARK: - Chat


class Chat:
    """The threads and their written turns.

    `call_active` says whether a Watch call is open (summaries wait for it);
    `call_threads` gives the threads whose call is ringing or open, as `{thread id: "ringing" | "live"}`.

    `prime_chat` and `prime_voice` (blocking) have Ollama cache chat's prompt
    and a call's prompt (`warmup.prime_agent`); without them nothing is primed.
    """

    def __init__(
        self,
        store: ChatStore,
        settings: ToolSettingsStore,
        parts: Callable[[ToolSettings], AgentParts] | None,
        call_active: Callable[[], bool] = lambda: False,
        call_threads: Callable[[], dict[int, str]] = dict,
        tracer: Tracer | None = None,
        profile_name: str = "",
        prompt: str | None = None,
        clock: Callable[[], float] = time.time,
        prime_chat: Callable[[ToolSettings], None] | None = None,
        prime_voice: Callable[[ToolSettings], None] | None = None,
    ):
        self.store = store
        self._settings = settings
        self._parts = parts
        self._call_active = call_active
        self.call_threads = call_threads
        self._tracer = tracer
        self._traces: TurnTraces = tracer.session(CHAT_SESSION, profile_name) if tracer is not None else NO_TRACES
        self._prompt = prompt
        self._clock = clock
        self._memory: dict[str, Any] = {}
        self.running: TurnRun | None = None
        self._summarizer: asyncio.Task | None = None
        self._prime_chat = prime_chat
        self._prime_voice = prime_voice
        self._chat_cached_at: float | None = None
        self._warming: asyncio.Task | None = None
        self._rewarm: asyncio.Task | None = None

    @property
    def available(self) -> bool:
        return self._parts is not None

    def now_ms(self) -> int:
        return round(self._clock() * 1000)

    # MARK: Lifecycle

    def start(self):
        """Closes turns a restart cut off and starts the summarizer. Only a running server calls this."""
        closed = self.store.close_unfinished_turns(self.now_ms()) if self.store.path.exists() else 0
        if closed:
            logger.info(f"Chat: {closed} turn(s) cut off by a restart")
        if self.available and self._summarizer is None:
            self._summarizer = asyncio.create_task(self._summarize_loop())

    async def close(self):
        for task in (self._summarizer, self._warming, self._rewarm, self.running.task if self.running else None):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._summarizer = None

    # MARK: Turns

    async def send(self, text: str, thread_id: int | None = None) -> TurnRun:
        """Saves the message, in `thread_id` or a new thread, and starts its turn.

        Raises `ChatBusy` while a turn runs, `ThreadOnCall` while the thread's call rings or is open, and
        `ThreadNotFound` for an unknown thread.
        """
        if not self.available:
            raise ChatUnavailable
        if self.running is not None:
            raise ChatBusy
        if thread_id is not None and thread_id in self.call_threads():
            raise ThreadOnCall
        if thread_id is not None and await asyncio.to_thread(self.store.thread, thread_id) is None:
            raise ThreadNotFound
        started_ms = self.now_ms()
        # Claimed before the first await that writes, so a second message waits its turn.
        self.running = TurnRun(0, thread_id or 0)
        try:
            if thread_id is None:
                thread_id = await asyncio.to_thread(self.store.create_thread, "chat", started_ms)
            turn_id = await asyncio.to_thread(self.store.start_turn, thread_id, started_ms)
            run = self.running = TurnRun(turn_id, thread_id)
            user = await asyncio.to_thread(
                self.store.add_message, thread_id, "user", text, started_ms, turn_id, "typed"
            )
        except BaseException:
            self.running = None
            raise
        run.emit("user", {"message": user})
        run.task = asyncio.create_task(self._turn(run, text))
        return run

    async def stop(self) -> bool:
        """Stops the running turn; what it did so far is kept. Whether one was running."""
        run = self.running
        if run is None or run.task is None or run.task.done():
            return False
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        return True

    async def _turn(self, run: TurnRun, text: str):
        try:
            await self._run_turn(run, text)
        finally:
            self.running = None
            run.finish()

    async def _run_turn(self, run: TurnRun, text: str):
        assert self._parts is not None
        started = time.monotonic()
        snapshot = self._settings.current
        parts = self._parts(snapshot)
        zone = snapshot.zone() or datetime.now().astimezone().tzinfo

        def note(at_ms: int) -> BaseMessage:
            return convert_to_messages([time_note(datetime.fromtimestamp(at_ms / 1000, zone))])[0]

        history = await asyncio.to_thread(self.store.history, run.thread_id, HISTORY_CHARS, HISTORY_TURNS, note)
        messages = [*history, note(self.now_ms()), HumanMessage(text)]
        recorder = StepRecorder(run.emit)
        marker = SpeechMarker()
        turn_steps = TurnSteps()
        agent = build_agent(
            parts.model,
            parts.tools,
            agent_prompt(self._system_prompt(), parts.tools, parts.hints),
            read_only_tools=parts.read_only,
            tool_timeout_seconds=parts.tool_timeout_seconds,
            max_model_calls=parts.max_model_calls,
            report=_no_report,
            may_retry_model=lambda _e: not marker.spoke,
            default_hint=RESULT_HINT,
            observer=recorder,
        )
        context = AgentContext(
            model=parts.model, trace_link=self._traces.link, settings=snapshot, memory=self._memory
        )
        if self._tracer is not None:
            self._tracer.connect_soon()
        reply: list[str] = []
        final: list | None = None
        trace: str | None = None
        exchange: list = []
        with self._traces.turn() as span:
            span.inputs(text)
            trace = self._traces.link()
            try:
                async for event in agent.astream_events(
                    {"messages": messages}, {"callbacks": [marker]}, version="v2", context=context
                ):
                    recorder.event(event)
                    turn_steps.event(event)
                    if event["event"] == "on_chain_end":
                        final = _longest_messages(event, final)
                    elif piece := spoken_text(event):
                        if recorder.first_text_at is None:
                            recorder.first_text_at = time.monotonic()
                        reply.append(piece)
                        run.emit("text", {"text": piece})
            except asyncio.CancelledError:
                # Stop: the tools that finished stay in the thread, so the next turn does not run them again.
                if (task := asyncio.current_task()) is not None:
                    task.uncancel()
                recorder.stop_open()
                exchange = turn_steps.exchange()
                outcome = STOPPED
            except Exception as e:  # noqa: BLE001 - a failed turn is saved as such; chat goes on
                # The text can quote model output, so only the type is logged.
                logger.warning(f"Chat turn failed ({type(e).__name__})")
                outcome = f"error:{type(e).__name__}"
                span.outcome(outcome, error=True)
            else:
                outcome = "answered" if reply else "no_answer"
                span.outcome(outcome)
                exchange = tool_exchange(messages, final or [])
            if outcome != STOPPED and not reply:
                reply.append(NO_ANSWER_LINE)
            span.stages([s.stats for s in recorder.steps if s.kind == "model" and s.stats])
            span.outputs("".join(reply))
        total_ms = round((time.monotonic() - started) * 1000)
        first_ms = round((recorder.first_text_at - started) * 1000) if recorder.first_text_at else None
        stats = turn_stats(recorder.steps, total_ms, first_ms)
        await asyncio.to_thread(
            self.store.finish_turn, run.turn_id, self.now_ms(), outcome, stats, trace,
            convert_to_openai_messages(exchange) if exchange else [], recorder.steps,
        )  # fmt: skip
        message = await asyncio.to_thread(
            self.store.add_message, run.thread_id, "assistant", "".join(reply), self.now_ms(), run.turn_id, "typed"
        )
        page = await asyncio.to_thread(self.store.page, run.thread_id, around=message["id"], limit=1)
        run.emit("done", {"message": page["messages"][0] if page["messages"] else message})
        self._used_model()

    def _system_prompt(self) -> str:
        if self._prompt is None:
            self._prompt = CHAT_PROMPT_FILE.read_text().strip()
        return self._prompt

    # MARK: Prompt cache

    def warm_soon(self):
        """Primes chat's prompt in the background when the page opens, unless chat used the model lately."""
        if self._prime_chat is None or not self.available or not self._quiet() or self._warming is not None:
            return
        if self._chat_cached_at is not None and self._clock() - self._chat_cached_at < CHAT_WARM_FRESH_SECONDS:
            return
        self._warming = asyncio.create_task(self._warm_chat())

    async def _warm_chat(self):
        assert self._prime_chat is not None
        try:
            await asyncio.to_thread(self._prime_chat, self._settings.current)
        except Exception as e:  # noqa: BLE001 - the first turn only reads the prompt itself
            logger.warning(f"Chat: prompt not primed ({type(e).__name__})")
        finally:
            self._warming = None
        self._used_model()

    def _used_model(self):
        """Chat's prompt is now cached; a call's is primed again once chat has been quiet a while."""
        self._chat_cached_at = self._clock()
        if self._prime_voice is None:
            return
        if self._rewarm is not None:
            self._rewarm.cancel()
        self._rewarm = asyncio.create_task(self._rewarm_voice())

    async def _rewarm_voice(self):
        assert self._prime_voice is not None
        await asyncio.sleep(VOICE_REWARM_SECONDS)
        # A call open now caches its own prompt; a turn running now starts the wait again when it ends.
        if not self._quiet():
            return
        try:
            await asyncio.to_thread(self._prime_voice, self._settings.current)
        except Exception as e:  # noqa: BLE001 - the next call only reads its prompt itself
            logger.warning(f"Chat: call prompt not primed again ({type(e).__name__})")
            return
        self._chat_cached_at = None

    # MARK: Summaries

    def _quiet(self) -> bool:
        return self.running is None and not self._call_active()

    async def _summarize_loop(self):
        while True:
            await asyncio.sleep(SUMMARY_POLL_SECONDS)
            try:
                await self.summarize_due()
            except Exception as e:  # noqa: BLE001 - summaries are best effort; the loop goes on
                logger.warning(f"Chat summaries failed ({type(e).__name__})")

    async def summarize_due(self) -> int:
        """Summarizes the quiet threads while no call or turn is running. How many it summarized."""
        if self._parts is None or not self._quiet():
            return 0
        due = await asyncio.to_thread(self.store.threads_due, self.now_ms(), QUIET_MS, SUMMARY_ATTEMPTS)
        done = 0
        for thread in due:
            if not self._quiet():
                break
            if thread.id in self.call_threads():
                continue
            if await self._summarize(thread):
                done += 1
        if due:
            self._used_model()
        return done

    async def _summarize(self, thread: Thread) -> bool:
        assert self._parts is not None
        lines = await asyncio.to_thread(self.store.thread_lines, thread.id)
        text = transcript(lines)
        try:
            answer = await asyncio.wait_for(
                structured(self._parts(self._settings.current).model, ThreadSummary, SUMMARY_INSTRUCTIONS, text),
                SUMMARY_TIMEOUT_SECONDS,
            )
        except Exception as e:  # noqa: BLE001 - tried again later, up to SUMMARY_ATTEMPTS
            logger.warning(f"Chat summary failed ({type(e).__name__})")
            await asyncio.to_thread(self.store.summary_failed, thread.id)
            return False
        await asyncio.to_thread(self.store.save_summary, thread.id, answer.title.strip(), answer.summary.strip())
        eluvix = resolve_eluvix(os.environ, self._settings.current)
        if eluvix.configured and eluvix.memory_on:
            await sync_thread_summary_to_eluvix(
                eluvix, thread.id, thread.origin, answer.title.strip(), answer.summary.strip()
            )
        return True

    # MARK: Contents

    def contents(self, zone: ZoneInfo) -> list[dict[str, Any]]:
        running = self.running.thread_id if self.running is not None else None
        return contents(self.store.threads(), zone, self.now_ms(), self.call_threads(), running)

    def entry(self, thread: Thread) -> dict[str, Any]:
        running = self.running.thread_id if self.running is not None else None
        return thread_entry(thread, self.now_ms(), self.call_threads(), running)


async def _no_report(_name: str, _outcome: str, _ms: int):
    """Chat reports tool calls as steps (`StepRecorder`), not as timeline events."""


# MARK: - Summaries


class ThreadSummary(BaseModel):
    """One entry of the contents."""

    title: str = Field(description="At most six words naming what the conversation was about.", max_length=80)
    summary: str = Field(description="One short sentence: what was asked and what was done or found.", max_length=300)


def transcript(lines: list[tuple[str, str]]) -> str:
    """A thread's words for the summarizer; a long one keeps its start and its end."""
    text = "\n".join(f"{'User' if role == 'user' else 'WatchTalk'}: {words}" for role, words in lines)
    if len(text) <= SUMMARY_INPUT_CHARS:
        return text
    head = SUMMARY_INPUT_CHARS // 3
    return text[:head] + "\n…\n" + text[-(SUMMARY_INPUT_CHARS - head) :]


# MARK: - Contents


def contents(
    threads: list[Thread], zone: ZoneInfo, now_ms: int, calls: dict[int, str], running: int | None = None
) -> list[dict[str, Any]]:
    """Threads by month and by week (Monday to Sunday) of their last message, in the owner's zone, newest first."""
    months: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for thread in sorted(threads, key=lambda t: (t.updated_ms, t.id), reverse=True):
        local = datetime.fromtimestamp(thread.updated_ms / 1000, zone).date()
        month = local.strftime("%Y-%m")
        week = (local - timedelta(days=local.weekday())).isoformat()
        months.setdefault(month, {}).setdefault(week, []).append(thread_entry(thread, now_ms, calls, running))
    return [
        {"month": month, "weeks": [{"week": week, "threads": entries} for week, entries in weeks.items()]}
        for month, weeks in months.items()
    ]


def thread_entry(thread: Thread, now_ms: int, calls: dict[int, str], running: int | None = None) -> dict[str, Any]:
    """A thread as the page lists it. `state`: done, live (recent, a call or a turn going), pending (its summary is
    due), failed (none could be made). `call`: "ringing" or "live" while its call is."""
    call = calls.get(thread.id)
    if call is not None or thread.id == running or (thread.status == "open" and now_ms - thread.updated_ms <= QUIET_MS):
        state = "live"
    elif thread.status == "done":
        state = "done"
    elif thread.status == "failed" and thread.title is None:
        state = "failed"
    else:
        state = "pending" if thread.title is None else "done"
    return {
        "id": thread.id, "origin": thread.origin, "caller": thread.caller, "started": iso(thread.started_ms),
        "updated": iso(thread.updated_ms), "count": thread.count, "title": thread.title, "summary": thread.summary,
        "opening": thread.opening, "state": state, "call": call,
    }  # fmt: skip


def event_text(name: str, data: dict[str, Any]) -> str:
    """One server-sent event; `ping` is a comment line."""
    if name == "ping":
        return ": ping\n\n"
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"

