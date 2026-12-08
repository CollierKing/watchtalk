"""Latency report for device check D5 (SPEC section 11): p50 and p90 per profile.

Reads the server's `session_summary` log lines (SPEC section 8.4) and pools
each session's `first_audio_ms` values by profile. Each value is the server's
time from its end-of-user-speech decision to that turn's first downlink audio
frame. Also prints the answer rate and false cancels over the same sessions,
counted as in `quality`. Read-only; the summary lines hold no audio,
transcripts, or tokens.

    uv run watchtalk-latency server.log
    uv run watchtalk-latency --platform watchOS --last 20 server-*.log
"""

import argparse
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field

from watchtalk_server.quality import TurnCounts, percentile, turn_counts
from watchtalk_server.stages import stage_series, summarize

D5_TURNS = 20

# MARK: - Parsing


def summaries(lines: Iterable[str]) -> Iterable[dict]:
    """Yields each `session_summary` object in log order, skipping anything else."""
    for line in lines:
        if '"event":"session_summary"' not in line:
            continue
        try:
            summary = json.loads(line[line.index("{") :])
        except ValueError:
            continue
        if isinstance(summary, dict) and summary.get("event") == "session_summary":
            yield summary


# MARK: - Aggregation


@dataclass
class ProfileLatency:
    profile: str
    sessions: int = 0
    interruptions: int = 0
    turns_ms: list[int] = field(default_factory=list)
    clients: set[str] = field(default_factory=set)
    # Every session's model turns, not limited by `--last`.
    turns: TurnCounts = field(default_factory=TurnCounts)
    # Each stage value over every model turn, not limited by `--last`.
    stages: dict[str, list[float]] = field(default_factory=dict)

    def add(self, summary: dict):
        self.sessions += 1
        self.interruptions += int(summary.get("interruptions") or 0)
        self.turns += turn_counts(summary)
        self.turns_ms.extend(int(ms) for ms in summary.get("first_audio_ms") or [])
        for name, values in stage_series(summary).items():
            self.stages.setdefault(name, []).extend(values)
        client = summary.get("client") or {}
        label = " ".join(
            part for part in (client.get("device_model"), client.get("platform"), client.get("os_version")) if part
        )
        if label:
            self.clients.add(label)


def aggregate(lines: Iterable[str], platform: str | None = None, last: int | None = None) -> list[ProfileLatency]:
    """Groups summaries by profile, optionally keeping one client platform and each profile's last N turns."""
    profiles: dict[str, ProfileLatency] = {}
    for summary in summaries(lines):
        if platform and (summary.get("client") or {}).get("platform") != platform:
            continue
        name = profile_label(summary)
        profiles.setdefault(name, ProfileLatency(name)).add(summary)
    if last:
        for entry in profiles.values():
            entry.turns_ms = entry.turns_ms[-last:]
    return sorted(profiles.values(), key=lambda entry: entry.profile)


def profile_label(summary: dict) -> str:
    """The profile, with its LLM when the summary names it, so a model swap reads as its own row."""
    name = str(summary.get("profile", ""))
    llm = (summary.get("models") or {}).get("llm")
    return f"{name} ({llm})" if llm else name


# MARK: - Report


def stage_report(entries: list[ProfileLatency]) -> str:
    """Per profile, p50 and p90 of each stage value over its model turns (`stages.turn_values`)."""
    blocks = []
    for entry in entries:
        stats = summarize(entry.stages)
        if not stats:
            continue
        turns = len(entry.stages.get("reply_ms") or next(iter(entry.stages.values())))
        lines = [f"{entry.profile}: {turns} turns with stage times", f"  {'stage':<28}{'p50':>9}{'p90':>9}"]
        lines += [f"  {name:<28}{_number(s['p50']):>9}{_number(s['p90']):>9}" for name, s in stats.items()]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) or "No stage times in these sessions (older servers did not log them)."


def _number(value: float) -> str:
    return f"{value:.1f}" if value != int(value) else str(int(value))


def report(entries: list[ProfileLatency]) -> str:
    header = (
        f"{'profile':<18}{'sessions':>9}{'turns':>7}{'p50 ms':>8}{'p90 ms':>8}{'max ms':>8}{'interrupts':>12}"
        f"{'answered':>10}{'cancels':>9}  clients"
    )
    rows = [header]
    notes = []
    for entry in entries:
        values = entry.turns_ms
        p50, p90, top = (percentile(values, 50), percentile(values, 90), max(values)) if values else ("-", "-", "-")
        clients = ", ".join(sorted(entry.clients)) or "-"
        rate = entry.turns.answer_rate
        answered = f"{rate:.0%}" if rate is not None else "-"
        rows.append(
            f"{entry.profile:<18}{entry.sessions:>9}{len(values):>7}{p50:>8}{p90:>8}{top:>8}{entry.interruptions:>12}"
            f"{answered:>10}{entry.turns.false_cancels:>9}  {clients}"
        )
        if len(values) < D5_TURNS:
            notes.append(f"{entry.profile}: {len(values)} turns; D5 needs {D5_TURNS}")
    return "\n".join(rows + notes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="watchtalk-latency",
        description="p50/p90 of end-of-user-speech to first agent audio, per profile, from server logs.",
    )
    parser.add_argument("logs", nargs="*", help="server log files (default: stdin)")
    parser.add_argument("--platform", help="only sessions whose client platform matches, e.g. watchOS")
    parser.add_argument("--last", type=int, help="only each profile's last N turns, e.g. 20")
    parser.add_argument(
        "--stages", action="store_true", help="also where each turn's time went: STT, LLM, TTS and more"
    )
    args = parser.parse_args(argv)

    if args.logs:
        lines = []
        for path in args.logs:
            with open(path, encoding="utf-8", errors="replace") as file:
                lines.extend(file)
    else:
        lines = list(sys.stdin)
    entries = aggregate(lines, platform=args.platform, last=args.last)
    if not entries:
        print("watchtalk-latency: no session_summary lines matched", file=sys.stderr)
        return 1
    print(report(entries))
    if args.stages:
        print()
        print(stage_report(entries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
