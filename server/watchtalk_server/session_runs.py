"""One MLflow run per session, for call quality over time (SPEC section 8.8).

On when `WATCHTALK_MLFLOW_TRACKING_URI` is set, like agent traces. Each
`session_summary` becomes one run in its own experiment
(`WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT`, default `watchtalk-sessions`): metrics for
answer rate, false cancels, `first_audio_ms` percentiles and every reply's
time, where each turn's time went (`stage/<name>`), duration, tool errors and the Watch's counters; tags for the profile and its models, the
server's git commit, the client, and the route. Filtering runs by those tags
ties a drop in a metric to the change behind it.

```text
[session ends] -> session_summary log line
               -> SessionRuns.log() -> background task -> MLflow REST: runs/create, runs/log-batch, runs/update
```

The run is logged after the call has ended, in the background, with one
short HTTP attempt per request, so a slow or missing MLflow never touches a
call; a run that cannot be logged costs one warning line. `mlflow-tracing`
has no run API, so the few REST calls go through `httpx`.

Runs carry only the content-free summary: counts, times, model names and
client info. No audio, transcripts, prompts, or tokens (SPEC 8.4).
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
from loguru import logger

from watchtalk_server.commit import commit_label
from watchtalk_server.config import DEFAULT_MLFLOW_SESSIONS_EXPERIMENT, Profile
from watchtalk_server.quality import percentile, turn_counts
from watchtalk_server.stages import stage_series, stage_steps, summarize

# MARK: - Constants

DEFAULT_EXPERIMENT = DEFAULT_MLFLOW_SESSIONS_EXPERIMENT
REQUEST_TIMEOUT_SECONDS = 3.0
# How long shutdown waits for runs still being sent.
DRAIN_SECONDS = 5.0
# Client fields that become tags under their own name (SPEC 6.5 `client`); a
# future field (an app build number, say) is tagged as `client_<name>`.
CLIENT_TAGS = ("app", "app_version", "platform", "os_version", "device_model")
# MLflow's limits for one tag value and one log-batch request.
MAX_TAG_VALUE = 500
MAX_BATCH_TAGS = 100
MAX_BATCH_METRICS = 900  # MLflow allows 1000 metrics, params and tags in all.
# Every reply's first-audio time, one step per reply from 1: a weekly
# p90 pools replies, which a run's own percentiles cannot give.
REPLY_METRIC = "first_audio_ms"
# Where each model turn's time went: `stage/<name>` with a step per
# model turn from 1, and `stage/<name>/p50` and `/p90` over the session.
STAGE_PREFIX = "stage/"
SEARCH_PAGE = 100
HISTORY_PAGE = 1000


# MARK: - Server tags


def model_tags(profile: Profile) -> dict[str, str]:
    """`stt`, `llm` and `tts`: each service's model, else the service name (Kokoro has no model)."""
    tags = {"profile": profile.name, "kind": profile.kind}
    for section in ("stt", "llm", "tts"):
        config = profile.section(section)
        if not config:
            continue
        model = (config.get("settings") or {}).get("model") or (config.get("params") or {}).get("model")
        tags[section] = str(model or config.get("service", ""))
    return tags


def server_tags(profile: Profile, commit: tuple[str, bool] | None) -> dict[str, str]:
    """Tags that are the same for every session of this server process."""
    tags = model_tags(profile)
    tags["mlflow.source.name"] = "watchtalk-server"
    tags["server_sha"] = commit_label(commit)
    if commit is not None:
        tags["mlflow.source.git.commit"] = commit[0]
    return tags


# MARK: - Run contents


def run_metrics(summary: dict) -> dict[str, float]:
    """The run's metrics from a `session_summary`. Rates are left out of a session without model turns."""
    counts = turn_counts(summary)
    metrics: dict[str, float] = {
        "model_turns": counts.model_turns,
        "answered": counts.answered,
        "cut_off_replies": counts.cut_off,
        "false_cancels": counts.false_cancels,
        "unanswered": counts.unanswered,
        "unfinished_turns": counts.unfinished,
        "tool_calls": counts.tool_calls,
        "tool_errors": counts.tool_errors,
        "agent_errors": counts.agent_errors,
    }
    if counts.answer_rate is not None:
        metrics["answer_rate"] = counts.answer_rate
        metrics["false_cancel_rate"] = counts.false_cancel_rate
    first_audio = reply_times(summary)
    metrics["first_audio_turns"] = len(first_audio)
    if first_audio:
        metrics["first_audio_p50_ms"] = percentile(first_audio, 50)
        metrics["first_audio_p90_ms"] = percentile(first_audio, 90)
        metrics["first_audio_max_ms"] = max(first_audio)
    for key in ("duration_s", "interruptions", "resumes", "voice_changes", "close_code"):
        if isinstance(summary.get(key), int | float) and not isinstance(summary.get(key), bool):
            metrics[key] = summary[key]
    for name, stats in summarize(stage_series(summary)).items():
        metrics[f"{STAGE_PREFIX}{name}/p50"] = stats["p50"]
        metrics[f"{STAGE_PREFIX}{name}/p90"] = stats["p90"]
    # The Watch's counters (stall_rebuilds, decode_failures, media_resets, ...).
    for key, value in (summary.get("client_stats") or {}).items():
        if isinstance(value, bool | int | float):
            metrics[f"watch_{key}"] = float(value)
    return metrics


def reply_times(summary: dict) -> list[int]:
    """Each reply's `first_audio_ms`, in order."""
    return [int(ms) for ms in summary.get("first_audio_ms") or []]


def stage_metric_steps(summary: dict) -> dict[str, list[tuple[int, float]]]:
    """Each stage value's `stage/<name>` metric, one step per model turn."""
    return {f"{STAGE_PREFIX}{name}": pairs for name, pairs in stage_steps(summary).items()}


def source(summary: dict) -> str:
    client = summary.get("client") or {}
    return "watch" if client.get("app") == "WatchTalk" else "testclient"


def run_tags(summary: dict, server: dict[str, str]) -> dict[str, str]:
    """The run's tags: the server's, the session's, the client's, and the Watch's string counters."""
    tags: dict[str, str] = {}
    client = summary.get("client") or {}
    for key, value in client.items():
        tags[key if key in CLIENT_TAGS else f"client_{key}"] = str(value)
    for key, value in (summary.get("client_stats") or {}).items():
        if isinstance(value, str):
            tags[f"watch_{key}"] = value
    for key in ("session_id", "origin", "route", "codec", "voice", "ended_by", "end_reason"):
        if summary.get(key) not in (None, ""):
            tags[key] = str(summary[key])
    tags["source"] = source(summary)
    tags.update(server)
    return {key: value[:MAX_TAG_VALUE] for key, value in tags.items()}


def run_name(summary: dict) -> str:
    client = summary.get("client") or {}
    who = client.get("device_model") or client.get("platform") or source(summary)
    return f"{summary.get('profile', '')} {who} {str(summary.get('session_id', ''))[:8]}".strip()


# MARK: - MLflow REST


class MlflowError(Exception):
    pass


class MlflowRest:
    """The few MLflow REST calls a run needs (`/api/2.0/mlflow/...`), one attempt each."""

    def __init__(self, tracking_uri: str, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = REQUEST_TIMEOUT_SECONDS):
        self._client = httpx.AsyncClient(
            base_url=tracking_uri.rstrip("/") + "/api/2.0/mlflow/", timeout=timeout, transport=transport
        )

    async def close(self):
        await self._client.aclose()

    async def _call(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        response = await self._client.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                code = response.json().get("error_code", "")
            except ValueError:
                code = ""
            raise MlflowError(f"{path}: HTTP {response.status_code} {code}".strip())
        return response.json() if response.content else {}

    async def find_experiment(self, name: str) -> str | None:
        """The experiment's id, or None if it does not exist."""
        try:
            found = await self._call("GET", "experiments/get-by-name", params={"experiment_name": name})
        except MlflowError as e:
            if "RESOURCE_DOES_NOT_EXIST" not in str(e):
                raise
            return None
        return found["experiment"]["experiment_id"]

    async def experiment_id(self, name: str) -> str:
        """The experiment's id, created if it does not exist yet."""
        if (found := await self.find_experiment(name)) is not None:
            return found
        try:
            created = await self._call("POST", "experiments/create", json={"name": name})
        except MlflowError as e:
            if "RESOURCE_ALREADY_EXISTS" not in str(e):
                raise
            # Another session created it a moment ago.
            found = await self._call("GET", "experiments/get-by-name", params={"experiment_name": name})
            return found["experiment"]["experiment_id"]
        return created["experiment_id"]

    async def create_run(self, experiment_id: str, name: str, start_ms: int, tags: dict[str, str]) -> str:
        body = {
            "experiment_id": experiment_id,
            "run_name": name,
            "start_time": start_ms,
            "tags": [{"key": k, "value": v} for k, v in tags.items()][:MAX_BATCH_TAGS],
        }
        created = await self._call("POST", "runs/create", json=body)
        return created["run"]["info"]["run_id"]

    async def log_batch(self, run_id: str, metrics: dict[str, float] | None = None,
                        tags: dict[str, str] | None = None, timestamp_ms: int | None = None,
                        replies: list[int] | None = None, steps: dict[str, list[tuple[int, float]]] | None = None):
        """Metrics and tags; `replies` become the steps of `REPLY_METRIC` and `steps` `(step, value)` per key,
        sent before the other metrics."""
        timestamp_ms = timestamp_ms or round(time.time() * 1000)
        entries = [
            {"key": REPLY_METRIC, "value": ms, "timestamp": timestamp_ms, "step": step}
            for step, ms in enumerate(replies or [], start=1)
        ]
        entries += [
            {"key": key, "value": value, "timestamp": timestamp_ms, "step": step}
            for key, pairs in (steps or {}).items()
            for step, value in pairs
        ]
        entries += [{"key": k, "value": v, "timestamp": timestamp_ms, "step": 0} for k, v in (metrics or {}).items()]
        while len(entries) > MAX_BATCH_METRICS:
            first, entries = entries[:MAX_BATCH_METRICS], entries[MAX_BATCH_METRICS:]
            await self._call("POST", "runs/log-batch", json={"run_id": run_id, "metrics": first, "tags": []})
        body = {
            "run_id": run_id,
            "metrics": entries,
            "tags": [{"key": k, "value": v} for k, v in (tags or {}).items()][:MAX_BATCH_TAGS],
        }
        await self._call("POST", "runs/log-batch", json=body)

    async def update_run(self, run_id: str, end_ms: int | None = None, name: str | None = None,
                         status: str = "FINISHED"):
        body: dict[str, Any] = {"run_id": run_id, "status": status}
        if end_ms is not None:
            body["end_time"] = end_ms
        if name is not None:
            body["run_name"] = name
        await self._call("POST", "runs/update", json=body)

    async def search_runs(self, experiment_id: str, filter_string: str, max_results: int = 10) -> list[dict]:
        found = await self._call(
            "POST",
            "runs/search",
            json={"experiment_ids": [experiment_id], "filter": filter_string, "max_results": max_results},
        )
        return found.get("runs", [])

    async def all_runs(self, experiment_id: str) -> list[dict]:
        """Every run of the experiment, newest first, a page at a time."""
        runs: list[dict] = []
        body: dict[str, Any] = {
            "experiment_ids": [experiment_id], "max_results": SEARCH_PAGE, "order_by": ["attributes.start_time DESC"]
        }
        while True:
            found = await self._call("POST", "runs/search", json=body)
            runs += found.get("runs", [])
            if not (token := found.get("next_page_token")):
                return runs
            body["page_token"] = token

    async def get_run(self, run_id: str) -> dict:
        return (await self._call("GET", "runs/get", params={"run_id": run_id}))["run"]

    async def reply_history(self, run_id: str) -> list[int]:
        """The run's logged reply times, in order. A step logged twice counts once."""
        return [round(value) for value in await self.metric_history(run_id, REPLY_METRIC)]

    async def metric_history(self, run_id: str, key: str) -> list[float]:
        """A metric's logged values in step order. A step logged twice counts once."""
        steps: dict[int, float] = {}
        params: dict[str, Any] = {"run_id": run_id, "metric_key": key, "max_results": HISTORY_PAGE}
        while True:
            found = await self._call("GET", "metrics/get-history", params=params)
            steps.update({int(m.get("step", 0)): float(m["value"]) for m in found.get("metrics", [])})
            if not (token := found.get("next_page_token")):
                return [steps[step] for step in sorted(steps)]
            params["page_token"] = token


# MARK: - Sending a run


async def send_run(rest: MlflowRest, experiment_id: str, summary: dict, tags: dict[str, str], ended_ms: int,
                   run_id: str | None = None):
    """The summary as one finished run, with its own times. With `run_id`, finishes that run instead of a new one."""
    if run_id is None:
        duration_ms = round(float(summary.get("duration_s") or 0) * 1000)
        run_id = await rest.create_run(experiment_id, run_name(summary), ended_ms - duration_ms, tags)
    await rest.log_batch(
        run_id, run_metrics(summary), timestamp_ms=ended_ms, replies=reply_times(summary), steps=stage_metric_steps(summary)
    )
    await rest.update_run(run_id, end_ms=ended_ms)


# MARK: - SessionRuns


class SessionRuns:
    """Logs each ended session as one MLflow run, in the background."""

    def __init__(
        self,
        tracking_uri: str | None,
        experiment: str = DEFAULT_EXPERIMENT,
        server: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.tracking_uri = tracking_uri
        self.experiment = experiment
        self.server = server or {}
        self._transport = transport
        self._clock = clock
        self._experiment_id: str | None = None
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.tracking_uri)

    def log(self, summary: dict):
        """Schedules the run; returns at once. Call from the event loop when the session has ended."""
        if not self.enabled:
            return
        ended_ms = round(self._clock() * 1000)
        task = asyncio.create_task(self._log(summary, ended_ms))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _log(self, summary: dict, ended_ms: int):
        rest = MlflowRest(self.tracking_uri, self._transport)
        try:
            if self._experiment_id is None:
                self._experiment_id = await rest.experiment_id(self.experiment)
            await send_run(rest, self._experiment_id, summary, run_tags(summary, self.server), ended_ms)
        except Exception as e:  # noqa: BLE001 - a lost run never affects the server
            self._experiment_id = None  # Looked up again next time, in case it was deleted.
            logger.warning(
                f"Session {summary.get('session_id')}: run not logged to MLflow ({type(e).__name__})"
            )
        finally:
            await rest.close()

    async def drain(self, timeout: float = DRAIN_SECONDS):
        """Waits up to `timeout` for runs still being sent (at shutdown)."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)


NO_RUNS = SessionRuns(None)
