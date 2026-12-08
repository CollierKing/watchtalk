"""Workout tools against a stub HealthSync: no network, no Ollama."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from watchtalk_server import healthsync
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import ToolInputError, ToolUnavailableError
from watchtalk_server.tools import HINTS, READ_ONLY, TOOLS
from watchtalk_server.workouts import LogWorkoutArgs, exercise_text, resolve_workout_time, summarize, workout_description

from .test_agent import call, service, turn, user
from .test_meals import SETTINGS, TOKEN, TOKYO, FakeCheckIn, runtime

LEGS = {
    "description": "leg day",
    "exercises": [{"name": "squats", "sets": 3, "reps": 10, "detail": "135 lb"}, {"name": "lunges", "sets": 2, "reps": 12}],
}

# MARK: - Stub HealthSync


class StubWorkouts:
    """Stores workouts by (path) workout_id like HealthSync; `fail` lists failures to give first."""

    def __init__(self):
        self.workouts: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.fail: list = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"success": False, "error": "nope"})
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"success": False, "error": "unauthorized"})
        workout_id = request.url.path.rsplit("/", 1)[-1]
        if request.method == "PUT":
            body = json.loads(request.content)
            utc = lambda t: datetime.fromisoformat(t).astimezone(ZoneInfo("UTC")).isoformat() if t else None  # noqa: E731
            started, ended = utc(body["started_at"]), utc(body["ended_at"])
            minutes = round((datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds() / 60) if ended else None
            workout = {**body, "workout_id": workout_id, "started_at": started, "ended_at": ended, "duration_minutes": minutes}
            created = workout_id not in self.workouts
            self.workouts[workout_id] = workout
            return httpx.Response(201 if created else 200, json=workout)
        if request.method == "DELETE":
            if self.workouts.pop(workout_id, None) is None:
                return httpx.Response(404, json={"success": False, "error": "no such workout"})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"workouts": list(self.workouts.values())})


@pytest.fixture
def stub(monkeypatch):
    server = StubWorkouts()
    real = healthsync.client

    def stub_client(base_url, token):
        http = real(base_url, token)
        http._transport = httpx.MockTransport(server)
        return http

    monkeypatch.setattr(healthsync, "client", stub_client)
    monkeypatch.setattr(healthsync, "RETRY_DELAY_SECONDS", 0)
    return server


async def invoke(name: str, settings: ToolSettings = SETTINGS, trace: str | None = None, **args) -> str:
    return await TOOLS[name].ainvoke({**args, "runtime": runtime(settings, trace)})


# MARK: - Time


def at(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 11, day, hh, mm, tzinfo=TOKYO)


@pytest.mark.parametrize(
    "now, args, expected",
    [
        # from 6 to 7
        (at(22, 9, 30), (0, "06:00", "07:00", None), (at(22, 6), at(22, 7))),
        # a start and a length
        (at(22, 9, 30), (0, "06:15", None, 45), (at(22, 6, 15), at(22, 7))),
        # just finished an hour
        (at(22, 9, 30), (0, None, None, 60), (at(22, 8, 30), at(22, 9, 30))),
        # finished at 7 after 40 minutes
        (at(22, 9, 30), (0, None, "07:00", 40), (at(22, 6, 20), at(22, 7))),
        # only an end: the start is known, the end is not stored
        (at(22, 9, 30), (0, None, "07:00", None), (at(22, 7), None)),
        # nothing said
        (at(22, 9, 30), (0, None, None, None), (at(22, 9, 30), None)),
        # yesterday, a length only: from noon
        (at(22, 9, 30), (-1, None, None, 30), (at(21, 12), at(21, 12, 30))),
        # yesterday evening, past midnight
        (at(22, 9, 30), (-1, "23:30", "00:15", None), (at(21, 23, 30), at(22, 0, 15))),
        # "6 to 7" heard as 18:00-19:00 at 9:30 am: the morning
        (at(22, 9, 30), (0, "18:00", "19:00", None), (at(22, 6), at(22, 7))),
        # a session still running at the said end: clamped to now
        (at(22, 9, 30), (0, "09:00", "10:00", None), (at(22, 9), at(22, 9, 30))),
    ],
)
def test_workout_time_resolution(now, args, expected):
    assert resolve_workout_time(now, *args) == expected


# MARK: - Text


@pytest.mark.parametrize(
    "description, names, expected",
    [
        ("leg day", ["squats"], "leg day"),
        (None, ["squats", "lunges", "calf raises"], "squats, lunges and calf raises"),
        ("Workout", ["run"], "run"),
        ("my gym session", ["bench press", "rows"], "bench press and rows"),
        ("morning workout", ["squats", "bench press"], "squats and bench press"),
        ("push ups and a run", ["push ups", "run"], "push ups and a run"),
    ],
)
def test_workout_description_falls_back_to_the_exercises(description, names, expected):
    assert workout_description(description, [{"name": n} for n in names]) == expected


def test_exercise_text():
    assert exercise_text({"name": "squats", "sets": 3, "reps": 10, "detail": "135 lb"}) == "squats (3 x 10, 135 lb)"
    assert exercise_text({"name": "run", "sets": None, "reps": None, "detail": "2 miles"}) == "run (2 miles)"
    assert exercise_text({"name": "push ups", "reps": 50}) == "push ups (50 reps)"
    assert exercise_text({"name": "plank", "sets": 3}) == "plank (3 sets)"
    assert exercise_text({"name": "yoga"}) == "yoga"


# MARK: - Tools


async def test_log_workout_stores_the_session_in_the_owners_zone(stub):
    result = await invoke("log_workout", **LEGS, day_offset=-1, start="06:00", end="07:05")
    [request] = stub.requests
    assert request.method == "PUT" and request.url.path.startswith("/api/health/workouts/")
    body = json.loads(request.content)
    assert body["time_zone"] == "Asia/Tokyo" and body["source"] == "watchtalk" and body["description"] == "leg day"
    assert body["started_at"].endswith("T06:00:00+09:00") and body["ended_at"].endswith("T07:05:00+09:00")
    assert body["exercises"] == [
        {"name": "squats", "sets": 3, "reps": 10, "detail": "135 lb"},
        {"name": "lunges", "sets": 2, "reps": 12, "detail": None},
    ]
    workout_id = request.url.path.rsplit("/", 1)[-1]
    assert "from 06:00 to 07:05 (65 min): squats (3 x 10, 135 lb); lunges (2 x 12)" in result
    assert result.endswith(f"workout_id={workout_id}") and "trace_url" not in body


@pytest.mark.parametrize(
    "text, expected",
    [
        ("squats|3|10|135 lb", {"name": "squats", "sets": 3, "reps": 10, "detail": "135 lb"}),
        ("bench press|3||12, 10, 8", {"name": "bench press", "sets": 3, "reps": None, "detail": "12, 10, 8"}),
        ("run|||2 miles", {"name": "run", "sets": None, "reps": None, "detail": "2 miles"}),
        ("push ups|3|10", {"name": "push ups", "sets": 3, "reps": 10, "detail": None}),
        ("yoga", {"name": "yoga", "sets": None, "reps": None, "detail": None}),
        ("plank|3|null|null", {"name": "plank", "sets": 3, "reps": None, "detail": None}),
    ],
)
async def test_log_workout_reads_an_exercise_as_text(stub, text, expected):
    await invoke("log_workout", exercises=[text], day_offset=-1)
    assert json.loads(stub.requests[-1].content)["exercises"] == [expected]


def test_workout_times_without_their_leading_zero_are_read():
    args = LogWorkoutArgs(exercises=["run"], start="6:00", end="7:05")
    assert (args.start, args.end) == ("06:00", "07:05")


@pytest.mark.parametrize("text", ["|3|10", "squats|three|10", "squats|3|10|a|b"])
def test_an_exercise_that_does_not_fit_is_invalid(text):
    with pytest.raises(ValidationError):
        LogWorkoutArgs(exercises=[text])


async def test_log_workout_without_times_sends_no_end_and_the_trace_link(stub):
    trace = "http://ui.test:5050/#/experiments/4/traces?selectedEvaluationId=tr-1"
    result = await invoke("log_workout", trace=trace, exercises=[{"name": "run", "detail": "2 miles"}])
    body = json.loads(stub.requests[-1].content)
    assert body["ended_at"] is None and body["description"] == "run" and body["trace_url"] == trace
    assert "(no end given): run (2 miles)" in result


async def test_a_retry_after_a_timeout_leaves_one_workout(stub):
    stub.fail = [httpx.ReadTimeout("slow")]
    await invoke("log_workout", **LEGS)
    assert len(stub.workouts) == 1 and len(stub.requests) == 2 and len({r.url.path for r in stub.requests}) == 1


@pytest.mark.parametrize(
    "fail, settings, text",
    [
        ([], ToolSettings(), "workout logging is not set up"),
        ([500, 503], SETTINGS, "not answering"),
        ([], ToolSettings(healthsync_url="http://healthsync.test", healthsync_token="wrong"), "refused the token"),
    ],
)
async def test_failures_say_the_workout_was_not_saved(stub, fail, settings, text):
    stub.fail = list(fail)
    with pytest.raises(ToolUnavailableError, match=f"Not saved: .*{text}"):
        await invoke("log_workout", settings, **LEGS)
    assert stub.workouts == {}


async def test_list_and_delete_workouts(stub):
    assert (await invoke("list_workouts")).startswith("No workouts logged on")
    logged = await invoke("log_workout", **LEGS, day_offset=-1, start="18:00", duration_minutes=50)
    workout_id = logged.rsplit("workout_id=", 1)[1]
    listed = await invoke("list_workouts", day_offset=-1)
    assert "from 18:00 to 18:50 (50 min) leg day: squats (3 x 10, 135 lb); lunges (2 x 12)" in listed
    assert workout_id in listed
    yesterday = (datetime.now(TOKYO) - timedelta(days=1)).date().isoformat()
    assert dict(stub.requests[-1].url.params) == {"from": yesterday, "to": yesterday, "time_zone": "Asia/Tokyo"}
    assert await invoke("delete_workout", workout_id=workout_id.upper()) == "Deleted."
    with pytest.raises(ToolInputError, match="no workout with that workout_id. Use one from log_workout or list_workouts"):
        await invoke("delete_workout", workout_id=workout_id)


def test_registry_hints_and_read_only():
    names = {"log_workout", "list_workouts", "delete_workout", "workout_summary"}
    # a hint only where the description is not enough.
    assert names <= set(TOOLS) and set(HINTS) & names == {"log_workout", "workout_summary"}
    assert {"list_workouts", "workout_summary"} <= READ_ONLY and not {"log_workout", "delete_workout"} & READ_ONLY
    assert "Say a workout is logged only after log_workout returned without an error." in HINTS["log_workout"]


# MARK: - Summary


def workout(day: int, hh: int, minutes: int | None, *exercises: dict) -> dict:
    started = datetime(2026, 11, day, hh, tzinfo=TOKYO)
    return {
        "workout_id": f"w{day}{hh}",
        "started_at": started.isoformat(),
        "ended_at": (started + timedelta(minutes=minutes)).isoformat() if minutes else None,
        "duration_minutes": minutes,
        "description": "x",
        "exercises": list(exercises),
    }


WEEK = [
    workout(16, 7, 60, {"name": "Squats", "sets": 3, "reps": 10}, {"name": "push ups", "reps": 50}),
    workout(18, 7, 45, {"name": "squat", "sets": 5, "reps": 5, "detail": "185 lb"}, {"name": "run", "detail": "2 miles"}),
    workout(18, 19, None, {"name": "pushups", "sets": 2, "reps": 20}),
    workout(20, 6, 30, {"name": "run", "detail": "3 miles"}),
]


def test_summary_totals_and_exercise_counts():
    text = summarize(WEEK, TOKYO, date(2026, 11, 16), date(2026, 11, 22), [])
    assert text.startswith("From 16 November to 22 November: 4 workouts on 3 days, 135 minutes in the 3 with a time range.")
    assert "Most logged exercises, by workouts: run (2), push ups (1), pushups (1), squat (1), squats (1)." in text
    squats = summarize(WEEK, TOKYO, date(2026, 11, 16), date(2026, 11, 22), ["squats"])
    assert "squats: in 2 workouts on 2 days, 8 sets and 55 reps in all where said." in squats
    assert "Mon 16 Nov: Squats (3 x 10); Wed 18 Nov: squat (5 x 5, 185 lb)" in squats
    pushups = summarize(WEEK, TOKYO, date(2026, 11, 16), date(2026, 11, 22), ["push up", "pushup"])
    assert "in 2 workouts on 2 days, 2 sets and 90 reps" in pushups
    assert summarize([], TOKYO, date(2026, 11, 22), date(2026, 11, 22), []) == "No workouts logged from Sunday 22 November."
    assert summarize(WEEK, TOKYO, date(2026, 11, 16), date(2026, 11, 22), ["deadlift"]).startswith("No exercises matching")


async def test_workout_summary_asks_for_the_period(stub):
    for w in WEEK:
        stub.workouts[w["workout_id"]] = w
    text = await invoke("workout_summary", period="this_month", exercises=["run"])
    today = datetime.now(TOKYO).date()
    assert dict(stub.requests[-1].url.params) == {"from": today.replace(day=1).isoformat(), "to": today.isoformat(), "time_zone": "Asia/Tokyo"}
    assert "run: in 2 workouts on 2 days. Examples: Wed 18 Nov: run (2 miles); Fri 20 Nov: run (3 miles)." in text


# MARK: - In the agent


async def test_agent_logs_a_workout_with_the_call_settings(stub):
    replies = [call("log_workout", {**LEGS, "start": "06:00", "end": "07:00", "day_offset": -1}), AIMessage(content="Logged.")]
    spoken, tools = await turn(service(replies, tools=[TOOLS["log_workout"]], tool_settings=SETTINGS), user("legs"))
    assert spoken == "Logged." and tools == [("log_workout", "ok")] and len(stub.workouts) == 1


# MARK: - Check-in calls


async def test_logging_a_workout_closes_a_workout_check_in(stub):
    workouts = FakeCheckIn("no_workout")
    result = await TOOLS["log_workout"].ainvoke({**LEGS, "runtime": runtime(check_in=workouts)})
    assert result.endswith("The check-in is closed.") and workouts.closed == ["logged"]
    meals = FakeCheckIn("meal_not_logged")
    await TOOLS["log_workout"].ainvoke({**LEGS, "runtime": runtime(check_in=meals)})
    assert meals.closed == []
