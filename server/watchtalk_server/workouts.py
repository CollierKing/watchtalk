"""Workout tools: log, list, delete and summarize workout sessions in HealthSync (SPEC section 8.5).

One call logs one session: its exercises (name, optional sets, reps and a
free-text detail) and its rough time range. Code turns the said times into
instants; the model does no date math.

```text
[agent] -> log_workout(exercises, start/end/duration) -> PUT /api/health/workouts/{uuid} -> [HealthSync]
        -> list_workouts(day_offset)                  -> GET /api/health/workouts?from&to&time_zone
        -> delete_workout(workout_id)                 -> DELETE /api/health/workouts/{uuid}
        -> workout_summary(period, exercises?)        -> GET for the whole range -> code counts
```

Tool arguments and results never reach the logs (section 8.4).
"""

import re
import uuid
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Annotated, Any

import httpx
from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, BeforeValidator, Field, WithJsonSchema

from watchtalk_server.healthsync import (
    SOURCE,
    Period,
    Record,
    clock_time,
    fields,
    matches,
    owner_zone,
    period_dates,
    request as healthsync_request,
    singular,
    span_text,
    words,
)
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext

# MARK: - Constants

WORKOUTS_PATH = "/api/health/workouts"
WORKOUT = Record(noun="workout", id_field="workout_id", id_tools="log_workout or list_workouts")
# A time with no day said, on an earlier day: the middle of it.
EARLIER_DAY_TIME = time(12, 0)
HH_MM = r"^([01]\d|2[0-3]):[0-5]\d$"

# MARK: - Arguments


class Exercise(BaseModel):
    name: str = Field(description="One exercise or activity, e.g. 'squats', 'bench press', 'run'.", min_length=1, max_length=200)
    sets: int | None = Field(None, description="Number of sets if said, else null.", ge=1, le=100)
    reps: int | None = Field(None, description="Reps per set if said, else null.", ge=1, le=1000)
    detail: str | None = Field(
        None,
        description="Weight, distance, time or reps that change by set, as said (e.g. '135 lb', '2 miles', '12, 10, 8'); else null.",
        max_length=120,
    )


def _exercise_fields(value: Any) -> Any:
    """'squats|3|10|135 lb' as an `Exercise`'s fields; anything but a string is left to the model's own check."""
    if not isinstance(value, str):
        return value
    name, sets, reps, detail = fields(value, 4)
    return {"name": name, "sets": sets or None, "reps": reps or None, "detail": detail or None}


# One short string per exercise, for the reason given at `meals.ItemText`.
ExerciseText = Annotated[
    Exercise,
    BeforeValidator(_exercise_fields),
    WithJsonSchema(
        {
            "type": "string",
            "description": (
                "name|sets|reps|detail. Copy only what the user said, word for word; leave a field empty when they "
                "did not say it, never guess: 'three sets of shrugs with 35 pound dumbbells' is 'shrugs|3||35 lb', "
                "'squats, 3 sets of 10 at 135' 'squats|3|10|135 lb', 'ran 2 miles' 'run|||2 miles'. reps: per set. "
                "detail: weight, distance, time or reps that change by set."
            ),
        }
    ),
]


ClockTime = Annotated[str | None, BeforeValidator(clock_time)]


class LogWorkoutArgs(BaseModel):
    exercises: list[ExerciseText] = Field(description="Every exercise in the session, each separately.", min_length=1, max_length=30)
    description: str | None = Field(
        None, description="The session as the user named it, e.g. 'leg day'; null if not named.", max_length=1000
    )
    day_offset: int = Field(0, description="Day of the workout relative to today: 0 today, -1 yesterday.", ge=-7, le=0)
    start: ClockTime = Field(None, description="Only if the user said a start time: local HH:MM (24 h).", pattern=HH_MM)
    end: ClockTime = Field(None, description="Only if the user said an end time: local HH:MM (24 h).", pattern=HH_MM)
    duration_minutes: int | None = Field(
        None, description="Length of the whole session in minutes if said (an hour is 60), else null.", ge=1, le=600
    )


class ListWorkoutsArgs(BaseModel):
    day_offset: int = Field(0, description="Day to list relative to today: 0 today, -1 yesterday.", ge=-30, le=0)


class WorkoutSummaryArgs(BaseModel):
    period: Period = Field(description="The period asked about. Weeks start on Monday; this_week and this_month end today.")
    days: int | None = Field(None, description="For last_n_days only: how many days, ending today.", ge=1, le=366)
    exercises: list[str] | None = Field(
        None,
        description="Exercises to count, as short names with any synonyms (e.g. ['push up', 'pushup']); null for all workouts.",
        max_length=5,
    )


class DeleteWorkoutArgs(BaseModel):
    workout_id: str = Field(
        description="The workout_id from log_workout or list_workouts.",
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    )


# MARK: - Tools


@tool(args_schema=LogWorkoutArgs)
async def log_workout(
    exercises: list[ExerciseText],
    runtime: ToolRuntime[AgentContext],
    description: str | None = None,
    day_offset: int = 0,
    start: str | None = None,
    end: str | None = None,
    duration_minutes: int | None = None,
) -> str:
    """Log one workout session the user did, with every exercise and its sets, reps and times."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    started, ended = resolve_workout_time(datetime.now(zone), day_offset, start, end, duration_minutes)
    stored = [Exercise.model_validate(e).model_dump() for e in exercises]
    workout_id = str(uuid.uuid4())
    body: dict[str, Any] = {
        "started_at": started.isoformat(),
        "ended_at": ended.isoformat() if ended else None,
        "time_zone": zone_name,
        "description": workout_description(description, stored),
        "exercises": stored,
        "source": SOURCE,
    }
    # The MLflow trace of this turn, linked from the dashboard's Workouts page.
    if trace := runtime.context.trace_link():
        body["trace_url"] = trace
    workout = (await request(settings, "PUT", f"{WORKOUTS_PATH}/{workout_id}", "Not saved", json=body)).json()
    listed = "; ".join(exercise_text(e) for e in workout["exercises"])
    closed = await runtime.context.logged("workouts")
    return (
        f"Saved workout on {started:%A %d %B} {time_range(started, ended)}: {listed}. "
        f"workout_id={workout['workout_id']}{closed}"
    )


@tool(args_schema=ListWorkoutsArgs)
async def list_workouts(runtime: ToolRuntime[AgentContext], day_offset: int = 0) -> str:
    """The workouts the user logged on one day, with their exercises."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    day = datetime.now(zone).date() + timedelta(days=day_offset)
    params = {"from": day.isoformat(), "to": day.isoformat(), "time_zone": zone_name}
    workouts = (await request(settings, "GET", WORKOUTS_PATH, "Could not read workouts", params=params)).json()["workouts"]
    if not workouts:
        return f"No workouts logged on {day:%A %d %B}."
    lines = []
    for w in workouts:
        started, ended = instants(w, zone)
        exercises = "; ".join(exercise_text(e) for e in w["exercises"])
        lines.append(f"{time_range(started, ended)} {w['description']}: {exercises} (workout_id={w['workout_id']})")
    return f"Workouts on {day:%A %d %B}: " + " | ".join(lines) + "."


@tool(args_schema=DeleteWorkoutArgs)
async def delete_workout(workout_id: str, runtime: ToolRuntime[AgentContext]) -> str:
    """Remove a logged workout, for example when the user says to scratch it."""
    await request(runtime.context.settings, "DELETE", f"{WORKOUTS_PATH}/{workout_id.lower()}", "Not deleted")
    return "Deleted."


@tool(args_schema=WorkoutSummaryArgs)
async def workout_summary(
    period: str, runtime: ToolRuntime[AgentContext], days: int | None = None, exercises: list[str] | None = None
) -> str:
    """Counts of workouts, minutes, sets and reps over a period, optionally only for some exercises."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    first, last = period_dates(datetime.now(zone).date(), period, days)
    params = {"from": first.isoformat(), "to": last.isoformat(), "time_zone": zone_name}
    workouts = (await request(settings, "GET", WORKOUTS_PATH, "Could not read workouts", params=params)).json()["workouts"]
    return summarize(workouts, zone, first, last, [e for e in exercises or [] if e.strip()])


TOOLS = (log_workout, list_workouts, delete_workout, workout_summary)
READ_ONLY = {"list_workouts", "workout_summary"}

# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {
    "log_workout": (
        "When the user says they worked out, trained or did exercises, call log_workout once for the whole session "
        "right away, with only the sets, reps, weights and times they said; never ask for details they did not give. Say a workout is logged only after log_workout "
        "returned without an error. Never read a workout_id aloud."
    ),
    "workout_summary": "For counts over several days, give workout_summary's numbers; never count workouts yourself.",
}

# MARK: - Time


def resolve_workout_time(
    now: datetime, day_offset: int, start: str | None, end: str | None, duration: int | None
) -> tuple[datetime, datetime | None]:
    """The session's start and end (None when neither an end nor a length was said), in `now`'s zone.

    A said start wins; an end comes from a said end, else start plus length.
    With only an end, the start is end minus length. With only a length, the
    session ends now (today) or starts at noon (an earlier day). With nothing
    said, it starts now (today) or at noon. A start in the future today that
    is after noon is read as the same clock time in the morning ("6" heard as
    18:00 at 8 am); anything still later than now is clamped to now.
    """
    day: date = now.date() + timedelta(days=day_offset)
    length = timedelta(minutes=duration) if duration else None
    at = lambda hh_mm: datetime.combine(day, time.fromisoformat(hh_mm), now.tzinfo)  # noqa: E731
    if start:
        started = at(start)
        ended = at(end) if end else (started + length if length else None)
        if ended and ended <= started:
            ended += timedelta(days=1)  # 23:30 to 00:15
    elif end:
        ended = at(end)
        started = ended - length if length else ended
        if not length:
            ended = None
    elif length:
        if day_offset == 0:
            ended = now
            started = now - length
        else:
            started = datetime.combine(day, EARLIER_DAY_TIME, now.tzinfo)
            ended = started + length
    else:
        started = now if day_offset == 0 else datetime.combine(day, EARLIER_DAY_TIME, now.tzinfo)
        ended = None
    if started > now and started.hour >= 12 and started - timedelta(hours=12) <= now:
        started -= timedelta(hours=12)
        ended = ended - timedelta(hours=12) if ended else None
    started = min(started, now).replace(second=0, microsecond=0)
    if ended:
        ended = max(min(ended, now), started).replace(second=0, microsecond=0)
    return started, ended


def instants(workout: dict[str, Any], zone: tzinfo) -> tuple[datetime, datetime | None]:
    started = datetime.fromisoformat(workout["started_at"]).astimezone(zone)
    ended = datetime.fromisoformat(workout["ended_at"]).astimezone(zone) if workout.get("ended_at") else None
    return started, ended


def time_range(started: datetime, ended: datetime | None) -> str:
    if not ended:
        return f"from {started:%H:%M} (no end given)"
    minutes = round((ended - started).total_seconds() / 60)
    return f"from {started:%H:%M} to {ended:%H:%M} ({minutes} min)"


# MARK: - Description

GENERIC_WORDS = {
    *("workout", "exercise", "session", "training", "gym", "the", "a", "my", "at", "this", "quick"),
    *("today", "yesterday", "morning", "afternoon", "evening", "tonight", "night"),
}


def workout_description(description: str | None, exercises: list[dict[str, Any]]) -> str:
    """The session's name as said ("leg day"), unless it is empty or only generic words; then the exercise names."""
    text = (description or "").strip()
    if text and not {singular(w) for w in re.findall(r"[a-z]+", text.lower())} <= GENERIC_WORDS:
        return text
    names = [e["name"].strip() for e in exercises]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def exercise_text(exercise: dict[str, Any]) -> str:
    sets, reps, detail = exercise.get("sets"), exercise.get("reps"), exercise.get("detail")
    parts = [f"{sets} x {reps}" if sets and reps else f"{sets} sets" if sets else f"{reps} reps" if reps else None, detail]
    shown = ", ".join(p for p in parts if p)
    return f"{exercise['name']} ({shown})" if shown else exercise["name"]


# MARK: - Summary


def total_reps(exercise: dict[str, Any]) -> int:
    """Reps across all sets: sets times reps, or the reps alone when no sets were said."""
    reps = exercise.get("reps") or 0
    return reps * (exercise.get("sets") or 1)


def summarize(workouts: list[dict[str, Any]], zone: tzinfo, first: date, last: date, names: list[str]) -> str:
    span = span_text(first, last)
    if not workouts:
        return f"No workouts logged from {span}."
    if not names:
        days = {instants(w, zone)[0].date() for w in workouts}
        timed = [w["duration_minutes"] for w in workouts if w.get("duration_minutes") is not None]
        counts: dict[str, int] = {}
        for w in workouts:
            for name in {e["name"].lower() for e in w["exercises"]}:
                counts[name] = counts.get(name, 0) + 1
        top = ", ".join(f"{name} ({n})" for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
        minutes = (
            f"{sum(timed)} minutes in the {len(timed)} with a time range"
            if timed
            else "no time ranges given"
        )
        return (
            f"From {span}: {len(workouts)} workouts on {len(days)} days, {minutes}. "
            f"Most logged exercises, by workouts: {top}."
        )
    phrases = [words(n) for n in names]
    hits = [(w, e) for w in workouts for e in w["exercises"] if matches(e["name"], phrases)]
    asked = ", ".join(names)
    if not hits:
        return f"No exercises matching {asked} logged from {span}."
    sessions = {w["workout_id"] for w, _ in hits}
    days = {instants(w, zone)[0].date() for w, _ in hits}
    sets = sum(e.get("sets") or 0 for _, e in hits)
    reps = sum(total_reps(e) for _, e in hits)
    examples = "; ".join(f"{instants(w, zone)[0]:%a %d %b}: {exercise_text(e)}" for w, e in hits[:5])
    counted = f", {sets} sets and {reps} reps in all where said" if sets or reps else ""
    return f"From {span}, {asked}: in {len(sessions)} workouts on {len(days)} days{counted}. Examples: {examples}."


# MARK: - HTTP


async def request(settings: ToolSettings, method: str, path: str, failed: str, **kwargs: Any) -> httpx.Response:
    """A workout request through the shared HealthSync client (`healthsync.request`)."""
    return await healthsync_request(settings, WORKOUT, method, path, failed, **kwargs)
