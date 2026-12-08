"""Fixture benchmark for call quality: the same speech every run, so a drop points to a change.

Runs each fixture as one test-client session against a running server, then
finds that session's MLflow run (the server logs it, `session_runs`) and tags
it with the fixture, `source=benchmark`, and this batch's id. Prints one row
per session from the run's metrics.

```text
[watchtalk-benchmark] -> fixture WAV -> watchtalk-testclient session -> [server] -> session run in MLflow
                   -> finds the run by session_id -> tags fixture, source, benchmark -> report
```

    uv run watchtalk-benchmark --url ws://127.0.0.1:8796/ws
    uv run watchtalk-benchmark --url ws://127.0.0.1:8796/ws --repeat 5 --fixture quiet-question

The server needs `WATCHTALK_MLFLOW_TRACKING_URI`; the benchmark reads the same
variable (and `WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT`) from the environment or
the server's `.env`, or `--tracking-uri` and `--experiment`. The token is the
test client's (`WATCHTALK_TOKEN` or the first `WATCHTALK_TOKENS` entry). Run it
against the `local` profile after a server or model change.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import dotenv_values

from watchtalk_server.config import DEFAULT_MLFLOW_SESSIONS_EXPERIMENT, SERVER_ROOT
from watchtalk_server.session_runs import MlflowRest
from watchtalk_server.testclient import Conversation, Result, default_token, read_uplink_wav

FIXTURE_DIR = SERVER_ROOT / "tests" / "fixtures"
# How long the server may take to send a session's run after the session ends.
RUN_WAIT_SECONDS = 15.0
# Pause between sessions, so one session's end never overlaps the next one's start.
GAP_SECONDS = 1.0

# MARK: - Fixtures


@dataclass(frozen=True)
class Fixture:
    name: str
    wav: Path
    what: str
    barge_in_ms: int | None = None
    timeout: float = 45.0


FIXTURES = [
    Fixture("quiet-question", FIXTURE_DIR / "question.wav", "One question in a quiet room."),
    Fixture(
        "background-voices",
        FIXTURE_DIR / "benchmark" / "background-voices.wav",
        "The same question, then two voices talking nearby in short lines with pauses.",
        timeout=75.0,
    ),
    Fixture(
        "barge-in",
        FIXTURE_DIR / "question.wav",
        "The question, then the same question again 800 ms into the reply.",
        barge_in_ms=800,
    ),
    Fixture("tool-question", FIXTURE_DIR / "benchmark" / "what-time.wav", "What time is it (a tool until now the time note)."),
]
BY_NAME = {fixture.name: fixture for fixture in FIXTURES}

# Metrics printed per session, from the session's run.
REPORT_METRICS = (
    "answer_rate", "false_cancels", "cut_off_replies", "model_turns", "first_audio_p90_ms", "tool_calls", "tool_errors",
    # Where the time went, p50 over the session's turns.
    "stage/transcription_ms/p50", "stage/llm_ttft_ms/p50", "stage/llm_inference_ms/p50",
    "stage/speech_synthesis_ms/p50", "stage/tokens_per_s/p50",
)
LABELS = (
    "answered", "false cancels", "cut off", "turns", "p90 ms", "tools", "tool errors",
    "stt ms", "ttft ms", "llm ms", "tts ms", "tok/s",
)


# MARK: - Settings


def setting(name: str, default: str | None = None) -> str | None:
    """From the environment, else the server's `.env`."""
    value = os.environ.get(name) or dotenv_values(SERVER_ROOT / ".env").get(name) or ""
    return value.strip() or default


def batch_id(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


# MARK: - Runs


async def find_run(rest: MlflowRest, experiment_id: str, session_id: str,
                   wait: float = RUN_WAIT_SECONDS, poll: float = 0.5) -> dict | None:
    """The run the server logged for `session_id`, once finished (metrics in), waiting up to `wait`."""
    deadline = time.monotonic() + wait
    while True:
        runs = await rest.search_runs(experiment_id, f"tags.session_id = '{session_id}'", max_results=1)
        if runs and runs[0]["info"].get("status") == "FINISHED":
            return runs[0]
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll)


def client_metrics(result: Result) -> dict[str, float]:
    """What the test client saw, added to the server's run."""
    metrics: dict[str, float] = {
        "client_violations": len(result.violations),
        "client_completed": float(any(t.reason == "completed" for t in result.turns)),
    }
    if result.first_audio_ms:
        metrics["client_first_audio_ms"] = result.first_audio_ms[0]
    return metrics


async def tag_run(rest: MlflowRest, run: dict, fixture: Fixture, batch: str, index: int, result: Result) -> dict:
    run_id = run["info"]["run_id"]
    tags = {"fixture": fixture.name, "source": "benchmark", "benchmark": batch}
    await rest.log_batch(run_id, client_metrics(result), tags)
    await rest.update_run(run_id, name=f"{fixture.name} {batch} #{index}")
    return await rest.get_run(run_id)


def run_values(run: dict) -> dict[str, float]:
    return {m["key"]: m["value"] for m in run.get("data", {}).get("metrics", [])}


# MARK: - Report


def format_row(name: str, values: dict[str, float], violations: int) -> str:
    cells = []
    for key in REPORT_METRICS:
        value = values.get(key)
        if value is None:
            cells.append("-")
        elif key.endswith("_rate"):
            cells.append(f"{value:.0%}")
        else:
            cells.append(str(round(value)))
    return f"{name:<20}" + "".join(f"{c:>{len(label) + 2}}" for c, label in zip(cells, LABELS, strict=True)) + (
        f"{violations:>12}"
    )


def header() -> str:
    return f"{'fixture':<20}" + "".join(f"{label:>{len(label) + 2}}" for label in LABELS) + f"{'violations':>12}"


# MARK: - Runner


async def run_benchmark(url: str, token: str, fixtures: list[Fixture], repeat: int,
                        rest: MlflowRest | None, experiment: str, batch: str) -> int:
    experiment_id = await rest.experiment_id(experiment) if rest else None
    print(f"benchmark {batch}: {len(fixtures)} fixtures x {repeat}, url {url}")
    print(header())
    failures = 0
    for index in range(1, repeat + 1):
        for fixture in fixtures:
            conversation = Conversation(url, token, read_uplink_wav(fixture.wav), fixture.barge_in_ms,
                                        "silence", fixture.timeout)
            result = await conversation.run()
            values: dict[str, float] = {}
            if result.session_id is None:
                failures += 1
                print(f"{fixture.name:<20}  no session: {'; '.join(result.violations)}")
                continue
            if rest and experiment_id:
                run = await find_run(rest, experiment_id, result.session_id)
                if run is None:
                    failures += 1
                    print(f"{fixture.name:<20}  no MLflow run for session {result.session_id}")
                    continue
                values = run_values(await tag_run(rest, run, fixture, batch, index, result))
            print(format_row(fixture.name, values, len(result.violations)))
            await asyncio.sleep(GAP_SECONDS)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watchtalk-benchmark", description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws")
    parser.add_argument("--fixture", action="append", choices=sorted(BY_NAME),
                        help="run only this fixture (repeatable); default all")
    parser.add_argument("--repeat", type=int, default=1, help="sessions per fixture")
    parser.add_argument("--tracking-uri", help="MLflow server (default WATCHTALK_MLFLOW_TRACKING_URI)")
    parser.add_argument("--experiment", help="sessions experiment (default WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT)")
    parser.add_argument("--list", action="store_true", help="list the fixtures and exit")
    args = parser.parse_args(argv)

    if args.list:
        for fixture in FIXTURES:
            print(f"{fixture.name:<20}{fixture.what}")
        return 0
    token = default_token()
    if not token:
        print("watchtalk-benchmark: set WATCHTALK_TOKEN or WATCHTALK_TOKENS in the server .env", file=sys.stderr)
        return 2
    tracking_uri = args.tracking_uri or setting("WATCHTALK_MLFLOW_TRACKING_URI")
    experiment = args.experiment or setting("WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT", DEFAULT_MLFLOW_SESSIONS_EXPERIMENT)
    if not tracking_uri:
        print("watchtalk-benchmark: no MLflow tracking URI; sessions run but are not tagged", file=sys.stderr)
    fixtures = [BY_NAME[name] for name in args.fixture] if args.fixture else FIXTURES

    async def run() -> int:
        rest = MlflowRest(tracking_uri, timeout=10) if tracking_uri else None
        try:
            return await run_benchmark(args.url, token, fixtures, args.repeat, rest, experiment, batch_id())
        finally:
            if rest:
                await rest.close()

    failures = asyncio.run(run())
    if failures:
        print(json.dumps({"failures": failures}), file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
