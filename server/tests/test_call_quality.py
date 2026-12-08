"""Weekly and batch figures pooled from session runs, and the reader's behavior with MLflow slow or down."""

import asyncio
import json
import random
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from watchtalk_server.call_quality import (
    RunReader,
    RunsUnavailable,
    batches,
    call_from_run,
    filter_options,
    pooled,
    releases,
    week_of,
    weekly,
)
from watchtalk_server.import_sessions import import_lines
from watchtalk_server.latency import aggregate
from watchtalk_server.quality import percentile
from watchtalk_server.session_runs import MlflowRest, run_metrics, run_tags

from .mlflow_stub import MlflowStub
from .test_session_runs import SERVER, watch_summary

UTC_ZONE = ZoneInfo("UTC")

# MARK: - Runs


def at(text: str) -> int:
    return round(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


def quality(answered: int, false_cancels: int = 0, unanswered: int = 0, **counts) -> dict:
    turns = answered + false_cancels + unanswered
    return {"model_turns": turns, "answered": answered, "false_cancels": false_cancels, "unanswered": unanswered,
            **counts}


def run_of(session: str, started: str, replies: list[int], counts: dict | None = None, tags: dict | None = None,
           **summary) -> dict:
    """A session run as MLflow returns it."""
    body = watch_summary(session_id=session, first_audio_ms=replies, quality=counts or quality(len(replies)), **summary)
    all_tags = {**run_tags(body, SERVER), **(tags or {})}
    return {
        "info": {"run_id": session, "start_time": at(started), "status": "FINISHED"},
        "data": {
            "tags": [{"key": k, "value": v} for k, v in all_tags.items() if v is not None],
            "metrics": [{"key": k, "value": float(v)} for k, v in run_metrics(body).items()],
        },
    }


def call(session: str, started: str, replies: list[int], counts: dict | None = None, tags: dict | None = None,
         history: bool = True, **summary):
    run = run_of(session, started, replies, counts, tags, **summary)
    return call_from_run(run, tuple(replies) if history else None)


# MARK: - One call


def test_a_call_reads_back_its_run():
    found = call("s1", "2026-11-23T10:00:00", [900, 1500, 1200], quality(3, 1, tool_calls=2, tool_errors=1))
    row = found.row()
    assert (row["session_id"], row["replies_ms"], row["reply_count"]) == ("s1", [900, 1500, 1200], 3)
    assert (row["p50_ms"], row["p90_ms"], row["max_ms"]) == (1200, 1500, 1500)
    assert row["turns"]["false_cancels"] == 1 and row["answer_rate"] == 0.75
    assert (row["profile"], row["server_sha"], row["model"], row["route"]) == (
        "local", "abc1234", "qwen3.6:35b-mlx", "cloudflare_tunnel"
    )
    detail = found.detail()
    assert detail["watch"]["stall_rebuilds"] == 1 and detail["watch"]["output_route"] == "Speaker"
    assert detail["turns"]["tool_errors"] == 1 and detail["end_reason"] == "client_requested"


@pytest.mark.parametrize(
    ("replies", "known", "in_order"),
    [([], (), True), ([700], (700,), True), ([1500, 900], (900, 1500), False), ([900, 1500, 1200], None, True)],
)
def test_reply_times_of_runs_from_before_they_were_logged(replies, known, in_order):
    """Nearest rank: one or two replies are the percentiles themselves; of three, one is lost."""
    found = call("s1", "2026-11-23T10:00:00", replies, history=False)
    assert (found.replies, found.replies_in_order, found.reply_count) == (known, in_order, len(replies))


def test_runs_that_are_not_whole_sessions_are_left_out():
    run = run_of("s1", "2026-11-23T10:00:00", [900])
    run["data"]["metrics"] = []
    assert call_from_run(run) is None
    assert call_from_run({"info": {"run_id": "x"}, "data": {}}) is None


def test_only_known_tags_leave_the_server():
    tags = {"transcript": "what is the weather", "client_note": "hello", "mlflow.user": "someone"}
    blob = json.dumps(call("s1", "2026-11-23T10:00:00", [900], tags=tags).detail())
    assert "weather" not in blob and "hello" not in blob and "someone" not in blob


# MARK: - Weeks


def test_weeks_start_on_monday_in_the_owners_zone():
    sunday_night = at("2026-11-23T04:30:00")  # Sunday 22:30 in Chicago, Monday in UTC.
    assert week_of(sunday_night, UTC_ZONE).isoformat() == "2026-11-23"
    assert week_of(sunday_night, ZoneInfo("America/Chicago")).isoformat() == "2026-11-16"
    # A week with a clock change still starts at the local midnight.
    assert week_of(at("2026-11-02T05:30:00"), ZoneInfo("America/Chicago")).isoformat() == "2026-10-26"
    assert week_of(at("2026-11-02T06:30:00"), ZoneInfo("America/Chicago")).isoformat() == "2026-11-02"


def test_a_week_pools_turns_and_never_averages_calls():
    calls = [
        call("a", "2026-11-23T10:00:00", [1000] * 9, quality(9)),
        call("b", "2026-11-24T10:00:00", [5000], quality(1, 3)),
    ]
    (week,) = weekly(calls, UTC_ZONE)["weeks"]
    assert (week["week"], week["end"], week["sessions"]) == ("2026-11-23", "2026-11-29", 2)
    # Averaging the calls would give p90 3000 and answer rate 0.625.
    assert (week["p50_ms"], week["p90_ms"], week["max_ms"]) == (1000, 1000, 5000)
    assert week["answer_rate"] == 10 / 13 and week["turns"]["false_cancels"] == 3


def test_only_watch_calls_count():
    calls = [
        call("a", "2026-11-23T10:00:00", [1000]),
        call("b", "2026-11-23T11:00:00", [9000], tags={"source": "testclient"}),
        call("c", "2026-11-23T12:00:00", [9000], tags={"source": "benchmark"}),
    ]
    (week,) = weekly(calls, UTC_ZONE)["weeks"]
    assert (week["sessions"], week["max_ms"]) == (1, 1000)


def test_missing_reply_times_are_counted_and_left_out():
    calls = [
        call("a", "2026-11-23T10:00:00", [1000, 1100]),
        call("b", "2026-11-23T11:00:00", [4000, 4100, 4200], history=False),
    ]
    (week,) = weekly(calls, UTC_ZONE)["weeks"]
    assert (week["reply_count"], week["replies_missing"], week["p90_ms"]) == (5, 3, 1100)


def test_the_twenty_turn_rule_and_the_flags():
    calls = [
        call("tiny", "2026-11-09T10:00:00", [900] * 19, quality(19)),
        call("base", "2026-11-16T10:00:00", [1000] * 20, quality(20)),
        call("same", "2026-11-23T10:00:00", [1500] * 20, quality(19, 1)),
        call("worse", "2026-11-30T10:00:00", [2500] * 20, quality(17, 3)),
    ]
    result = weekly(calls, UTC_ZONE)
    assert result["baseline"] == {
        "answer": {"week": "2026-11-16", "answer_rate": 1.0}, "p90": {"week": "2026-11-16", "p90_ms": 1000}
    }
    tiny, base, same, worse = result["weeks"]
    unjudged = {"judged": False, "met": None, "flagged": None}
    assert tiny["p90_ms"] == 900 and tiny["p90_verdict"] == unjudged and tiny["answer_verdict"] == unjudged
    assert base["p90_verdict"] == {"judged": True, "met": True, "flagged": None}
    assert same["p90_verdict"] == {"judged": True, "met": True, "flagged": False}
    assert same["answer_verdict"] == {"judged": True, "met": True, "flagged": False}
    assert worse["p90_verdict"] == {"judged": True, "met": False, "flagged": True}
    assert worse["answer_verdict"] == {"judged": True, "met": False, "flagged": True}


def test_a_week_is_judged_on_answers_though_few_replies_came():
    """Most turns unanswered: too few reply times for a p90, but the answer rate must still show it."""
    (week,) = weekly([call("a", "2026-11-23T10:00:00", [900] * 5, quality(5, 20))], UTC_ZONE)["weeks"]
    assert week["answer_verdict"] == {"judged": True, "met": False, "flagged": None}
    assert week["p90_verdict"]["judged"] is False


def test_filters_narrow_the_weeks_but_not_the_baseline():
    other = {"server_sha": "def5678", "llm": "gemma4:12b-mlx", "route": "tailscale_serve"}
    calls = [
        call("base", "2026-11-16T10:00:00", [1000] * 20, quality(20)),
        call("new", "2026-11-23T10:00:00", [1800] * 20, quality(20), tags=other),
        call("old", "2026-11-23T11:00:00", [1000], tags={"llm": None, "route": None}),
    ]
    assert filter_options(calls) == {
        "profile": ["local"], "server_sha": ["abc1234", "def5678"],
        "model": ["gemma4:12b-mlx", "qwen3.6:35b-mlx", "unknown"],
        "route": ["cloudflare_tunnel", "tailscale_serve", "unknown"],
    }
    result = weekly(calls, UTC_ZONE, {"server_sha": "def5678"})
    (week,) = result["weeks"]
    assert (week["week"], week["sessions"]) == ("2026-11-23", 1)
    assert result["baseline"]["p90"]["week"] == "2026-11-16" and week["p90_verdict"]["flagged"] is True


# MARK: - Releases


def versions(*pairs: tuple[str, str | None, str | None]) -> list:
    return [
        call(f"s{index}", started, [900], tags={"server_sha": sha, "app_version": app})
        for index, (started, sha, app) in enumerate(pairs)
    ]


def marks(calls) -> list[tuple]:
    return [(r["kind"], r["value"], r["session_id"]) for r in releases(calls, UTC_ZONE)]


def test_a_release_is_the_first_call_on_another_commit_or_app_version():
    calls = versions(
        ("2026-11-16T10:00:00", "aaa", "0.1.0"),
        ("2026-11-17T10:00:00", "aaa", "0.1.0"),
        ("2026-11-25T10:00:00", "bbb", "0.1.0"),
        ("2026-11-26T10:00:00", "bbb", "0.2.0"),
        ("2026-11-27T10:00:00", "aaa", "0.2.0"),  # Rolled back.
    )
    assert marks(reversed(calls)) == [("server", "bbb", "s2"), ("watch", "0.2.0", "s3"), ("server", "aaa", "s4")]
    first = releases(calls, UTC_ZONE)[0]
    assert (first["week"], first["day"], first["started"]) == ("2026-11-23", "2026-11-25", "2026-11-25T10:00:00+00:00")


def test_calls_without_a_recorded_commit_are_not_releases():
    calls = versions(
        ("2026-11-16T10:00:00", "unknown", "0.1.0"),
        ("2026-11-17T10:00:00", "aaa", "0.1.0"),
        ("2026-11-18T10:00:00", "unknown", None),
        ("2026-11-19T10:00:00", "aaa", "0.1.0"),
    )
    # The first recorded commit after unrecorded ones is marked; a gap is not a change.
    assert marks(calls) == [("server", "aaa", "s1")]
    assert marks(versions(("2026-11-16T10:00:00", "aaa", "0.1.0"))) == [] and releases([], None) == []


def test_only_watch_calls_make_releases_and_days_are_in_the_owners_zone():
    calls = versions(("2026-11-16T10:00:00", "aaa", "1"), ("2026-11-23T04:30:00", "bbb", "1"))
    calls.append(call("b", "2026-11-17T10:00:00", [900], tags={"source": "benchmark", "server_sha": "ccc"}))
    (release,) = releases(calls, ZoneInfo("America/Chicago"))
    assert (release["value"], release["day"], release["week"]) == ("bbb", "2026-11-22", "2026-11-16")


# MARK: - The same numbers as watchtalk-latency


def random_log(seed: int) -> list[str]:
    """Watch sessions within one week, as the server logs them."""
    rng = random.Random(seed)
    lines = []
    for index in range(12):
        replies = [rng.randint(600, 6000) for _ in range(rng.randint(0, 7))]
        timeline = []
        clock = 1000
        for _ in replies:
            timeline += [[clock, "llm_started"], [clock + 900, "bot_started"], [clock + 1900, "bot_stopped"]]
            clock += 4000
        for _ in range(rng.randint(0, 2)):
            timeline += [[clock, "llm_started"], [clock + 300, "interrupted"]]
            clock += 3000
        summary = watch_summary(session_id=f"log-{seed}-{index}", first_audio_ms=replies, timeline=timeline,
                                duration_s=clock / 1000 + 5)
        lines.append(f"2026-11-{24 + index % 4} 1{index % 10}:00:00.000 | INFO     | watchtalk_server.session:run:144 - "
                     f"{json.dumps(summary, separators=(',', ':'))}\n")
    return lines


@pytest.mark.parametrize("seed", range(5))
async def test_the_week_matches_watchtalk_latency_over_the_same_sessions(seed):
    lines = random_log(seed)
    (report,) = aggregate(lines)
    stub = MlflowStub()
    rest = MlflowRest(stub.uri)
    try:
        await import_lines(lines, rest, "e")
        calls = await RunReader(stub.uri, "e").calls()
    finally:
        await rest.close()
        stub.close()
    (week,) = weekly(calls, None)["weeks"]
    assert (week["sessions"], week["reply_count"], week["replies_missing"]) == (
        report.sessions, len(report.turns_ms), 0
    )
    assert week["p50_ms"] == percentile(report.turns_ms, 50) and week["p90_ms"] == percentile(report.turns_ms, 90)
    assert week["max_ms"] == max(report.turns_ms)
    assert week["turns"] == report.turns.as_dict() and week["answer_rate"] == report.turns.answer_rate


# MARK: - Benchmark


def bench(fixture: str, batch: str, session: str, replies: list[int], counts: dict | None = None, sha="abc1234",
          history: bool = True):
    tags = {"source": "benchmark", "fixture": fixture, "benchmark": batch, "server_sha": sha}
    day = "2026-11-24" if batch == "B1" else "2026-11-25"
    return call(session, f"{day}T10:00:00", replies, counts, tags, history=history)


def test_batches_pool_each_fixture_and_judge_it():
    calls = [
        bench("quiet-question", "B1", "1", [1200]),
        bench("quiet-question", "B1", "2", [1600]),
        bench("barge-in", "B1", "3", [1100, 1300], quality(2, cut_off=1), history=False),
        bench("background-voices", "B1", "4", [900, 1000, 1700], quality(3, 3, cut_off=2), history=False),
        bench("quiet-question", "B2", "5", [2100], sha="def5678"),
        call("w", "2026-11-25T10:00:00", [5000]),
    ]
    newest, oldest = batches(calls)
    assert (newest["batch"], newest["server_sha"], oldest["sessions"]) == ("B2", ["def5678"], 4)
    (slow,) = newest["fixtures"]
    assert slow["p90_verdict"] == {"judged": True, "met": False, "flagged": True}
    by_name = {entry["fixture"]: entry for entry in oldest["fixtures"]}
    quiet = by_name["quiet-question"]
    assert (quiet["sessions"], quiet["p50_ms"], quiet["p90_ms"], quiet["answer_rate"]) == (2, 1200, 1600, 1)
    assert quiet["answer_verdict"]["met"] is True and quiet["p90_verdict"]["flagged"] is False
    assert by_name["barge-in"]["p90_ms"] == 1300 and by_name["barge-in"]["turns"]["cut_off"] == 1
    # Three replies from before reply times were logged: the pooled p90 is not known.
    voices = by_name["background-voices"]
    assert voices["p90_ms"] is None and voices["replies_missing"] == 3
    assert voices["answer_verdict"] == {"judged": True, "met": None, "flagged": True}


def test_pool_of_nothing():
    assert pooled([]).as_dict()["p90_ms"] is None and weekly([], None)["weeks"] == [] and batches([]) == []


# MARK: - Reader


@pytest.fixture
def stub():
    server = MlflowStub()
    yield server
    server.close()


async def fill(stub: MlflowStub, count: int):
    rest = MlflowRest(stub.uri)
    experiment = await rest.experiment_id("e")
    for index in range(count):
        run_id = await rest.create_run(experiment, "r", at("2026-11-24T10:00:00") + index, {
            "session_id": f"s{index}", "source": "watch"
        })
        await rest.log_batch(run_id, run_metrics(watch_summary(first_audio_ms=[index, 5])), replies=[index, 5])
        await rest.update_run(run_id)
    await rest.close()


async def test_reads_every_page_once_and_keeps_it_for_a_moment(stub):
    await fill(stub, 205)
    now = [0.0]
    reader = RunReader(stub.uri, "e", clock=lambda: now[0])
    stub.requests.clear()
    calls, again = await asyncio.gather(reader.calls(), reader.calls())
    assert again is calls and len(calls) == 205 and calls[0].session_id == "s204"
    assert calls[0].replies == (204, 5) and calls[0].replies_in_order
    assert stub.requests.count("runs/search") == 3 and stub.requests.count("metrics/get-history") == 205
    await reader.calls()
    assert stub.requests.count("runs/search") == 3
    now[0] = 60
    assert len(await reader.calls()) == 205
    # Reply times of known runs are not read again.
    assert stub.requests.count("runs/search") == 6 and stub.requests.count("metrics/get-history") == 205


async def test_a_missing_experiment_is_empty_and_is_not_created(stub):
    assert await RunReader(stub.uri, "none").calls() == []
    assert stub.experiments == {}


async def test_off_and_down():
    with pytest.raises(RunsUnavailable, match="off"):
        await RunReader(None, "e").calls()
    attempts = []

    def refuse(request):
        attempts.append(request)
        raise httpx.ConnectError("refused", request=request)

    now = [0.0]
    reader = RunReader("http://mlflow.test", "e", httpx.MockTransport(refuse), clock=lambda: now[0])
    for _ in range(3):
        with pytest.raises(RunsUnavailable, match="down"):
            await reader.calls()
    assert len(attempts) == 1  # The failure is repeated without another try...
    now[0] = 10
    with pytest.raises(RunsUnavailable, match="down"):
        await reader.calls()
    assert len(attempts) == 2  # ...for a moment.


@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.Response(200, text="<html>"), httpx.Response(200, json=[])])
async def test_an_answer_that_is_not_mlflows_is_down(answer):
    reader = RunReader("http://mlflow.test", "e", httpx.MockTransport(lambda request: answer))
    with pytest.raises(RunsUnavailable, match="down"):
        await reader.calls()


async def test_a_slow_mlflow_never_holds_the_event_loop():
    async def slow(request):
        await asyncio.sleep(0.4)
        return httpx.Response(404, json={"error_code": "RESOURCE_DOES_NOT_EXIST"})

    reader = RunReader("http://mlflow.test", "e", httpx.MockTransport(slow))
    read = asyncio.create_task(reader.calls())
    longest, last = 0.0, time.monotonic()
    while not read.done():
        await asyncio.sleep(0.01)
        longest, last = max(longest, time.monotonic() - last), time.monotonic()
    assert await read == [] and longest < 0.2
