"""Per-session metrics (SPEC section 8.4). Never holds audio, transcripts, or tokens."""

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from watchtalk_server.quality import TurnCounter
from watchtalk_server.stages import TurnStages

# MARK: - SessionMetrics


@dataclass
class SessionMetrics:
    """Counters for one session, logged once as a single line when it ends."""

    session_id: str
    profile: str
    client: dict[str, str] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    first_audio_ms: list[int] = field(default_factory=list)
    interruptions: int = 0
    resumes: int = 0
    codec: str = "pcm_s16le"
    # Section 6.5: the offered voice id in use at the end, and how often it changed.
    voice: str | None = None
    voice_changes: int = 0
    # Section 6.13: "ring" when the session answers the server's VoIP push, else "watch".
    origin: str = "watch"
    # Each service's model (`session_runs.model_tags`: stt, llm, tts), for comparing models.
    models: dict[str, str] = field(default_factory=dict)
    # How the connection reached the server (`ingress_route`), for telling routes apart.
    route: str = "direct"
    # The call timing in effect: end-of-turn wait, slow-turn line delay and
    # no-transcript timeout in ms; empty for a profile without them.
    timing: dict[str, int] = field(default_factory=dict)
    ended_by: str = ""
    end_reason: str = ""
    close_code: int | None = None
    # Content-free turn events as [ms since connect, event], for diagnosing
    # turns (never text or audio).
    timeline: list[list] = field(default_factory=list)
    # The Watch's own counters from its `session.end` (section 8.4).
    client_stats: dict | None = None
    _user_stopped_at: float | None = None
    # Model-turn outcomes, counted for every event, also past the timeline's cap.
    _turns: TurnCounter = field(default_factory=TurnCounter)
    # Where each model turn's time went, also past the timeline's cap.
    _stages: TurnStages = field(default_factory=TurnStages)

    MAX_TIMELINE = 200

    def mark(self, event: str, now: float | None = None):
        now = time.monotonic() if now is None else now
        ms = round((now - self.started) * 1000)
        self._turns.add(ms, event)
        self._stages.event(ms, event)
        if len(self.timeline) < self.MAX_TIMELINE:
            self.timeline.append([ms, event])

    def user_started(self):
        self.mark("user_started")
        self._user_stopped_at = None

    def user_stopped(self, now: float | None = None):
        self.mark("user_stopped", now)
        if self._user_stopped_at is None:
            self._user_stopped_at = time.monotonic() if now is None else now

    def first_agent_audio(self, now: float | None = None):
        """Records time from end of user speech to this turn's first audio frame."""
        if self._user_stopped_at is None:
            return  # Greeting, or a turn with no measured user turn before it.
        now = time.monotonic() if now is None else now
        self.first_audio_ms.append(round((now - self._user_stopped_at) * 1000))
        self._user_stopped_at = None

    def latency_breakdown(self, total_secs: float, parts):
        """Pipecat's breakdown of the open model turn's reply: `(key, seconds)` parts that sum to `total_secs`."""
        self._stages.breakdown(total_secs, parts)

    def model_call(self, stats: dict[str, float]):
        """One of the agent's model calls in the open model turn (`stages.model_call_stats`)."""
        self._stages.model_call(stats)

    def as_dict(self) -> dict:
        """The `session_summary` object; `summary()` is its log line."""
        duration_s = round(time.monotonic() - self.started, 2)
        return {
            "event": "session_summary",
            "session_id": self.session_id,
            "profile": self.profile,
            "client": self.client,
            "models": self.models,
            "origin": self.origin,
            "route": self.route,
            "timing": self.timing,
            "duration_s": duration_s,
            "first_audio_ms": self.first_audio_ms,
            "interruptions": self.interruptions,
            "resumes": self.resumes,
            "codec": self.codec,
            "voice": self.voice,
            "voice_changes": self.voice_changes,
            "ended_by": self.ended_by,
            "end_reason": self.end_reason,
            "close_code": self.close_code,
            "quality": self._turns.counts(round(duration_s * 1000)).as_dict(),
            "timeline": self.timeline,
            "stages": self._stages.records(),
            "client_stats": self.client_stats,
        }

    def summary(self) -> str:
        return summary_line(self.as_dict())


def summary_line(summary: dict) -> str:
    """A `session_summary` object as its one compact log line."""
    return json.dumps(summary, separators=(",", ":"))


# MARK: - Route


def ingress_route(headers: Mapping[str, str]) -> str:
    """Which route a request came in on, from the headers its proxy sets (SPEC section 9).

    Cloudflare's edge sets `CF-Connecting-IP`; `tailscale serve` sets
    `Tailscale-Headers-Info` for a tailnet user and `X-Forwarded-For` always.
    The values themselves are never kept.
    """
    if headers.get("cf-connecting-ip"):
        return "cloudflare_tunnel"
    if headers.get("tailscale-headers-info") or headers.get("tailscale-user-login"):
        return "tailscale_serve"
    if headers.get("x-forwarded-for"):
        return "proxy"
    return "direct"
