"""Adds older sessions to the session runs, from saved server logs.

Session runs started on 2026-11-24; the log has the calls before that. Each
`session_summary` line becomes one run with its own start and end time, the
same metrics a live session gets, `server_sha=unknown` (the log does not name
the commit or the models) and `imported=true`.

```text
[server log] -> session_summary lines -> session id already a run? -yes-> skip
                                                                   -no--> run with its original times
```

    uv run watchtalk-import-sessions --platform watchOS --dry-run server.log
    uv run watchtalk-import-sessions --platform watchOS --fill-replies server.log

Safe to run again: a session that is already a run is skipped, and a run that
was created but never got its metrics is finished. `--fill-replies` also adds
the reply times to runs from before they were logged. The server's `.env`
names the MLflow server and the experiment, as for `watchtalk-benchmark`.
"""

import argparse
import asyncio
import re
import sys
import time
from collections import Counter
from collections.abc import Iterable
from datetime import datetime

from watchtalk_server.benchmark import setting
from watchtalk_server.call_quality import has_metrics
from watchtalk_server.config import DEFAULT_MLFLOW_SESSIONS_EXPERIMENT
from watchtalk_server.latency import summaries
from watchtalk_server.session_runs import REPLY_METRIC, MlflowRest, reply_times, run_tags, send_run

# MARK: - Constants

LINE_TIME = re.compile(r"^(?:\x1b\[[0-9;]*m)*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)")
SESSION_ID = re.compile(r"[0-9A-Za-z-]{1,64}")
# A run without metrics this soon after its session may still be on its way from the server.
SETTLED_SECONDS = 60.0


# MARK: - Reading the log


def timed_summaries(lines: Iterable[str]) -> Iterable[tuple[int | None, dict]]:
    """Each summary with its line's time in ms: when the session ended. The log's times are this Mac's local time."""
    for line in lines:
        for summary in summaries([line]):
            match = LINE_TIME.match(line)
            ended = round(datetime.fromisoformat(match.group(1)).timestamp() * 1000) if match else None
            yield ended, summary


# MARK: - Import


def imported_tags(summary: dict) -> dict[str, str]:
    """The run's tags; what the log does not say is left out or `unknown`."""
    server = {
        "profile": str(summary.get("profile", "")),
        "server_sha": "unknown",
        "imported": "true",
        "mlflow.source.name": "watchtalk-import-sessions",
    }
    return run_tags(summary, server)


def _has_replies(run: dict) -> bool:
    return any(metric["key"] == REPLY_METRIC for metric in run.get("data", {}).get("metrics", []))


async def import_lines(lines: Iterable[str], rest: MlflowRest, experiment: str, platform: str | None = None,
                       fill_replies: bool = False, dry_run: bool = False) -> Counter:
    """Imports the summaries; returns how many sessions were imported, finished, filled or skipped."""
    done: Counter = Counter()
    experiment_id = await (rest.find_experiment(experiment) if dry_run else rest.experiment_id(experiment))
    seen: set[str] = set()
    for ended_ms, summary in timed_summaries(lines):
        if platform and (summary.get("client") or {}).get("platform") != platform:
            continue
        session_id = str(summary.get("session_id", ""))
        if ended_ms is None or not SESSION_ID.fullmatch(session_id):
            done["unreadable"] += 1
            continue
        if session_id in seen:
            continue
        seen.add(session_id)
        found = []
        if experiment_id is not None:
            found = await rest.search_runs(experiment_id, f"tags.session_id = '{session_id}'")
        complete = next((run for run in found if has_metrics(run)), None)
        if complete is not None:
            replies = reply_times(summary)
            if fill_replies and replies and not _has_replies(complete):
                done["filled"] += 1
                if not dry_run:
                    await rest.log_batch(complete["info"]["run_id"], timestamp_ms=ended_ms, replies=replies)
            else:
                done["skipped"] += 1
            continue
        if found and time.time() * 1000 - ended_ms < SETTLED_SECONDS * 1000:
            done["skipped"] += 1
            continue
        done["finished" if found else "imported"] += 1
        if not dry_run:
            run_id = found[0]["info"]["run_id"] if found else None
            await send_run(rest, experiment_id, summary, imported_tags(summary), ended_ms, run_id)
    return done


# MARK: - Command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watchtalk-import-sessions", description=__doc__.split("\n\n")[0])
    parser.add_argument("logs", nargs="+", help="server log files")
    parser.add_argument("--platform", help="only sessions whose client platform matches, e.g. watchOS")
    parser.add_argument("--fill-replies", action="store_true",
                        help="also add reply times to runs from before they were logged")
    parser.add_argument("--dry-run", action="store_true", help="only say what would be done")
    parser.add_argument("--tracking-uri", help="MLflow server (default WATCHTALK_MLFLOW_TRACKING_URI)")
    parser.add_argument("--experiment", help="sessions experiment (default WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT)")
    args = parser.parse_args(argv)

    tracking_uri = args.tracking_uri or setting("WATCHTALK_MLFLOW_TRACKING_URI")
    experiment = args.experiment or setting("WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT", DEFAULT_MLFLOW_SESSIONS_EXPERIMENT)
    if not tracking_uri:
        print("watchtalk-import-sessions: set WATCHTALK_MLFLOW_TRACKING_URI or --tracking-uri", file=sys.stderr)
        return 2
    lines: list[str] = []
    for path in args.logs:
        with open(path, encoding="utf-8", errors="replace") as file:
            lines.extend(file)

    async def run() -> Counter:
        rest = MlflowRest(tracking_uri, timeout=10)
        try:
            return await import_lines(lines, rest, experiment, args.platform, args.fill_replies, args.dry_run)
        finally:
            await rest.close()

    done = asyncio.run(run())
    print(f"{'would be ' if args.dry_run else ''}imported into {experiment}: {done['imported']}")
    for key, label in (
        ("skipped", "already runs"), ("filled", "reply times added"), ("finished", "unfinished runs completed"),
        ("unreadable", "lines without a time or a session id"),
    ):
        if done[key]:
            print(f"{label}: {done[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
