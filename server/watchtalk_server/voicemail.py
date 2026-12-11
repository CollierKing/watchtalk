"""Voicemail for an unanswered ring, and calling back with its context (SPEC section 6.14).

A ring sent with a reason (`POST /calls {"reason"}`) that the wearer declines
or lets ring out becomes one short voicemail: the agent's model writes it
from the reason, the profile's TTS speaks it, and an alert push tells the
Watch. The Watch fetches the waiting voicemails over HTTPS between calls,
plays one, and calls back with `options.voicemail_id`; that session starts
with its reason and voicemail in the agent's context. Up to eight wait at
once; calling back or deleting one leaves the others.

```text
[missed ring + reason] -> write (agent model) -> speak (TTS) -> store (up to 8, 24 h each) -> alert push
[session.start voicemail_id] -> Opening: note + voicemail as the agent's turn -> greeting -> delete that one
```

Only ids, counts, and durations are logged; never the reason or the transcript.
"""

import asyncio
import io
import json
import os
import re
import threading
import time
import uuid
import wave
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from loguru import logger

from watchtalk_server import protocol
from watchtalk_server.config import AGENT_SERVICE, Profile
from watchtalk_server.pipelines import Opening
from watchtalk_server.push import PendingRing, Ringer

# MARK: - Constants

DEFAULT_STORE = Path.home() / ".local" / "state" / "watchtalk" / "voicemail"
VOICEMAIL_SECONDS = 24 * 60 * 60
# the most voicemails kept waiting; a newer one past this drops the oldest.
MAX_VOICEMAILS = 8
MAX_REASON_LENGTH = 500
MAX_WORDS = 40
PREVIEW_CHARACTERS = 40
# Each voicemail's notification has its own collapse id, so a newer one no longer replaces it.
COLLAPSE_PREFIX = "watchtalk-voicemail-"
NOTIFICATION_TITLE = "Missed call"
WRITE_TIMEOUT_SECONDS = 30
# The `fake` profile's voicemail: a chime this long.
FAKE_SECONDS = 1.0

WRITE_INSTRUCTION = (
    "You just called the user and they did not answer. Leave them a voicemail of at most {words} words "
    "for this reason: {reason}\nReply with only the words to speak: no greeting line, quotes, or notes."
)
# The callback's context (section 6.14), and the instruction for the agent's first line.
# `{when}` is when the missed call rang: a call back can come after midnight, when "today" in the reason
# means the day before.
CALLBACK_NOTE = (
    "You called the user at {when} because: {reason}. They missed it; you left the voicemail below. "
    "They are calling back."
)
CALLBACK_GREETING = (
    "The user is calling back about your voicemail. Acknowledge that in one short sentence, "
    "then let them answer."
)
RING_NOTE = "You are calling the user because: {reason}."
RING_GREETING = "The user answered your call. Tell them why you called in one or two short sentences."

Write = Callable[[Profile, str], Awaitable[str]]
Speak = Callable[[Profile, Mapping[str, str], str | None, str], Awaitable[bytes]]


# MARK: - Text


def valid_reason(value: object) -> bool:
    """A ring reason: a string of 1 to 500 characters with some text."""
    return isinstance(value, str) and 0 < len(value) <= MAX_REASON_LENGTH and bool(value.strip())


def preview(transcript: str) -> str:
    """The notification body: at most 40 characters, cut at a word boundary, plus `…`."""
    text = " ".join(transcript.split())
    if len(text) <= PREVIEW_CHARACTERS:
        return text
    # One character past the limit, so a word that ends exactly at it is kept.
    cut = text[: PREVIEW_CHARACTERS + 1]
    cut = cut.rsplit(" ", 1)[0] if " " in cut else text[:PREVIEW_CHARACTERS]
    return f"{cut.rstrip(' ,;:.-')}…"


def clean_transcript(text: str) -> str:
    """The model's voicemail as spoken text: one line, no wrapping quotes, at most `MAX_WORDS` words."""
    words = text.strip().strip('"“”').split()
    return " ".join(words[:MAX_WORDS])


def collapse_id(voicemail: "Voicemail") -> str:
    """The alert push's `apns-collapse-id`: one per voicemail (at most 64 bytes)."""
    return f"{COLLAPSE_PREFIX}{voicemail.id}"


def ring_opening(reason: str) -> Opening:
    """The opening of a session that answers a ring sent with a reason."""
    return Opening(
        messages=[{"role": "developer", "content": RING_NOTE.format(reason=reason)}],
        instruction=RING_GREETING,
    )


def callback_opening(voicemail: "Voicemail", zone: tzinfo | None = None) -> Opening:
    """The opening of a session that calls back about `voicemail`; its time in `zone`, else the server's."""
    rang = datetime.fromtimestamp(voicemail.created_at, zone) if zone else datetime.fromtimestamp(voicemail.created_at).astimezone()
    when = rang.strftime("%H:%M on %A %d %B %Y")
    return Opening(
        messages=[
            {"role": "developer", "content": CALLBACK_NOTE.format(when=when, reason=voicemail.reason)},
            {"role": "assistant", "content": voicemail.transcript},
        ],
        instruction=CALLBACK_GREETING,
    )


# MARK: - Voicemail


@dataclass
class Voicemail:
    """One voicemail. `created_at` is Unix time."""

    id: str
    call_id: str
    reason: str
    transcript: str
    created_at: float
    has_audio: bool = False
    duration_s: float | None = None
    # The scheduled check-in its ring was about, carried into the call back.
    check_in: str | None = None

    @property
    def expires_at(self) -> float:
        return self.created_at + VOICEMAIL_SECONDS

    def summary(self) -> dict:
        """One voicemail in `GET /voicemails` and `GET /voicemail`."""
        created = datetime.fromtimestamp(self.created_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "id": self.id,
            "transcript": self.transcript,
            "created_at": created,
            "has_audio": self.has_audio,
            "duration_s": self.duration_s,
        }


# MARK: - Store


class VoicemailStore:
    """Up to `MAX_VOICEMAILS` voicemails in a private folder: `<id>.json` and `<id>.wav` each (0700 / 0600).

    Ids reach the file system only from the store's own index, never from a request.
    """

    LEGACY_NAME = "voicemail"

    def __init__(self, root: Path, clock=time.time):
        self.root = root
        self._clock = clock
        self._lock = threading.Lock()
        self._voicemails: dict[str, Voicemail] = {}
        self._load()

    def all(self) -> list[Voicemail]:
        """The waiting voicemails, newest first; expired ones are deleted."""
        with self._lock:
            self._expire()
            return sorted(self._voicemails.values(), key=lambda v: v.created_at, reverse=True)

    def newest(self) -> Voicemail | None:
        """The newest waiting voicemail (`GET /voicemail`, kept for older Watch builds)."""
        voicemails = self.all()
        return voicemails[0] if voicemails else None

    def get(self, voicemail_id: str) -> Voicemail | None:
        with self._lock:
            self._expire()
            return self._voicemails.get(voicemail_id)

    def audio(self, voicemail_id: str) -> bytes | None:
        voicemail = self.get(voicemail_id)
        if voicemail is None or not voicemail.has_audio:
            return None
        try:
            return self._audio(voicemail.id).read_bytes()
        except OSError:
            return None

    def save(self, voicemail: Voicemail, wav: bytes | None):
        """Adds the voicemail; past `MAX_VOICEMAILS`, the oldest is deleted."""
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- 0o700 is owner-only
            os.chmod(self.root, 0o700)
            if wav:
                _write_private(self._audio(voicemail.id), wav)
            _write_private(self._record(voicemail.id), json.dumps(asdict(voicemail)).encode())
            self._voicemails[voicemail.id] = voicemail
            oldest_first = sorted(self._voicemails.values(), key=lambda v: v.created_at)
            for dropped in oldest_first[: max(0, len(oldest_first) - MAX_VOICEMAILS)]:
                logger.info(f"Voicemail {dropped.id}: dropped for a newer one")
                self._remove(dropped.id)

    def delete(self, voicemail_id: str) -> bool:
        with self._lock:
            self._expire()
            if voicemail_id not in self._voicemails:
                return False
            self._remove(voicemail_id)
            return True

    # MARK: Files

    def _record(self, voicemail_id: str) -> Path:
        return self.root / f"{voicemail_id}.json"

    def _audio(self, voicemail_id: str) -> Path:
        return self.root / f"{voicemail_id}.wav"

    def _expire(self):
        now = self._clock()
        for voicemail in [v for v in self._voicemails.values() if v.expires_at <= now]:
            logger.info(f"Voicemail {voicemail.id}: expired")
            self._remove(voicemail.id)

    def _remove(self, voicemail_id: str):
        self._voicemails.pop(voicemail_id, None)
        for path in (self._record(voicemail_id), self._audio(voicemail_id)):
            path.unlink(missing_ok=True)

    def _load(self):
        if not self.root.is_dir():
            return
        self._adopt_legacy()
        for record in self.root.glob("*.json"):
            try:
                voicemail = Voicemail(**json.loads(record.read_text()))
            except (OSError, ValueError, TypeError):
                logger.warning("A voicemail file is unreadable; skipping it")
                continue
            if record.stem != voicemail.id:
                logger.warning("A voicemail file does not match its id; skipping it")
                continue
            if voicemail.has_audio and not self._audio(voicemail.id).is_file():
                voicemail.has_audio = False
                voicemail.duration_s = None
            self._voicemails[voicemail.id] = voicemail

    def _adopt_legacy(self):
        """The older one-slot store kept `voicemail.json` and `voicemail.wav`; give them the voicemail's id."""
        legacy = self.root / f"{self.LEGACY_NAME}.json"
        if not legacy.is_file():
            return
        legacy_audio = self.root / f"{self.LEGACY_NAME}.wav"
        try:
            voicemail_id = Voicemail(**json.loads(legacy.read_text())).id
            if not isinstance(voicemail_id, str) or not _SAFE_ID.fullmatch(voicemail_id):
                raise ValueError
        except (OSError, ValueError, TypeError):
            logger.warning("Voicemail store unreadable; starting empty")
            legacy.unlink(missing_ok=True)
            legacy_audio.unlink(missing_ok=True)
            return
        if legacy_audio.is_file():
            os.replace(legacy_audio, self._audio(voicemail_id))
        os.replace(legacy, self._record(voicemail_id))


_SAFE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


def _write_private(path: Path, data: bytes):
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(temporary, path)


def _wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(protocol.DOWNLINK_SAMPLE_RATE)
        w.writeframes(pcm)
    return out.getvalue()


# MARK: - Voicemails


async def write_with_agent_model(profile: Profile, reason: str) -> str:
    """The voicemail text from the profile's agent model, without tools; the reason where there is none."""
    llm = profile.section("llm")
    if profile.kind != "pipeline" or llm.get("service") != AGENT_SERVICE:
        return reason
    from langchain_core.messages import HumanMessage, SystemMessage

    from watchtalk_server.pipelines import agent_model

    instruction = WRITE_INSTRUCTION.format(words=MAX_WORDS, reason=reason)
    message = await asyncio.wait_for(
        agent_model(profile).ainvoke([SystemMessage(profile.system_prompt), HumanMessage(instruction)]),
        WRITE_TIMEOUT_SECONDS,
    )
    return message.text if isinstance(message.text, str) else ""


async def speak_with_profile(profile: Profile, env: Mapping[str, str], voice: str | None, text: str) -> bytes:
    """The voicemail's audio (24 kHz mono PCM16) from the profile's own TTS."""
    if profile.kind == "fake":
        from watchtalk_server.fake import VOICE_PITCH, reply_tone

        return reply_tone(FAKE_SECONDS, pitch=VOICE_PITCH.get(voice or "low", VOICE_PITCH["low"]))
    from watchtalk_server.samples import speak_line

    return await speak_line(profile, env, voice, text)


class Voicemails:
    """Leaves a voicemail for a missed ring, and hands it to the session that calls back."""

    def __init__(
        self,
        profile: Profile,
        store: VoicemailStore,
        ringer: Ringer,
        env: Mapping[str, str] | None = None,
        write: Write = write_with_agent_model,
        speak: Speak = speak_with_profile,
        clock=time.time,
    ):
        self.store = store
        self.ringer = ringer
        # The voice of the last call, for the next voicemail; the profile default until then.
        self.last_voice: str | None = None
        self._profile = profile
        self._env = os.environ if env is None else env
        self._write = write
        self._speak = speak
        self._clock = clock
        # One voicemail is made at a time, so they are stored in the order they were missed.
        self._lock = asyncio.Lock()

    async def leave(self, call_id: str, ring: PendingRing) -> Voicemail:
        """`Ringer.on_missed`: writes, speaks, stores, and announces the voicemail.

        A check-in's ring brings its own words, spoken as written.
        """
        reason = ring.reason or ""
        async with self._lock:
            transcript = " ".join(ring.voicemail.split()) if ring.voicemail else await self._text(reason)
            wav = await self._audio(transcript)
            voicemail = Voicemail(
                id=str(uuid.uuid4()).upper(),
                call_id=call_id,
                reason=reason,
                transcript=transcript,
                created_at=self._clock(),
                has_audio=wav is not None,
                duration_s=_duration(wav),
                check_in=ring.check_in,
            )
            await asyncio.to_thread(self.store.save, voicemail, wav)
            delivered = await self.ringer.alert(
                self.notification(voicemail), int(voicemail.expires_at), collapse_id(voicemail)
            )
            logger.info(
                f"Voicemail {voicemail.id} for ring {call_id}: audio {voicemail.duration_s or 0} s, "
                f"notified {delivered} device(s)"
            )
        return voicemail

    def get(self, voicemail_id: str | None) -> Voicemail | None:
        return self.store.get(voicemail_id) if voicemail_id is not None else None

    @staticmethod
    def notification(voicemail: Voicemail) -> dict:
        """The alert push payload."""
        return {
            "aps": {
                "alert": {"title": NOTIFICATION_TITLE, "body": preview(voicemail.transcript)},
                "category": "voicemail",
                "sound": "default",
            },
            "voicemail_id": voicemail.id,
        }

    async def _text(self, reason: str) -> str:
        try:
            transcript = clean_transcript(await self._write(self._profile, reason))
        except Exception as e:
            logger.warning(f"Voicemail text not written ({type(e).__name__}); using the reason")
            transcript = ""
        return transcript or " ".join(reason.split())

    async def _audio(self, transcript: str) -> bytes | None:
        voice = self._profile.choose_voice(self.last_voice)
        try:
            pcm = await self._speak(self._profile, self._env, voice, transcript)
        except Exception as e:
            logger.warning(f"Voicemail audio not spoken ({type(e).__name__}); text only")
            return None
        return _wav(pcm) if pcm else None


def _duration(wav: bytes | None) -> float | None:
    if not wav:
        return None
    with wave.open(io.BytesIO(wav)) as w:
        return round(w.getnframes() / w.getframerate(), 1)
