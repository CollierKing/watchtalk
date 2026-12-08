"""Watch calls as chat threads: what was said on a call, its steps, and when it started and ended.

Each call is a thread of its own, except a call back about a voicemail,
which goes on in the voicemail's thread, and a call the web app's "Call me"
rang, which goes on in the thread it was rung from. Any of them can be
continued in writing afterwards (`chat.py`).

```text
[session starts]  -> CallThreads.open() -> CallLog (the thread is made with its first words)
[agent turn]      -> CallLog.begin(user words) -> VoiceTurn: steps -> finish(outcome, reply, exchange)
[prepared line]   -> CallLog.said(line)
[session ends]    -> CallLog.ended() -> "call_ended" event
[ring missed]     -> CallThreads.missed(thread) | CallThreads.voicemail(voicemail) -> thread
["Call me"]       -> thread_opening(thread history) -> ring -> answered: the call's turns go into that thread
```

Each call's writes go through one chain of tasks, in order and off the
event loop; a failed write is logged by its type and the call goes on.
Only ids are logged, never words.
"""

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from langchain_core.messages import BaseMessage, convert_to_openai_messages
from loguru import logger

from watchtalk_server.agent import BARGE_IN
from watchtalk_server.chat import StepRecorder, turn_stats
from watchtalk_server.chat_store import ChatStore
from watchtalk_server.pipelines import Opening

if TYPE_CHECKING:
    from watchtalk_server.voicemail import Voicemail

# MARK: - Constants

# What a call rung from a thread starts with: the thread's newest turns, fewer than chat sends, so the
# call's first reply does not read a long prompt.
CALL_HISTORY_CHARS = 8_000
CALL_HISTORY_TURNS = 12
# A ring nobody answered or reported is forgotten after this long (the Watch rings for 30 s).
RINGING_SECONDS = 90
THREAD_NOTE = (
    "The conversation above was written in the chat. The user asked you to call them so they can go on "
    "talking instead."
)
THREAD_GREETING = (
    "The user answered your call. In one short sentence, pick up where the chat left off, then let them talk. "
    "Do not greet them again or go over the whole chat."
)
# The ring's reason, which only a missed ring would use; a missed "Call me" leaves no voicemail.
THREAD_REASON = "The user asked you to call them from the chat."
# Event messages in a thread (`chat_store`): the page shows them between the words.
CALL_STARTED = "call_started"
CALL_ENDED = "call_ended"
MISSED = "missed_call"
# How a call started, in its `call_started` event: the Watch called, WatchTalk rang, a call back, or "Call me".
CALL_ORIGINS = {"watch": "watch", "ring": "ring", "callback": "voicemail", "thread": "chat"}

# MARK: - Openings


def thread_opening(history: list[BaseMessage]) -> Opening:
    """The context of a call rung from a thread: its newest turns, then why WatchTalk is calling."""
    return Opening(
        messages=[*convert_to_openai_messages(history), {"role": "developer", "content": THREAD_NOTE}],
        instruction=THREAD_GREETING,
    )


# MARK: - CallThreads


class CallThreads:
    """The calls going on and the "Call me" rings waiting for an answer, with the threads they write to."""

    def __init__(self, store: ChatStore, clock: Callable[[], float] = time.time):
        self.store = store
        self._clock = clock
        self._live: dict[str, CallLog] = {}
        self._ringing: dict[str, tuple[int, float]] = {}

    def now_ms(self) -> int:
        return round(self._clock() * 1000)

    def states(self) -> dict[int, str]:
        """`{thread id: "ringing" | "live"}` for the threads whose call rings or is open."""
        now = self._clock()
        self._ringing = {k: v for k, v in self._ringing.items() if v[1] > now}
        states = {thread_id: "ringing" for thread_id, _ in self._ringing.values()}
        for log in self._live.values():
            if log.thread_id is not None:
                states[log.thread_id] = "live"
        return states

    # MARK: Calls

    def open(self, session_id: str, origin: str, thread_id: int | None = None, caller: str | None = None) -> "CallLog":
        """A call that writes to `thread_id`, or to a new thread made with its first words."""
        log = CallLog(self, session_id, origin, thread_id, caller)
        self._live[session_id] = log
        return log

    def _closed(self, session_id: str):
        self._live.pop(session_id, None)

    # MARK: Rings

    def ringing(self, call_id: str, thread_id: int):
        self._ringing[call_id] = (thread_id, self._clock() + RINGING_SECONDS)

    def rang(self, call_id: str | None):
        """The ring was answered or missed."""
        if call_id is not None:
            self._ringing.pop(call_id, None)

    async def missed(self, thread_id: int):
        """A "Call me" nobody answered: a note in its thread, and no voicemail."""
        await _write(self.store.add_message, thread_id, "event", MISSED, self.now_ms(), meta={"from": "thread"})

    async def voicemail(self, voicemail: "Voicemail", caller: str | None) -> int | None:
        """The thread of a missed ring's voicemail, which its call back goes on in."""
        return await _write(self.voicemail_thread, voicemail, caller)

    def voicemail_thread(self, voicemail: "Voicemail", caller: str | None = None) -> int:
        """Blocking. The voicemail's thread, made now when it has none (a voicemail an older server left)."""
        found = self.store.thread_for("voicemail_id", voicemail.id)
        if found is not None:
            return found
        at_ms = round(voicemail.created_at * 1000)
        thread_id = self.store.create_thread("voicemail", at_ms, caller)
        self.store.add_message(
            thread_id, "event", MISSED, at_ms, meta={"voicemail_id": voicemail.id, "call_id": voicemail.call_id}
        )
        self.store.add_message(thread_id, "assistant", voicemail.transcript, at_ms, source="voicemail")
        return thread_id


async def _write(work: Callable[..., Any], *args, **kwargs) -> Any:
    try:
        return await asyncio.to_thread(work, *args, **kwargs)
    except Exception as e:  # noqa: BLE001 - a thread that misses a line never stops a call
        logger.warning(f"Call thread not written ({type(e).__name__})")
        return None


# MARK: - CallLog


class CallLog:
    """One call's writes to its thread, in order. The thread, when the call has none yet, is made with the
    call's first words, so a call where nothing was said leaves no thread."""

    def __init__(self, calls: CallThreads, session_id: str, origin: str, thread_id: int | None, caller: str | None):
        self._calls = calls
        self.store = calls.store
        self.session_id = session_id
        self.origin = origin
        self.thread_id = thread_id
        self.caller = caller
        self.started_ms = calls.now_ms()
        # User messages the call's context starts with (a thread's, for "Call me"): already in the thread.
        self.seeded_users = 0
        self._start_recorded = False
        self._tail: asyncio.Task | None = None

    def now_ms(self) -> int:
        return self._calls.now_ms()

    def connected(self):
        """The call is up: its time starts now."""
        self.started_ms = self.now_ms()

    def said(self, text: str):
        """A line WatchTalk said with no one asking: a ring's or call back's prepared opening."""
        at = self.now_ms()
        self._queue(lambda: self.store.add_message(self._thread(), "assistant", text, at, source="spoken"))

    def begin(self, words: str | None) -> "VoiceTurn":
        """An agent turn answering `words` (None: the agent speaks first)."""
        return VoiceTurn(self, words)

    def ended(self, ended_by: str):
        """The call ended. Its thread notes it when the call said anything."""
        self._calls._closed(self.session_id)
        at = self.now_ms()

        def write():
            if self._start_recorded:
                meta = {"session_id": self.session_id, "duration_s": round((at - self.started_ms) / 1000), "ended_by": ended_by}
                self.store.add_message(self.thread_id, "event", CALL_ENDED, at, meta=meta)

        self._queue(write)

    async def drain(self):
        """Waits for the writes queued so far."""
        if self._tail is not None:
            await asyncio.gather(self._tail, return_exceptions=True)

    def _thread(self) -> int:
        """Blocking, in the chain: the thread, with the call's start noted before its first words."""
        if self.thread_id is None:
            self.thread_id = self.store.create_thread(CALL_ORIGINS.get(self.origin, "watch"), self.started_ms, self.caller)
        if not self._start_recorded:
            self._start_recorded = True
            meta = {"session_id": self.session_id, "origin": self.origin, "caller": self.caller}
            self.store.add_message(self.thread_id, "event", CALL_STARTED, self.started_ms, meta=meta)
        return self.thread_id

    def _queue(self, work: Callable[[], Any]):
        previous = self._tail

        async def run():
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            await _write(work)

        self._tail = asyncio.create_task(run())


# MARK: - VoiceTurn


class VoiceTurn:
    """One agent turn of a call: the user's words, the steps as they happen (`agent.ToolObserver` for tools),
    and the reply with its numbers once it ends."""

    def __init__(self, log: CallLog, words: str | None, clock: Callable[[], float] = time.monotonic):
        self._log = log
        self._clock = clock
        self._started = clock()
        self._started_ms = log.now_ms()
        self.recorder = StepRecorder(lambda _name, _data: None, clock)
        self._turn_id: int | None = None

        def start():
            thread_id = log._thread()
            self._turn_id = log.store.start_turn(thread_id, self._started_ms)
            if words:
                log.store.add_message(thread_id, "user", words, self._started_ms, self._turn_id, "spoken")

        log._queue(start)

    def event(self, event: dict[str, Any]):
        self.recorder.event(event)

    def first_text(self):
        if self.recorder.first_text_at is None:
            self.recorder.first_text_at = self._clock()

    def started(self, call: dict[str, Any]):
        self.recorder.started(call)

    async def finished(self, call: dict[str, Any], outcome: str, ms: int, text: str):
        await self.recorder.finished(call, outcome, ms, text)

    def finish(self, outcome: str, reply: str, exchange: list[BaseMessage], trace: str | None = None):
        """Saves how the turn went and what WatchTalk said (cut off where the user spoke over it)."""
        if outcome == BARGE_IN:
            self.recorder.stop_open()
        total_ms = round((self._clock() - self._started) * 1000)
        first = self.recorder.first_text_at
        stats = turn_stats(self.recorder.steps, total_ms, round((first - self._started) * 1000) if first else None)
        steps = list(self.recorder.steps)
        ended_ms = self._log.now_ms()
        sent = convert_to_openai_messages(exchange) if exchange else []

        def write():
            if self._turn_id is None:
                return
            self._log.store.finish_turn(self._turn_id, ended_ms, outcome, stats, trace, sent, steps)
            if reply or steps:
                self._log.store.add_message(
                    self._log._thread(), "assistant", reply, ended_ms, self._turn_id, "spoken"
                )

        self._log._queue(write)
