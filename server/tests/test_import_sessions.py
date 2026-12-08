"""Importing older sessions from a server log as runs."""

import json
import time
from datetime import datetime

import pytest

from watchtalk_server.import_sessions import import_lines, main
from watchtalk_server.session_runs import MlflowRest

from .mlflow_stub import MlflowStub
from .test_session_runs import watch_summary


def line(summary: dict, when: str = "2026-11-20 08:15:30.250") -> str:
    prefix = f"{when} | INFO     | watchtalk_server.session:run:144 - " if when else ""
    return prefix + json.dumps(summary, separators=(",", ":")) + "\n"


def session(name: str, replies: list[int], **overrides) -> dict:
    """A summary from before `quality` and `route` were logged."""
    summary = watch_summary(session_id=name, first_audio_ms=replies, **overrides)
    del summary["route"]
    return summary


@pytest.fixture
def stub():
    server = MlflowStub()
    yield server
    server.close()


@pytest.fixture
async def rest(stub):
    client = MlflowRest(stub.uri)
    yield client
    await client.close()


LOG = [
    "2026-11-20 08:00:00.000 | INFO     | watchtalk_server.app:main:110 - WatchTalk server on 127.0.0.1:8766\n",
    line(session("a", [900, 1500])),
    line(session("b", [], client={"app": "WatchTalk-testclient", "platform": "macOS"}), "2026-11-20 09:00:00.000"),
    "\x1b[32m" + line(session("c", [700]), "2026-11-21 09:00:00.000"),
]


# MARK: - Contents


async def test_a_session_becomes_a_run_with_its_original_times(stub, rest):
    assert await import_lines(LOG, rest, "e") == {"imported": 3}
    run = next(r for r in stub.runs_in("e") if r["tags"]["session_id"] == "a")
    ended = round(datetime.fromisoformat("2026-11-20 08:15:30.250").timestamp() * 1000)
    assert (run["info"]["start_time"], run["info"]["end_time"]) == (ended - 23_500, ended)
    assert run["info"]["status"] == "FINISHED"
    assert [m["value"] for m in run["history"]["first_audio_ms"]] == [900, 1500]
    assert run["metrics"]["first_audio_p90_ms"] == 1500 and run["metrics"]["false_cancels"] == 3
    tags = run["tags"]
    assert (tags["source"], tags["profile"], tags["server_sha"], tags["imported"]) == (
        "watch", "local", "unknown", "true"
    )
    # The log does not say which models ran or which route it was.
    assert not {"llm", "stt", "tts", "kind", "route"} & set(tags)


async def test_only_the_wanted_platform(stub, rest):
    assert await import_lines(LOG, rest, "e", platform="watchOS") == {"imported": 2}
    assert {r["tags"]["session_id"] for r in stub.runs_in("e")} == {"a", "c"}


async def test_lines_without_a_time_or_an_id_are_reported(stub, rest):
    lines = [line(session("a", []), ""), line(session("x' OR 1", []))]
    assert await import_lines(lines, rest, "e") == {"unreadable": 2}
    assert stub.runs_in("e") == []


# MARK: - Idempotence


async def test_importing_again_changes_nothing(stub, rest):
    await import_lines(LOG, rest, "e")
    before = json.dumps(stub.runs, sort_keys=True)
    assert await import_lines(LOG + LOG, rest, "e", fill_replies=True) == {"skipped": 3}
    assert json.dumps(stub.runs, sort_keys=True) == before


async def test_a_live_run_is_skipped_and_fill_replies_only_adds_its_times(stub, rest):
    experiment = await rest.experiment_id("e")
    run_id = await rest.create_run(experiment, "live", 1, {"session_id": "a", "server_sha": "abc1234"})
    await rest.log_batch(run_id, {"model_turns": 2, "first_audio_turns": 2})
    await rest.update_run(run_id, end_ms=2)
    assert await import_lines(LOG[:2], rest, "e") == {"skipped": 1}
    assert "first_audio_ms" not in stub.runs[run_id]["metrics"]
    assert await import_lines(LOG[:2], rest, "e", fill_replies=True) == {"filled": 1}
    assert await rest.reply_history(run_id) == [900, 1500]
    run = stub.runs[run_id]
    assert run["tags"] == {"session_id": "a", "server_sha": "abc1234"} and run["info"]["start_time"] == 1
    assert await import_lines(LOG[:2], rest, "e", fill_replies=True) == {"skipped": 1}
    assert len(stub.runs) == 1


async def test_a_run_that_never_got_its_metrics_is_finished_not_doubled(stub, rest):
    experiment = await rest.experiment_id("e")
    run_id = await rest.create_run(experiment, "cut off", 1, {"session_id": "a", "server_sha": "abc1234"})
    assert await import_lines(LOG[:2], rest, "e") == {"finished": 1}
    run = stub.runs[run_id]
    assert len(stub.runs) == 1 and run["info"]["status"] == "FINISHED" and run["metrics"]["first_audio_turns"] == 2
    assert run["tags"]["server_sha"] == "abc1234"


async def test_a_run_still_being_sent_is_left_alone(stub, rest):
    experiment = await rest.experiment_id("e")
    await rest.create_run(experiment, "now", 1, {"session_id": "a"})
    now = datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d %H:%M:%S.%f")
    assert await import_lines([line(session("a", [900]), now)], rest, "e") == {"skipped": 1}
    assert "model_turns" not in stub.runs["run1"]["metrics"]


# MARK: - Command line


def test_dry_run_writes_nothing(stub, tmp_path, capsys, monkeypatch):
    log = tmp_path / "server.log"
    log.write_text("".join(LOG))
    arguments = ["--tracking-uri", stub.uri, "--experiment", "e", "--platform", "watchOS", str(log)]
    assert main(["--dry-run", *arguments]) == 0
    assert "would be imported into e: 2" in capsys.readouterr().out
    assert stub.experiments == {} and stub.runs == {}
    assert main(arguments) == 0
    assert "imported into e: 2" in capsys.readouterr().out and len(stub.runs) == 2
