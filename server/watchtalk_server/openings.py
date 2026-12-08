"""A ring's or call back's first line, written and spoken before the call connects (SPEC section 6.17).

A ring with a reason, and the voicemail a missed one leaves, already say what
the call will be about. The server writes the agent's first line from that
with the agent's model, speaks it with the profile's TTS in the voice of the
next call, and keeps it until the call. The session that answers the ring or
calls back plays it at once, as the agent's turn, instead of waiting for the
model and the TTS after it connects (about 2 s). The Watch can fetch it while
it rings, or before a call back, and play it itself as the call's audio
starts.

```text
[ring sent / voicemail left] -> write (agent model, no tools) -> speak (TTS) -> keep (key, voice)
[session.ready] -> context += opening notes + line -> SpeakAcknowledgmentFrame(PCM)
[GET /calls/{id}/opening | /voicemails/{id}/opening] -> WAV (202 while it is prepared)
```

A line that is missing, failed or not ready in time leaves the call as
before: the model writes the opening once the call connects. Only keys,
counts and durations are logged; never the reason or the line.
"""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from loguru import logger

from watchtalk_server.config import AGENT_SERVICE, Profile
from watchtalk_server.pipelines import Opening
from watchtalk_server.voicemail import clean_transcript, speak_with_profile

# MARK: - Constants

# A ring is answered within its 30 s on the Watch, or becomes a voicemail with its own line.
RING_SECONDS = 2 * 60
# The most lines kept: eight voicemails and a few rings.
MAX_OPENINGS = 12
WRITE_TIMEOUT_SECONDS = 30
# How long a session that connected before its line was ready waits for it.
WAIT_SECONDS = 6.0

WriteOpening = Callable[[Profile, Opening], Awaitable[str]]
Speak = Callable[[Profile, Mapping[str, str], str | None, str], Awaitable[bytes]]

# MARK: - Keys


def ring_key(call_id: str) -> str:
    return f"ring:{call_id}"


def voicemail_key(voicemail_id: str) -> str:
    return f"voicemail:{voicemail_id}"


# MARK: - Writing


def prepared(opening: Opening) -> Opening:
    """The opening as the model writes it ahead: it never greets, whether the acknowledgment plays first or not."""
    copy = Opening(list(opening.messages), opening.instruction, opening.check_in)
    copy.after_acknowledgment()
    return copy


async def write_with_agent_model(profile: Profile, opening: Opening) -> str:
    """The line from the profile's agent model, without tools, as the call's first model turn would write it.

    Empty for a profile without an agent model: such a call writes its opening live.
    """
    llm = profile.section("llm")
    if profile.kind != "pipeline" or llm.get("service") != AGENT_SERVICE:
        return ""
    from langchain_core.messages import SystemMessage, convert_to_messages

    from watchtalk_server.pipelines import agent_model

    messages = [*opening.messages, {"role": "developer", "content": opening.instruction}]
    message = await asyncio.wait_for(
        agent_model(profile).ainvoke([SystemMessage(profile.system_prompt), *convert_to_messages(messages)]),
        WRITE_TIMEOUT_SECONDS,
    )
    return message.text if isinstance(message.text, str) else ""


# MARK: - Openings


@dataclass
class PreparedLine:
    """The agent's first line: its words, the voice it was spoken in, and the audio (24 kHz mono PCM16)."""

    text: str
    voice: str | None
    pcm: bytes


@dataclass
class _Entry:
    task: asyncio.Task
    expires: float


class Openings:
    """Prepares and keeps the first line of each ring and voicemail, one at a time.

    Needs a profile whose pipeline plays prepared audio (`acknowledgment` on,
    section 8.3); otherwise nothing is prepared and every call writes its
    opening live.
    """

    def __init__(
        self,
        profile: Profile,
        env: Mapping[str, str] | None = None,
        write: WriteOpening = write_with_agent_model,
        speak: Speak = speak_with_profile,
        clock=time.time,
    ):
        self._profile = profile
        self._env = os.environ if env is None else env
        self._write = write
        self._speak = speak
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        # The model and the TTS take one line at a time, oldest first.
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return self._profile.acknowledgment

    def prepare(self, key: str, opening: Opening, voice: str | None, lifetime: float):
        """Starts preparing the line for `key` in `voice`. Needs a running event loop."""
        if not self.available:
            return
        self._sweep()
        self.discard(key)
        task = asyncio.create_task(self._prepare(key, prepared(opening), self._profile.choose_voice(voice)))
        self._entries[key] = _Entry(task, self._clock() + lifetime)
        for oldest in sorted(self._entries, key=lambda k: self._entries[k].expires)[: -MAX_OPENINGS]:
            self.discard(oldest)

    def has(self, key: str | None) -> bool:
        """A line for `key` is ready or being prepared."""
        self._sweep()
        entry = self._entries.get(key) if key is not None else None
        return entry is not None and (not entry.task.done() or _result(entry.task) is not None)

    def ready(self, key: str) -> PreparedLine | None:
        """The line for `key` if it is ready now."""
        self._sweep()
        entry = self._entries.get(key)
        return _result(entry.task) if entry is not None and entry.task.done() else None

    def speak_in(self, key: str, voice: str) -> bool:
        """The Watch asked for the line in another voice than it was spoken in: speak its words again in `voice`.

        True while that runs (the Watch asks again); False for no line or a voice not offered. The server's
        voice for the next line comes from the last call, which a restart forgets.
        """
        line = self.ready(key)
        entry = self._entries.get(key)
        if line is None or entry is None or not self._profile.offers_voice(voice):
            return False
        if line.voice == voice:
            return False
        entry.task = asyncio.create_task(self._respeak(key, line, voice))
        return True

    def preparing(self, key: str) -> bool:
        entry = self._entries.get(key)
        return entry is not None and not entry.task.done()

    async def take(self, key: str, timeout: float = WAIT_SECONDS) -> PreparedLine | None:
        """The line for `key`, waiting up to `timeout` for one being prepared; it is used up either way."""
        self._sweep()
        entry = self._entries.pop(key, None)
        if entry is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(entry.task), timeout)
        except TimeoutError:
            logger.info(f"Opening {key}: not ready in {timeout:.0f} s; written live")
            entry.task.cancel()
            return None

    def discard(self, key: str):
        entry = self._entries.pop(key, None)
        if entry is not None and not entry.task.done():
            entry.task.cancel()

    def close(self):
        for key in list(self._entries):
            self.discard(key)

    def _sweep(self):
        now = self._clock()
        for key in [k for k, e in self._entries.items() if e.expires <= now]:
            self.discard(key)

    async def _respeak(self, key: str, line: PreparedLine, voice: str) -> PreparedLine | None:
        async with self._lock:
            try:
                pcm = await self._speak(self._profile, self._env, voice, line.text)
            except Exception as e:
                logger.warning(f"Opening {key}: not spoken again ({type(e).__name__})")
                return line
            logger.info(f"Opening {key}: spoken again in the Watch's voice")
            return PreparedLine(line.text, voice, pcm) if pcm else line

    async def _prepare(self, key: str, opening: Opening, voice: str | None) -> PreparedLine | None:
        async with self._lock:
            started = time.monotonic()
            try:
                text = clean_transcript(await self._write(self._profile, opening))
            except Exception as e:
                logger.warning(f"Opening {key}: not written ({type(e).__name__})")
                return None
            if not text:
                return None
            try:
                pcm = await self._speak(self._profile, self._env, voice, text)
            except Exception as e:
                logger.warning(f"Opening {key}: not spoken ({type(e).__name__})")
                return None
            if not pcm:
                return None
            logger.info(f"Opening {key}: ready in {time.monotonic() - started:.1f} s")
            return PreparedLine(text, voice, pcm)


def _result(task: asyncio.Task) -> PreparedLine | None:
    """A finished task's line; None when it failed or was cancelled."""
    if task.cancelled() or task.exception() is not None:
        return None
    return task.result()
