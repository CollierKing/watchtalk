"""Call quality read back from session runs, for the dashboard (SPEC section 8.9).

```text
[MLflow watchtalk-sessions] -> RunReader -> [Call, ...] -> weekly() / batches()
```

Weekly and batch figures pool their calls' replies (nearest rank,
`quality.percentile`) and never average the calls' own percentiles. A run from
before reply times were logged has only p50, p90 and max: with one or two
replies those are the reply times, with more the times are unknown and the
totals say how many are missing.

Reads only run tags and metrics, which are content-free (SPEC 8.4).
"""

import asyncio
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from watchtalk_server import targets
from watchtalk_server.quality import TurnCounts, percentile
from watchtalk_server.session_runs import REPLY_METRIC, STAGE_PREFIX, MlflowRest
from watchtalk_server.stages import summarize, value_order

# MARK: - Constants

CACHE_SECONDS = 15.0
# A failed read is repeated to the pages for this long, so they do not queue up behind timeouts.
FAILURE_SECONDS = 3.0
READ_DEADLINE_SECONDS = 15.0
HISTORY_CONCURRENCY = 4
UNKNOWN = "unknown"
# The only run tags that leave the server, besides the Watch's `watch_<key>`.
TAGS = (
    "profile", "kind", "stt", "llm", "tts", "server_sha", "app", "app_version", "platform", "os_version",
    "device_model", "route", "origin", "codec", "voice", "ended_by", "end_reason", "source", "fixture", "benchmark",
    "imported",
)
METRICS = ("duration_s", "close_code", "interruptions", "resumes", "voice_changes")
WATCH_PREFIX = "watch_"
FILTERS = ("profile", "server_sha", "model", "route")


# MARK: - Call


@dataclass(frozen=True)
class Call:
    """One session run."""

    session_id: str
    started_ms: int
    tags: dict[str, str]
    metrics: dict[str, float]
    watch: dict[str, float | str]
    turns: TurnCounts
    # How many replies had a first-audio time, and the times; None when the run does not hold them.
    reply_count: int
    replies: tuple[int, ...] | None
    replies_in_order: bool
    p50_ms: int | None
    p90_ms: int | None
    max_ms: int | None
    # Where the time went: p50 and p90 of each stage value over the call's turns.
    stages: dict[str, dict[str, float]] = field(default_factory=dict)
    # Each stage value per turn, for pooling; read for benchmark runs only.
    stage_values: dict[str, tuple[float, ...]] | None = None

    @property
    def source(self) -> str:
        return self.tags.get("source", UNKNOWN)

    def filter_value(self, name: str) -> str:
        if name == "model":
            return self.tags.get("llm") or UNKNOWN
        return self.tags.get(name) or UNKNOWN

    def row(self) -> dict:
        """The call as the list shows it."""
        return {
            "session_id": self.session_id,
            "started": datetime.fromtimestamp(self.started_ms / 1000, UTC).isoformat(),
            "source": self.source,
            "duration_s": self.metrics.get("duration_s"),
            "turns": self.turns.as_dict(),
            "answer_rate": self.turns.answer_rate,
            "reply_count": self.reply_count,
            "replies_ms": list(self.replies) if self.replies is not None else None,
            "p50_ms": self.p50_ms,
            "p90_ms": self.p90_ms,
            "max_ms": self.max_ms,
            "end_reason": self.tags.get("end_reason"),
            "ended_by": self.tags.get("ended_by"),
            "imported": self.tags.get("imported") == "true",
            **{name: self.filter_value(name) for name in FILTERS},
        }

    def detail(self) -> dict:
        return {
            **self.row(),
            "replies_in_order": self.replies_in_order,
            "tags": self.tags,
            "metrics": self.metrics,
            "watch": self.watch,
            "stages": self.stages,
        }


def _values(run: dict, kind: str) -> dict:
    return {entry["key"]: entry["value"] for entry in run.get("data", {}).get(kind, [])}


def has_metrics(run: dict) -> bool:
    """Whether the run got its metrics; one that was created and then lost them holds nothing to read."""
    return "model_turns" in _values(run, "metrics")


def run_stages(metrics: dict[str, float]) -> dict[str, dict[str, float]]:
    """`stage/<name>/p50` and `/p90` as `{name: {"p50", "p90"}}`, in report order."""
    found: dict[str, dict[str, float]] = {}
    for key, value in metrics.items():
        name, _, stat = key.removeprefix(STAGE_PREFIX).rpartition("/")
        if key.startswith(STAGE_PREFIX) and stat in ("p50", "p90") and name:
            found.setdefault(name, {})[stat] = value
    return {name: found[name] for name in value_order(found) if len(found[name]) == 2}


def stage_keys(run: dict) -> list[str]:
    """The run's per-turn stage metrics (`stage/<name>`, a step per turn)."""
    return [
        key for key in _values(run, "metrics")
        if key.startswith(STAGE_PREFIX) and not key.endswith(("/p50", "/p90"))
    ]


def call_from_run(run: dict, history: tuple[int, ...] | None = None,
                  stage_values: dict[str, tuple[float, ...]] | None = None) -> Call | None:
    """The run as a call, or None for a run that is not a whole session.

    `history`: its logged reply times; `stage_values`: its per-turn stage values by name.
    """
    tags, metrics = _values(run, "tags"), _values(run, "metrics")
    if "session_id" not in tags or "model_turns" not in metrics:
        return None

    def count(key: str) -> int:
        return round(metrics.get(key, 0))

    def ms(key: str) -> int | None:
        return round(metrics[key]) if key in metrics else None

    reply_count = count("first_audio_turns")
    p50, p90, top = ms("first_audio_p50_ms"), ms("first_audio_p90_ms"), ms("first_audio_max_ms")
    replies, in_order = history, True
    if replies is None:
        # Nearest rank: of one value all three are it; of two, p50 is the smaller and p90 the larger.
        if reply_count == 0:
            replies = ()
        elif reply_count == 1 and p50 is not None:
            replies = (p50,)
        elif reply_count == 2 and p50 is not None and p90 is not None:
            replies, in_order = (p50, p90), False
    return Call(
        session_id=tags["session_id"],
        started_ms=int(run["info"].get("start_time") or 0),
        tags={key: tags[key] for key in TAGS if key in tags},
        metrics={key: metrics[key] for key in METRICS if key in metrics},
        watch={
            key.removeprefix(WATCH_PREFIX): value
            for key, value in sorted({**tags, **metrics}.items())
            if key.startswith(WATCH_PREFIX)
        },
        turns=TurnCounts(
            model_turns=count("model_turns"),
            answered=count("answered"),
            cut_off=count("cut_off_replies"),
            false_cancels=count("false_cancels"),
            unanswered=count("unanswered"),
            unfinished=count("unfinished_turns"),
            tool_calls=count("tool_calls"),
            tool_errors=count("tool_errors"),
            agent_errors=count("agent_errors"),
        ),
        reply_count=reply_count,
        replies=replies,
        replies_in_order=in_order,
        p50_ms=p50,
        p90_ms=p90,
        max_ms=top,
        stages=run_stages(metrics),
        stage_values=stage_values,
    )


# MARK: - Pooling


@dataclass
class Pool:
    """Calls added together: counts summed, reply times pooled."""

    sessions: int = 0
    sessions_without_turns: int = 0
    turns: TurnCounts = field(default_factory=TurnCounts)
    reply_count: int = 0
    replies: list[int] = field(default_factory=list)
    # Each stage value over the pooled calls' turns, from calls that hold them.
    stages: dict[str, list[float]] = field(default_factory=dict)

    def add(self, call: Call):
        for name, values in (call.stage_values or {}).items():
            self.stages.setdefault(name, []).extend(values)
        self.sessions += 1
        self.sessions_without_turns += call.turns.model_turns == 0
        self.turns += call.turns
        self.reply_count += call.reply_count
        self.replies.extend(call.replies or ())

    @property
    def missing(self) -> int:
        """Replies whose time is not in the runs."""
        return self.reply_count - len(self.replies)

    def percentile(self, p: float) -> int | None:
        return percentile(self.replies, p) if self.replies else None

    def as_dict(self) -> dict:
        return {
            "sessions": self.sessions,
            "turns": self.turns.as_dict(),
            "answer_rate": self.turns.answer_rate,
            "reply_count": self.reply_count,
            "replies_missing": self.missing,
            "p50_ms": self.percentile(50),
            "p90_ms": self.percentile(90),
            "max_ms": max(self.replies, default=None),
        }


def pooled(calls: Iterable[Call]) -> Pool:
    pool = Pool()
    for call in calls:
        pool.add(call)
    return pool


# MARK: - Weeks


def week_of(started_ms: int, zone: ZoneInfo | None) -> date:
    """The Monday of the call's week, in the owner's time zone (None: the server's own)."""
    day = datetime.fromtimestamp(started_ms / 1000, zone).date()
    return day - timedelta(days=day.weekday())


def weekly_pools(calls: Iterable[Call], zone: ZoneInfo | None) -> dict[date, Pool]:
    pools: dict[date, Pool] = {}
    for call in calls:
        pools.setdefault(week_of(call.started_ms, zone), Pool()).add(call)
    return dict(sorted(pools.items()))


def watch_calls(calls: Iterable[Call]) -> list[Call]:
    return [call for call in calls if call.source == "watch"]


def baselines(pools: dict[date, Pool]) -> tuple[targets.AnswerBaseline | None, targets.P90Baseline | None]:
    """The first week with enough turns, for each measure."""
    answers = next(
        (
            targets.AnswerBaseline(week.isoformat(), pool.turns.answered, pool.turns.model_turns)
            for week, pool in pools.items()
            if pool.turns.model_turns >= targets.MIN_WEEK_TURNS
        ),
        None,
    )
    p90 = next(
        (
            targets.P90Baseline(week.isoformat(), percentile(pool.replies, 90))
            for week, pool in pools.items()
            if len(pool.replies) >= targets.MIN_WEEK_TURNS
        ),
        None,
    )
    return answers, p90


def releases(calls: Iterable[Call], zone: ZoneInfo | None) -> list[dict]:
    """Each change of server commit or Watch app version, at the first Watch call that had it, oldest first.

    A call that does not record its commit changes nothing. The first value
    ever seen is a release only when earlier calls had none recorded.
    """
    ordered = sorted(watch_calls(calls), key=lambda call: call.started_ms)
    found: list[dict] = []
    for kind, tag in (("server", "server_sha"), ("watch", "app_version")):
        current: str | None = None
        for index, call in enumerate(ordered):
            value = call.tags.get(tag)
            if not value or value == UNKNOWN or value == current:
                continue
            if current is not None or index > 0:
                found.append({
                    "kind": kind,
                    "value": value,
                    "session_id": call.session_id,
                    "started": datetime.fromtimestamp(call.started_ms / 1000, UTC).isoformat(),
                    "day": datetime.fromtimestamp(call.started_ms / 1000, zone).date().isoformat(),
                    "week": week_of(call.started_ms, zone).isoformat(),
                })
            current = value
    return sorted(found, key=lambda release: release["started"])


def matches(call: Call, filters: dict[str, str]) -> bool:
    return all(call.filter_value(name) == value for name, value in filters.items())


def weekly(calls: list[Call], zone: ZoneInfo | None, filters: dict[str, str] | None = None) -> dict:
    """Every week with Watch calls, judged. The baseline is always of all Watch calls, so a filter never moves it."""
    watch = watch_calls(calls)
    answer_base, p90_base = baselines(weekly_pools(watch, zone))
    weeks = []
    for start, pool in weekly_pools([c for c in watch if matches(c, filters or {})], zone).items():
        week = start.isoformat()
        weeks.append({
            "week": week,
            "end": (start + timedelta(days=6)).isoformat(),
            **pool.as_dict(),
            "answer_verdict": targets.judge_week_answers(
                pool.turns.answered, pool.turns.model_turns, answer_base, week
            ).as_dict(),
            "p90_verdict": targets.judge_week_p90(
                pool.percentile(90), len(pool.replies), p90_base, week
            ).as_dict(),
        })
    return {
        "weeks": weeks,
        "baseline": {
            "answer": {"week": answer_base.week, "answer_rate": answer_base.answered / answer_base.turns}
            if answer_base else None,
            "p90": {"week": p90_base.week, "p90_ms": p90_base.p90_ms} if p90_base else None,
        },
    }


def filter_options(calls: list[Call]) -> dict[str, list[str]]:
    """The values each filter can take, over every Watch call."""
    watch = watch_calls(calls)
    return {name: sorted({call.filter_value(name) for call in watch}) for name in FILTERS}


# MARK: - Benchmark


def batches(calls: list[Call]) -> list[dict]:
    """Benchmark batches, newest first, each with its fixtures judged."""
    grouped: dict[str, list[Call]] = {}
    for call in calls:
        if call.source == "benchmark" and call.tags.get("benchmark") and call.tags.get("fixture"):
            grouped.setdefault(call.tags["benchmark"], []).append(call)
    found = []
    for batch, members in grouped.items():
        fixtures = []
        for name in sorted({call.tags["fixture"] for call in members}):
            pool = pooled(call for call in members if call.tags["fixture"] == name)
            totals = pool.as_dict()
            if pool.missing:
                # Without every reply's time there is no pooled percentile.
                totals.update(p50_ms=None, p90_ms=None, max_ms=None)
            fixtures.append({
                "fixture": name,
                **totals,
                "sessions_without_turns": pool.sessions_without_turns,
                "stages": summarize(pool.stages),
                "answer_verdict": targets.judge_fixture_answers(
                    name, pool.turns.answered, pool.turns.model_turns, pool.sessions_without_turns
                ).as_dict(),
                "p90_verdict": targets.judge_fixture_p90(name, totals["p90_ms"]).as_dict(),
            })
        started = min(call.started_ms for call in members)
        found.append({
            "batch": batch,
            "started": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
            "sessions": len(members),
            "server_sha": sorted({call.filter_value("server_sha") for call in members}),
            "model": sorted({call.filter_value("model") for call in members}),
            "profile": sorted({call.filter_value("profile") for call in members}),
            "fixtures": fixtures,
        })
    return sorted(found, key=lambda entry: entry["started"], reverse=True)


# MARK: - RunReader


class RunsUnavailable(Exception):
    """The runs cannot be read. `reason`: `off` (no tracking URI) or `down`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class RunReader:
    """Reads every session run, kept for a few seconds so one page's requests share one read.

    Everything waits on the network without holding the event loop, so a
    slow or missing MLflow never touches a call.
    """

    def __init__(self, tracking_uri: str | None, experiment: str,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.tracking_uri = tracking_uri
        self.experiment = experiment
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._calls: list[Call] = []
        self._read_at: float | None = None
        self._failed_at: float | None = None
        # Reply times and stage values of finished runs never change.
        self._histories: dict[str, tuple[int, ...]] = {}
        self._stage_values: dict[str, dict[str, tuple[float, ...]]] = {}

    async def calls(self) -> list[Call]:
        """Every session run as a call, newest first. Raises `RunsUnavailable`."""
        if not self.tracking_uri:
            raise RunsUnavailable("off")
        async with self._lock:
            now = self._clock()
            if self._read_at is not None and now - self._read_at < CACHE_SECONDS:
                return self._calls
            if self._failed_at is not None and now - self._failed_at < FAILURE_SECONDS:
                raise RunsUnavailable("down")
            try:
                async with asyncio.timeout(READ_DEADLINE_SECONDS):
                    self._calls = await self._read()
            except Exception as e:  # noqa: BLE001 - whatever MLflow answers, the pages only say it is down
                self._read_at, self._failed_at = None, self._clock()
                raise RunsUnavailable("down") from e
            self._read_at, self._failed_at = self._clock(), None
            return self._calls

    async def _read(self) -> list[Call]:
        rest = MlflowRest(self.tracking_uri, self._transport)
        try:
            experiment_id = await rest.find_experiment(self.experiment)
            if experiment_id is None:
                return []
            runs = await rest.all_runs(experiment_id)
            limit = asyncio.Semaphore(HISTORY_CONCURRENCY)

            async def history(run: dict) -> tuple[int, ...] | None:
                metrics = _values(run, "metrics")
                if REPLY_METRIC not in metrics or "model_turns" not in metrics:
                    return None
                run_id = run["info"]["run_id"]
                if run_id not in self._histories:
                    async with limit:
                        times = tuple(await rest.reply_history(run_id))
                    if len(times) != round(metrics.get("first_audio_turns", 0)):
                        return None  # Not all of them are there: unknown rather than wrong.
                    self._histories[run_id] = times
                return self._histories[run_id]

            async def stage_values(run: dict) -> dict[str, tuple[float, ...]] | None:
                # Only benchmark batches pool stage values; a Watch call shows its own p50 and p90.
                if _values(run, "tags").get("source") != "benchmark" or not (keys := stage_keys(run)):
                    return None
                run_id = run["info"]["run_id"]
                if run_id not in self._stage_values:

                    async def one(key: str) -> tuple[float, ...]:
                        async with limit:
                            return tuple(await rest.metric_history(run_id, key))

                    values = await asyncio.gather(*(one(key) for key in keys))
                    self._stage_values[run_id] = {
                        key.removeprefix(STAGE_PREFIX): found for key, found in zip(keys, values, strict=True)
                    }
                return self._stage_values[run_id]

            histories = await asyncio.gather(*(history(run) for run in runs))
            stages = await asyncio.gather(*(stage_values(run) for run in runs))
        finally:
            await rest.close()
        return await asyncio.to_thread(_distinct_calls, runs, histories, stages)


def _distinct_calls(runs: list[dict], histories: list[tuple[int, ...] | None],
                    stages: list[dict[str, tuple[float, ...]] | None] | None = None) -> list[Call]:
    calls: dict[str, Call] = {}
    for run, history, values in zip(runs, histories, stages or [None] * len(runs), strict=True):
        call = call_from_run(run, history, values)
        if call is not None:
            calls.setdefault(call.session_id, call)
    return sorted(calls.values(), key=lambda call: call.started_ms, reverse=True)
