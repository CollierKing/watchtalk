"""One MLflow run per session: contents, the REST calls, and MLflow down or slow. No MLflow server."""

import asyncio
import json
import time

import httpx
import pytest
from loguru import logger

from watchtalk_server.benchmark import BY_NAME, run_benchmark
from watchtalk_server.config import load_profile
from watchtalk_server.session_runs import (
    MlflowRest,
    SessionRuns,
    model_tags,
    run_metrics,
    run_name,
    run_tags,
    server_tags,
)
from watchtalk_server.testclient import Conversation, read_uplink_wav

from .conftest import FIXTURES, connect_ws, expect_closed, start_server, start_session
from .mlflow_stub import MlflowStub
from .test_quality import NEARBY_VOICES_DURATION_S, NEARBY_VOICES_TIMELINE

SPEECH = read_uplink_wav(FIXTURES / "question.wav")

WATCH = {"app": "WatchTalk", "app_version": "0.1.0", "platform": "watchOS", "os_version": "27.2.1",
         "device_model": "Watch8,4"}
STATS = {"ready_ms": 2912, "stall_rebuilds": 1, "decode_failures": 0, "media_resets": 2, "output_route": "Speaker",
         "net_interface": "utun0", "net_cellular": False, "app_active_at_end": True}
SERVER = {"profile": "local", "kind": "pipeline", "llm": "qwen3.6:35b-mlx", "server_sha": "abc1234"}


def watch_summary(**overrides) -> dict:
    summary = {
        "event": "session_summary",
        "session_id": "b30df249-0000-4000-8000-000000000000",
        "profile": "local",
        "client": WATCH,
        "origin": "watch",
        "route": "cloudflare_tunnel",
        "duration_s": NEARBY_VOICES_DURATION_S,
        "first_audio_ms": [900, 1500, 1200, 2600],
        "interruptions": 0,
        "resumes": 0,
        "codec": "opus",
        "voice": "af_bella",
        "voice_changes": 0,
        "ended_by": "client:user_hangup",
        "end_reason": "client_requested",
        "close_code": 1000,
        "timeline": NEARBY_VOICES_TIMELINE,
        "client_stats": STATS,
    }
    summary.update(overrides)
    return summary


# MARK: - Run contents


def test_nearby_voices_session_metrics():
    metrics = run_metrics(watch_summary())
    assert metrics["answer_rate"] == 0
    assert metrics["false_cancels"] == 3
    assert metrics["false_cancel_rate"] == 1
    assert (metrics["model_turns"], metrics["unfinished_turns"]) == (3, 1)
    assert (metrics["first_audio_p50_ms"], metrics["first_audio_p90_ms"], metrics["first_audio_max_ms"]) == (
        1200, 2600, 2600
    )
    assert (metrics["duration_s"], metrics["close_code"]) == (23.5, 1000)
    assert (metrics["watch_stall_rebuilds"], metrics["watch_decode_failures"], metrics["watch_media_resets"]) == (
        1, 0, 2
    )
    assert metrics["watch_app_active_at_end"] == 1.0


def test_session_without_model_turns_or_audio_has_no_rates():
    metrics = run_metrics(watch_summary(timeline=[], first_audio_ms=[], close_code=None, client_stats=None))
    assert "answer_rate" not in metrics and "first_audio_p90_ms" not in metrics and "close_code" not in metrics
    assert (metrics["model_turns"], metrics["first_audio_turns"]) == (0, 0)


def test_run_tags():
    tags = run_tags(watch_summary(client={**WATCH, "build": "42"}), SERVER)
    assert tags["profile"] == "local" and tags["llm"] == "qwen3.6:35b-mlx" and tags["server_sha"] == "abc1234"
    assert (tags["app_version"], tags["client_build"], tags["os_version"], tags["device_model"]) == (
        "0.1.0", "42", "27.2.1", "Watch8,4"
    )
    assert (tags["route"], tags["watch_output_route"], tags["watch_net_interface"]) == (
        "cloudflare_tunnel", "Speaker", "utun0"
    )
    assert (tags["source"], tags["session_id"], tags["end_reason"]) == (
        "watch", "b30df249-0000-4000-8000-000000000000", "client_requested"
    )
    test_client = run_tags(watch_summary(client={"app": "WatchTalk-testclient", "platform": "macOS"}), SERVER)
    assert test_client["source"] == "testclient"
    assert run_name(watch_summary()) == "local Watch8,4 b30df249"


def test_runs_hold_no_conversation_content():
    """SPEC 8.4: the run is built from counts and labels, never the timeline's text or a transcript."""
    summary = watch_summary(transcript="what is the weather", timeline=[*NEARBY_VOICES_TIMELINE, [23600, "transcript:19chars"]])
    blob = json.dumps([run_metrics(summary), run_tags(summary, SERVER)])
    assert "weather" not in blob and "transcript" not in blob and "timeline" not in blob


def test_model_tags_per_profile():
    assert model_tags(load_profile("local")) == {
        "profile": "local", "kind": "pipeline", "stt": "mlx-community/whisper-large-v3-turbo",
        "llm": "qwen3.6:35b-mlx", "tts": "kokoro",
    }


def test_server_tags_name_the_commit():
    tags = server_tags(load_profile("fake"), ("0123456789abcdef", True))
    assert (tags["server_sha"], tags["mlflow.source.git.commit"]) == ("0123456-dirty", "0123456789abcdef")
    assert server_tags(load_profile("fake"), None)["server_sha"] == "unknown"


# MARK: - REST


class FakeMlflow:
    """Answers the REST calls a run needs and records them."""

    def __init__(self, experiment_exists: bool = False, delay: float = 0.0):
        self.calls: list[tuple[str, dict]] = []
        self.experiment_exists = experiment_exists
        self.delay = delay

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if self.delay:
            await asyncio.sleep(self.delay)
        path = request.url.path.removeprefix("/api/2.0/mlflow/")
        body = json.loads(request.content) if request.content else dict(request.url.params)
        self.calls.append((path, body))
        if path == "experiments/get-by-name":
            if not self.experiment_exists:
                return httpx.Response(404, json={"error_code": "RESOURCE_DOES_NOT_EXIST"})
            return httpx.Response(200, json={"experiment": {"experiment_id": "12"}})
        if path == "experiments/create":
            self.experiment_exists = True
            return httpx.Response(200, json={"experiment_id": "12"})
        if path == "runs/create":
            return httpx.Response(200, json={"run": {"info": {"run_id": f"run{len(self.calls)}"}}})
        return httpx.Response(200, json={})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


async def test_session_becomes_one_finished_run():
    mlflow = FakeMlflow()
    runs = SessionRuns("http://mlflow.test", "watchtalk-sessions", SERVER, transport=mlflow.transport(),
                       clock=lambda: 1_800_000_000.0)
    runs.log(watch_summary())
    await runs.drain()
    assert [path for path, _ in mlflow.calls] == [
        "experiments/get-by-name", "experiments/create", "runs/create", "runs/log-batch", "runs/update"
    ]
    create = mlflow.calls[2][1]
    assert create["experiment_id"] == "12" and create["run_name"] == "local Watch8,4 b30df249"
    assert create["start_time"] == 1_800_000_000_000 - 23_500
    assert {"key": "server_sha", "value": "abc1234"} in create["tags"]
    batch = {m["key"]: m["value"] for m in mlflow.calls[3][1]["metrics"]}
    replies = [m for m in mlflow.calls[3][1]["metrics"] if m["key"] == "first_audio_ms"]
    assert [(m["step"], m["value"]) for m in replies] == [(1, 900), (2, 1500), (3, 1200), (4, 2600)]
    assert {m["timestamp"] for m in replies} == {1_800_000_000_000}
    assert (batch["answer_rate"], batch["false_cancels"]) == (0, 3)
    assert mlflow.calls[4][1] == {"run_id": "run3", "status": "FINISHED", "end_time": 1_800_000_000_000}

    runs.log(watch_summary())
    await runs.drain()
    assert [path for path, _ in mlflow.calls[5:]] == ["runs/create", "runs/log-batch", "runs/update"]


async def test_a_long_calls_replies_fit_mlflows_batch_limit():
    stub = MlflowStub()
    runs = SessionRuns(stub.uri, "long", SERVER)
    try:
        runs.log(watch_summary(first_audio_ms=list(range(1, 1251))))
        await runs.drain()
        (run,) = stub.runs_in("long")
        rest = MlflowRest(stub.uri)
        assert await rest.reply_history("run1") == list(range(1, 1251))
        await rest.close()
    finally:
        stub.close()
    assert run["metrics"]["first_audio_turns"] == 1250 and run["info"]["status"] == "FINISHED"


async def test_mlflow_down_costs_one_warning_and_never_raises():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    warnings = []
    sink = logger.add(lambda message: warnings.append(message), level="WARNING")
    try:
        runs = SessionRuns("http://mlflow.test", transport=httpx.MockTransport(refuse))
        runs.log(watch_summary())
        await runs.drain()
    finally:
        logger.remove(sink)
    assert len(warnings) == 1 and "run not logged to MLflow (ConnectError)" in warnings[0]


async def test_slow_mlflow_never_holds_up_the_caller():
    mlflow = FakeMlflow(experiment_exists=True, delay=0.5)
    runs = SessionRuns("http://mlflow.test", transport=mlflow.transport())
    started = time.monotonic()
    runs.log(watch_summary())
    assert time.monotonic() - started < 0.05
    await runs.drain()
    assert [path for path, _ in mlflow.calls][-1] == "runs/update"


def test_off_without_tracking_uri():
    runs = SessionRuns(None)
    assert not runs.enabled
    runs.log(watch_summary())  # No event loop needed: nothing is scheduled.


async def test_search_and_get_run():
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("runs/search"):
            body = json.loads(request.content)
            assert body["filter"] == "tags.session_id = 's1'" and body["experiment_ids"] == ["12"]
            return httpx.Response(200, json={"runs": [{"info": {"run_id": "r1", "status": "FINISHED"}}]})
        assert request.url.params["run_id"] == "r1"
        return httpx.Response(200, json={"run": {"info": {"run_id": "r1"}, "data": {"metrics": []}}})

    rest = MlflowRest("http://mlflow.test/", transport=httpx.MockTransport(handle))
    (run,) = await rest.search_runs("12", "tags.session_id = 's1'")
    assert (await rest.get_run(run["info"]["run_id"]))["info"]["run_id"] == "r1"
    await rest.close()


@pytest.mark.parametrize("status", [400, 500])
async def test_rest_errors_name_the_call(status):
    rest = MlflowRest("http://mlflow.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json={"error_code": "INVALID_PARAMETER_VALUE"})
    ))
    with pytest.raises(Exception, match="runs/update: HTTP"):
        await rest.update_run("r1")
    await rest.close()


# MARK: - End to end (`fake` profile)


@pytest.fixture
def mlflow_stub():
    stub = MlflowStub()
    yield stub
    stub.close()


async def wait_for_runs(stub: MlflowStub, experiment: str, count: int, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runs = [r for r in stub.runs_in(experiment) if r["info"]["status"] == "FINISHED"]
        if len(runs) >= count:
            return runs
        await asyncio.sleep(0.1)
    raise AssertionError(f"{len(stub.runs_in(experiment))} runs in {experiment}, expected {count}")


async def test_every_session_is_one_run(tmp_path, mlflow_stub):
    server = start_server(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=mlflow_stub.uri,
                          WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT="sessions-e2e")
    try:
        conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=800,
                                    after_speech="silence", timeout=40)
        result = await conversation.run()
        assert result.violations == []
        async with connect_ws(server) as ws:  # The Watch's client info, hung up at once.
            ready = await start_session(ws)
            await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup",
                                      "stats": {"stall_rebuilds": 0, "output_route": "Speaker"}}))
            await expect_closed(ws)
        runs = await wait_for_runs(mlflow_stub, "sessions-e2e", 2)
    finally:
        server.stop()
    by_session = {run["tags"]["session_id"]: run for run in runs}
    assert set(by_session) == {result.session_id, ready["session_id"]}

    talk = by_session[result.session_id]
    summary = server.summary_for(result.session_id)
    assert summary["quality"]["model_turns"] == 2
    assert talk["metrics"]["answer_rate"] == 1 and talk["metrics"]["cut_off_replies"] == 1
    assert talk["metrics"]["first_audio_turns"] == len(summary["first_audio_ms"])
    assert [m["value"] for m in talk["history"]["first_audio_ms"]] == summary["first_audio_ms"]
    assert (talk["tags"]["profile"], talk["tags"]["source"], talk["tags"]["platform"]) == (
        "fake", "testclient", "macOS"
    )
    assert talk["tags"]["server_sha"] != "unknown" and talk["tags"]["route"] == "direct"
    assert talk["info"]["end_time"] - talk["info"]["start_time"] == pytest.approx(summary["duration_s"] * 1000, abs=50)

    watch = by_session[ready["session_id"]]
    assert (watch["tags"]["source"], watch["tags"]["device_model"], watch["tags"]["watch_output_route"]) == (
        "watch", "Watch7,8", "Speaker"
    )
    assert "answer_rate" not in watch["metrics"] and watch["metrics"]["watch_stall_rebuilds"] == 0


async def test_calls_are_unaffected_when_mlflow_is_down(tmp_path):
    server = start_server(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI="http://127.0.0.1:9")
    try:
        conversation = Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                    after_speech="silence", timeout=20)
        result = await conversation.run()
        assert result.violations == [] and [t.reason for t in result.turns] == ["completed"]
        server.wait_for_log(f"Session {result.session_id}: run not logged to MLflow")
        assert server.summary_for(result.session_id)["quality"]["answered"] == 1
    finally:
        server.stop()


async def test_benchmark_tags_one_run_per_fixture(tmp_path, mlflow_stub):
    server = start_server(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=mlflow_stub.uri,
                          WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT="sessions-bench")
    rest = MlflowRest(mlflow_stub.uri)
    fixtures = [BY_NAME["quiet-question"], BY_NAME["barge-in"]]
    try:
        failures = await run_benchmark(server.url, server.token, fixtures, 1, rest, "sessions-bench", "B1")
    finally:
        await rest.close()
        server.stop()
    assert failures == 0
    runs = sorted(mlflow_stub.runs_in("sessions-bench"), key=lambda r: r["info"]["start_time"])
    assert [(r["tags"]["fixture"], r["tags"]["source"], r["tags"]["benchmark"]) for r in runs] == [
        ("quiet-question", "benchmark", "B1"), ("barge-in", "benchmark", "B1")
    ]
    assert [r["info"]["run_name"] for r in runs] == ["quiet-question B1 #1", "barge-in B1 #1"]
    assert all(r["metrics"]["client_completed"] == 1 and r["metrics"]["client_violations"] == 0 for r in runs)
