"""Latency report for device check D5 (SPEC section 11) from `session_summary` lines."""

import json

from watchtalk_server.latency import aggregate, main, percentile

WATCH = {"app": "WatchTalk", "app_version": "0.1.0", "platform": "watchOS", "os_version": "26.5", "device_model": "Watch7,8"}
MAC = {"app": "WatchTalk-testclient", "app_version": "0.1.0", "platform": "macOS", "os_version": "", "device_model": ""}


def summary_line(profile: str, first_audio_ms: list[int], client: dict = WATCH, interruptions: int = 0) -> str:
    """A log line as the server writes it: a loguru prefix, then the summary JSON."""
    body = {
        "event": "session_summary",
        "session_id": "s",
        "profile": profile,
        "client": client,
        "duration_s": 12.3,
        "first_audio_ms": first_audio_ms,
        "interruptions": interruptions,
        "ended_by": "client:user_hangup",
        "end_reason": "",
        "close_code": 1000,
    }
    return f"2026-10-29 12:00:00.000 | INFO     | watchtalk_server.session:run:86 - {json.dumps(body, separators=(',', ':'))}\n"


# MARK: - percentile


def test_nearest_rank_over_twenty_turns():
    values = list(range(20, 0, -1))
    assert percentile(values, 50) == 10
    assert percentile(values, 90) == 18


def test_percentile_of_one_value():
    assert percentile([700], 50) == 700
    assert percentile([700], 90) == 700


# MARK: - aggregate


def test_pools_turns_by_profile_and_ignores_other_lines():
    lines = [
        "2026-10-29 12:00:00.000 | INFO     | watchtalk_server.app:main:110 - WatchTalk server on 127.0.0.1:8765, profile cascade\n",
        summary_line("cascade", [900, 1100], interruptions=1),
        summary_line("cascade", [800]),
        summary_line("openai-realtime", [500]),
        '... "event":"session_summary" {not json\n',
    ]
    entries = {entry.profile: entry for entry in aggregate(lines)}
    assert entries["cascade"].sessions == 2
    assert entries["cascade"].turns_ms == [900, 1100, 800]
    assert entries["cascade"].interruptions == 1
    assert entries["cascade"].clients == {"Watch7,8 watchOS 26.5"}
    assert entries["openai-realtime"].turns_ms == [500]


def test_platform_filter_drops_test_client_sessions():
    lines = [summary_line("cascade", [900]), summary_line("cascade", [50], client=MAC)]
    (entry,) = aggregate(lines, platform="watchOS")
    assert entry.turns_ms == [900]


def test_last_keeps_each_profiles_latest_turns():
    lines = [summary_line("cascade", list(range(1, 16))), summary_line("cascade", list(range(16, 31)))]
    (entry,) = aggregate(lines, last=20)
    assert entry.turns_ms == list(range(11, 31))


# MARK: - main


def test_report_prints_p50_p90_per_profile(tmp_path, capsys):
    log = tmp_path / "server.log"
    log.write_text(summary_line("cascade", list(range(100, 2100, 100))) + summary_line("openai-realtime", [400, 600]))
    assert main([str(log), "--platform", "watchOS"]) == 0
    out = capsys.readouterr().out
    cascade = next(line for line in out.splitlines() if line.startswith("cascade"))
    assert cascade.split()[1:6] == ["1", "20", "1000", "1800", "2000"]
    assert "openai-realtime: 2 turns; D5 needs 20" in out
    assert "cascade:" not in out


def test_no_matching_lines_fails(tmp_path, capsys):
    log = tmp_path / "server.log"
    log.write_text(summary_line("cascade", [900], client=MAC))
    assert main([str(log), "--platform", "watchOS"]) == 1
    assert "no session_summary lines matched" in capsys.readouterr().err
