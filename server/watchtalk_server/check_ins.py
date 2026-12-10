"""Scheduled calls (SPEC section 6.16): the server rings the Watch on its own, when a condition holds.

Any number of calls, built on the settings page. Each has times on chosen
weekdays (or, for meals, the end of each meal window), a condition picked
from a short list and decided in code, and the texts: the prompt the call
opens with (the ring's reason, section 6.13), the voicemail left when it is
missed (section 6.14), and the caller title on the ring screen. A call
about a check, answered or called back, gets the `close_check_in` tool;
logging what the condition asks for closes it too.

```text
[scheduler, every 30 s] -> check due? -> condition (code: always | HealthSync | chore sheet) -> holds -> ring {prompt, voicemail, check, caller}
[ring] -> answered / call back -> agent logs it -> closed (logged | none | later) -> state
```

| Condition | Rings when |
| --- | --- |
| `always` | At each time: a plain reminder |
| `meal_not_logged` | At a meal window's end, no meal of that kind that day and nothing eaten in the window |
| `no_workout` | No workout logged and no close in the last N days |
| `chore_due` | The chore (or any chore) is due by its cadence on the chore sheet |

- The calls live in `check-ins.local.json` beside the settings file (the two
  older fixed rules are read and migrated); what has run (each check's
  day, each close, recent results) in `~/.local/state/watchtalk/check-ins.json`.
  Both are written 0600.
- Logs carry call ids, check names, outcomes and results, never the names,
  prompts, voicemails, or meal, workout and chore contents (section 8.4).
"""

import asyncio
import json
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Literal

from langchain.tools import ToolRuntime, tool
from loguru import logger
from pydantic import BaseModel, Field

from watchtalk_server.healthsync import Record, owner_zone
from watchtalk_server.healthsync import request as healthsync_request
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

RULES_NAME = "check-ins.local.json"
DEFAULT_STATE = Path.home() / ".local" / "state" / "watchtalk" / "check-ins.json"
FILE_VERSION = 2
ALWAYS, MEAL_NOT_LOGGED, NO_WORKOUT, CHORE_DUE = "always", "meal_not_logged", "no_workout", "chore_due"
CONDITIONS = (ALWAYS, MEAL_NOT_LOGGED, NO_WORKOUT, CHORE_DUE)
# What each condition is called on the page, and the placeholders its texts may use.
CONDITION_LABELS = {
    ALWAYS: "Always",
    MEAL_NOT_LOGGED: "Meal not logged",
    NO_WORKOUT: "No workout in N days",
    CHORE_DUE: "Chore due",
}
PLACEHOLDERS = {ALWAYS: (), MEAL_NOT_LOGGED: ("meal",), NO_WORKOUT: ("days",), CHORE_DUE: ("chore",)}
# Which logging tool settles a call about which condition: `AgentContext.logged(kind)`.
LOGGED_BY = {"meals": MEAL_NOT_LOGGED, "workouts": NO_WORKOUT, "chores": CHORE_DUE}
MEAL_NAMES = ("breakfast", "lunch", "dinner", "snack")
ALL_DAYS = (0, 1, 2, 3, 4, 5, 6)  # Monday is 0, as `date.weekday()`.
MAX_CALLS = 20
MAX_TIMES = 6
MAX_NAME_LENGTH = 40
MAX_TEXT_LENGTH = 500
WORKOUT_DAYS_RANGE = (1, 14)
CALL_ID = re.compile(r"[a-z0-9-]{1,24}")
CHECK_ID = re.compile(r"[a-z0-9]{1,12}")
# How often the scheduler looks; a check fires within this of its time.
TICK_SECONDS = 30
# A check found up to this late (the server was down at its time) still runs.
GRACE = timedelta(minutes=30)
# A ring refused because a call is open is tried again this often, at most this many times.
BUSY_RETRY = timedelta(minutes=10)
BUSY_RETRIES = 3
HISTORY_LENGTH = 20
CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
OUTCOMES = ("logged", "none", "later")

# What a check's result reads as on the settings page.
RESULTS = {
    "not_needed": "Nothing to ask",
    "rang": "Rang",
    "answered": "Answered",
    "voicemail": "Missed; left a voicemail",
    "busy": "A call was open; trying again",
    "busy_gave_up": "A call was open each time; gave up",
    "not_delivered": "The ring reached no Watch",
    "no_device": "No Watch registered for rings",
    "push_off": "Rings are not set up (APNs)",
    "healthsync": "HealthSync could not be read",
    "chores": "The chore sheet could not be read",
    "closed:logged": "Done or logged on the call",
    "closed:none": "Nothing to do",
    "closed:later": "Asked to ask again later",
}

# In every call's prompt, so it reads as a rule for check-in calls only; `CHECK_IN_NOTE` marks one.
CHECK_IN_HINT = (
    "Only in a call whose note says it is a scheduled check-in: logging the missing meal, workout or chore with "
    "its tool closes the check-in; otherwise, once it is settled (done, nothing to do, or ask later), call "
    "close_check_in."
)
# The first message of a call about a scheduled check-in (`session._attach_check_in`). With the example in
# it, "I'll log it later" and "I skipped lunch" closed the check-in 10 and 9 times in 10; with the rule in the system
# prompt alone, 1 to 4 times in 10.
CHECK_IN_NOTE = (
    "This call is a scheduled check-in. As soon as the user says they skipped it, call close_check_in with outcome "
    "none; if they will do it later, with outcome later. Do this before you answer, and never say it is noted "
    "without the call."
)


# MARK: - Calls


@dataclass(frozen=True)
class MealWindow:
    """One meal's window, local `HH:MM`; its check runs at `end`."""

    meal: str
    start: str
    end: str


@dataclass(frozen=True)
class ScheduledCall:
    """One scheduled call. `times` drive every condition but `meal_not_logged`, whose checks are its `windows`."""

    id: str
    name: str
    enabled: bool = True
    weekdays: tuple[int, ...] = ALL_DAYS
    condition: str = ALWAYS
    times: tuple[str, ...] = ("09:00",)
    windows: tuple[MealWindow, ...] = ()
    # `no_workout`: rings when this many days pass with no workout and no close.
    days: int = 3
    # `chore_due`: the chore's name on the sheet; empty for the most overdue chore.
    chore: str = ""
    caller: str = ""
    prompt: str = ""
    voicemail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


DEFAULT_CALLS = (
    ScheduledCall(
        id="meals",
        name="Meals",
        condition=MEAL_NOT_LOGGED,
        times=(),
        windows=(
            MealWindow("breakfast", "07:00", "10:00"),
            MealWindow("lunch", "11:30", "14:00"),
            MealWindow("dinner", "17:30", "20:30"),
        ),
        caller="{meal} check-in",
        prompt="The user has not logged {meal} today. Ask what they had for {meal} and log it, or note that they "
        "skipped it.",
        voicemail="Hi, it's WatchTalk. You haven't logged {meal} yet. Call me back when you have a minute.",
    ),
    ScheduledCall(
        id="workouts",
        name="Workouts",
        condition=NO_WORKOUT,
        times=("18:00",),
        days=3,
        caller="Workout check-in",
        prompt="The user has not logged a workout in {days} days. Ask whether they worked out and log it, or note "
        "that they did not.",
        voicemail="Hi, it's WatchTalk. It's been {days} days since your last workout. Call me back and tell me how "
        "it's going.",
    ),
)


@dataclass(frozen=True)
class CheckInRules:
    calls: tuple[ScheduledCall, ...] = DEFAULT_CALLS

    def get(self, call_id: str) -> ScheduledCall | None:
        return next((c for c in self.calls if c.id == call_id), None)

    def as_dict(self) -> dict:
        return {"version": FILE_VERSION, "calls": [c.as_dict() for c in self.calls]}


class RulesError(ValueError):
    """A call that cannot be saved, said so the page can show it."""


def parse_rules(data: object, new_id: Callable[[], str] = lambda: uuid.uuid4().hex[:8]) -> CheckInRules:
    """The calls from the page's JSON or the saved file; raises `RulesError` for the first bad value.

    A call without an `id` is new and gets one. The older fixed two-rule file is read as its two calls,
    which get the same checks as any other.
    """
    if isinstance(data, dict) and "calls" not in data and "meals" in data and "workouts" in data:
        return parse_rules(json.loads(json.dumps(migrate(data).as_dict())), new_id)
    if not isinstance(data, dict) or not isinstance(data.get("calls"), list):
        raise RulesError("Scheduled calls must be an object with a list of calls.")
    if len(data["calls"]) > MAX_CALLS:
        raise RulesError(f"At most {MAX_CALLS} scheduled calls.")
    calls: list[ScheduledCall] = []
    for raw in data["calls"]:
        call = parse_call(raw, new_id)
        if any(c.id == call.id for c in calls):
            raise RulesError("Two calls have the same id.")
        calls.append(call)
    return CheckInRules(tuple(calls))


def parse_call(raw: object, new_id: Callable[[], str]) -> ScheduledCall:
    if not isinstance(raw, dict):
        raise RulesError("Each scheduled call must be an object.")
    call_id = raw.get("id") or new_id()
    if not isinstance(call_id, str) or not CALL_ID.fullmatch(call_id):
        raise RulesError("A call's id must be 1 to 24 lowercase letters, digits or dashes.")
    name = _line(raw.get("name"), "name", MAX_NAME_LENGTH, "A call")
    who = f"“{name}”"
    condition = raw.get("condition")
    if condition not in CONDITIONS:
        raise RulesError(f"{who}: pick what it rings for.")
    times: tuple[str, ...] = ()
    windows: tuple[MealWindow, ...] = ()
    if condition == MEAL_NOT_LOGGED:
        windows = _windows(raw.get("windows"), who)
    else:
        times = _times(raw.get("times"), who)
    days = raw.get("days", 3)
    low, high = WORKOUT_DAYS_RANGE
    if type(days) is not int or not low <= days <= high:
        raise RulesError(f"{who}: the days must be a whole number from {low} to {high}.")
    chore = raw.get("chore", "")
    if not isinstance(chore, str) or len(chore) > 100 or not chore.isprintable():
        raise RulesError(f"{who}: the chore must be one line of at most 100 characters.")
    enabled = raw.get("enabled")
    if type(enabled) is not bool:
        raise RulesError(f"{who} must be on or off.")
    return ScheduledCall(
        id=call_id,
        name=name,
        enabled=enabled,
        weekdays=_weekdays(raw.get("weekdays"), who),
        condition=condition,
        times=times,
        windows=windows,
        days=days,
        chore=chore.strip(),
        caller=_line(raw.get("caller"), "caller title", MAX_NAME_LENGTH, who),
        prompt=_line(raw.get("prompt"), "prompt", MAX_TEXT_LENGTH, who),
        voicemail=_line(raw.get("voicemail"), "voicemail", MAX_TEXT_LENGTH, who),
    )


def migrate(data: dict) -> CheckInRules:
    """The older two fixed rules (`{"meals": …, "workouts": …}`) as the calls `meals` and `workouts`."""
    meals, workouts = data["meals"], data["workouts"]
    if not isinstance(meals, dict) or not isinstance(workouts, dict):
        raise RulesError("The saved check-in rules are damaged.")
    default_meals, default_workouts = DEFAULT_CALLS
    try:
        return CheckInRules((
            replace(
                default_meals,
                enabled=meals["enabled"], weekdays=tuple(meals["weekdays"]),
                windows=tuple(MealWindow(w["meal"], w["start"], w["end"]) for w in meals["windows"]),
                prompt=meals["prompt"], voicemail=meals["voicemail"],
            ),
            replace(
                default_workouts,
                enabled=workouts["enabled"], weekdays=tuple(workouts["weekdays"]),
                times=(workouts["check_time"],), days=workouts["days"],
                prompt=workouts["prompt"], voicemail=workouts["voicemail"],
            ),
        ))  # fmt: skip
    except (KeyError, TypeError) as e:
        raise RulesError("The saved check-in rules are damaged.") from e


def _weekdays(value: object, who: str) -> tuple[int, ...]:
    if not isinstance(value, list) or any(type(d) is not int or not 0 <= d <= 6 for d in value):
        raise RulesError(f"{who}: its days must be weekdays.")
    return tuple(sorted(set(value)))


def _clock(value: object, what: str) -> str:
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        raise RulesError(f"{what} must be a time such as 14:00.")
    return value


def _times(value: object, who: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_TIMES:
        raise RulesError(f"{who}: give it 1 to {MAX_TIMES} times a day.")
    times = tuple(sorted({_clock(v, f"{who}: each time") for v in value}))
    if len(times) != len(value):
        raise RulesError(f"{who}: each time only once.")
    return times


def _windows(value: object, who: str) -> tuple[MealWindow, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= len(MEAL_NAMES):
        raise RulesError(f"{who}: give it 1 to {len(MEAL_NAMES)} meal windows.")
    windows = []
    for raw in value:
        if not isinstance(raw, dict) or raw.get("meal") not in MEAL_NAMES:
            raise RulesError(f"{who}: each window is for breakfast, lunch, dinner or snack.")
        meal = raw["meal"]
        start, end = _clock(raw.get("start"), f"{who}: the {meal} start"), _clock(raw.get("end"), f"{who}: the {meal} end")
        if start >= end:
            raise RulesError(f"{who}: the {meal} window must end after it starts.")
        windows.append(MealWindow(meal, start, end))
    if len({w.meal for w in windows}) != len(windows):
        raise RulesError(f"{who}: one window per meal.")
    return tuple(sorted(windows, key=lambda w: w.end))


def _line(value: object, what: str, limit: int, who: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise RulesError(f"{who}: the {what} must be one line of 1 to {limit} characters.")
    return value.strip()


# MARK: - Checks


@dataclass(frozen=True)
class CheckRef:
    """One check of one call on one local day: `meals/lunch/2026-12-02`, `pills/t0900/2026-12-02`."""

    rule: str
    check: str
    day: date

    @property
    def key(self) -> str:
        return f"{self.rule}/{self.check}"

    def encode(self) -> str:
        return f"{self.key}/{self.day.isoformat()}"

    @staticmethod
    def parse(value: object) -> "CheckRef | None":
        if not isinstance(value, str):
            return None
        rule, _, rest = value.partition("/")
        check, _, day = rest.partition("/")
        if not CALL_ID.fullmatch(rule) or not CHECK_ID.fullmatch(check):
            return None
        try:
            return CheckRef(rule, check, date.fromisoformat(day))
        except ValueError:
            return None


def time_check(clock: str) -> str:
    """A time's check name: `t0900`."""
    return "t" + clock.replace(":", "")


def check_times(call: ScheduledCall) -> list[tuple[str, str]]:
    """The call's checks as `(check, HH:MM)`; none when it is off."""
    if not call.enabled:
        return []
    if call.condition == MEAL_NOT_LOGGED:
        return [(w.meal, w.end) for w in call.windows]
    return [(time_check(t), t) for t in call.times]


def due_checks(rules: CheckInRules, now: datetime) -> list[CheckRef]:
    """Checks whose time today has come, at most `GRACE` ago, on their weekdays."""
    today = now.date()
    due = []
    for call in rules.calls:
        if today.weekday() not in call.weekdays:
            continue
        for check, clock in check_times(call):
            at = datetime.combine(today, time.fromisoformat(clock), now.tzinfo)
            if at <= now < at + GRACE:
                due.append(CheckRef(call.id, check, today))
    return due


def next_check(call: ScheduledCall, now: datetime) -> datetime | None:
    """When the call next checks, within a week; `None` when it is off or has no days."""
    times = sorted(clock for _, clock in check_times(call))
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        if day.weekday() not in call.weekdays:
            continue
        for clock in times:
            at = datetime.combine(day, time.fromisoformat(clock), now.tzinfo)
            if at > now:
                return at
    return None


def filled(text: str, values: dict[str, str]) -> str:
    for name, value in values.items():
        text = text.replace("{" + name + "}", value)
    return text


@dataclass(frozen=True)
class RingTexts:
    reason: str
    voicemail: str
    caller: str


def texts(call: ScheduledCall, values: dict[str, str]) -> RingTexts:
    """The ring's reason, voicemail and caller title, placeholders filled; the title starts with a capital."""
    caller = filled(call.caller, values)
    return RingTexts(filled(call.prompt, values), filled(call.voicemail, values), caller[:1].upper() + caller[1:])


# MARK: - Conditions

MEAL = Record("meal", "meal_id", "log_meal or list_meals")
WORKOUT = Record("workout", "workout_id", "log_workout or list_workouts")


async def meal_missing(settings: ToolSettings, window: MealWindow, day: date) -> bool:
    """No meal of the window's type that day, and no meal or snack eaten inside the window."""
    zone, zone_name = owner_zone(settings)
    params = {"from": day.isoformat(), "to": day.isoformat(), "time_zone": zone_name}
    response = await healthsync_request(settings, MEAL, "GET", "/api/health/meals", "Could not check", params=params)
    start = datetime.combine(day, time.fromisoformat(window.start), zone)
    end = datetime.combine(day, time.fromisoformat(window.end), zone)
    for meal in response.json()["meals"]:
        if meal.get("meal_type") == window.meal:
            return False
        eaten = datetime.fromisoformat(meal["eaten_at"]).astimezone(zone)
        if start <= eaten <= end:
            return False
    return True


async def workout_missing(settings: ToolSettings, days: int, day: date, closed: date | None) -> bool:
    """No workout logged and no check-in closed within the last `days - 1` days and `day`."""
    first = day - timedelta(days=days - 1)
    if closed is not None and closed >= first:
        return False
    _, zone_name = owner_zone(settings)
    params = {"from": first.isoformat(), "to": day.isoformat(), "time_zone": zone_name}
    response = await healthsync_request(
        settings, WORKOUT, "GET", "/api/health/workouts", "Could not check", params=params
    )
    return not response.json()["workouts"]


async def chore_due(settings: ToolSettings, name: str, day: date) -> str | None:
    """The due chore's name: `name`'s when it is due by its cadence, else the most overdue chore; None for none.

    Never logged counts as due. A named chore not on the sheet, or one without a cadence, is a
    `ToolInputError` the page shows. The name goes into the ring's reason and voicemail, so without a
    `name` a chore whose name is not one printable line of at most `MAX_CHORE_LENGTH` characters is
    never picked: the sheet may be shared with others.
    """
    from watchtalk_server import chores

    sheet = await chores.load(chores.client(), chores.setup(settings))
    if name:
        chore = next((c for c in sheet.chores if c.name.casefold() == name.casefold()), None)
        if chore is None:
            raise ToolInputError(f"No chore named {name!r} on the chore list.")
        if not chore.cadence:
            raise ToolInputError(f"{chore.name} has no cadence on the sheet, so it is never due.")
        candidates = [chore]
    else:
        candidates = [
            c for c in sheet.chores if c.cadence and len(c.name) <= chores.MAX_CHORE_LENGTH and c.name.isprintable()
        ]
    late: list[tuple[int, str]] = []
    for chore in candidates:
        last = sheet.last(chore.name)
        days_late = (day - last).days - chore.cadence if last else chore.cadence
        if days_late >= 0:
            late.append((days_late, chore.name))
    return max(late)[1] if late else None


# MARK: - State


class CheckInState:
    """What has run: each check's last day, each close, and recent results. A private JSON file."""

    def __init__(self, path: Path, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._data = self._load()

    def fired_on(self, key: str) -> date | None:
        return _day(self._data["fired"].get(key))

    def closed_on(self, key: str) -> date | None:
        return _day(self._data["closed"].get(key))

    def latest_close(self, rule: str) -> date | None:
        """The latest day any check of the call was closed: a workout count starts again from it."""
        with self._lock:
            days = [_day(v) for k, v in self._data["closed"].items() if k.startswith(f"{rule}/")]
        return max((d for d in days if d is not None), default=None)

    def mark_fired(self, ref: CheckRef):
        with self._lock:
            self._data["fired"][ref.key] = ref.day.isoformat()
            self._save()

    def close(self, ref: CheckRef, outcome: str):
        """Records the call's outcome; `logged` and `none` close the check for its day."""
        with self._lock:
            if outcome != "later":
                current = _day(self._data["closed"].get(ref.key))
                if current is None or ref.day >= current:
                    self._data["closed"][ref.key] = ref.day.isoformat()
            self._record(ref, f"closed:{outcome}")
            self._save()

    def record(self, ref: CheckRef, result: str, detail: str | None = None):
        with self._lock:
            self._record(ref, result, detail)
            self._save()

    def history(self) -> list[dict]:
        with self._lock:
            return list(self._data["history"])

    def last(self, rule: str) -> dict | None:
        return next((h for h in self.history() if h["rule"] == rule), None)

    def _record(self, ref: CheckRef, result: str, detail: str | None = None):
        entry = {
            "at": self._clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "rule": ref.rule,
            "check": ref.check,
            "day": ref.day.isoformat(),
            "result": result,
        }
        if detail:
            entry["detail"] = detail
        self._data["history"] = [entry, *self._data["history"]][:HISTORY_LENGTH]
        logger.info(f"Check-in {ref.encode()}: {result}")

    def _load(self) -> dict:
        empty = {"fired": {}, "closed": {}, "history": []}
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return empty
        except (OSError, ValueError):
            logger.warning("Check-in state unreadable; starting empty")
            return empty
        if not isinstance(data, dict):
            return empty
        return {
            "fired": _string_map(data.get("fired")),
            "closed": _string_map(data.get("closed")),
            "history": [h for h in data.get("history", []) if isinstance(h, dict)][:HISTORY_LENGTH]
            if isinstance(data.get("history"), list)
            else [],
        }

    def _save(self):
        _write_private_json(self.path, self._data)


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}


def _write_private_json(path: Path, data: object):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# MARK: - Rules store


class RulesStore:
    """The saved calls, `check-ins.local.json`; the two default calls until the page saves some."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.current = self._load()

    def save(self, rules: CheckInRules):
        with self._lock:
            _write_private_json(self.path, rules.as_dict())
            self.current = rules
            logger.info(f"Scheduled calls saved: {len(rules.calls)}")

    def _load(self) -> CheckInRules:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return CheckInRules()
        except (OSError, ValueError):
            logger.warning(f"{self.path.name} is unreadable; using the default scheduled calls")
            return CheckInRules()
        try:
            return parse_rules(data)
        except RulesError:
            logger.warning(f"{self.path.name} is invalid; using the default scheduled calls")
            return CheckInRules()


# MARK: - Calls about a check


Outcome = Literal["logged", "none", "later"]


@dataclass(frozen=True)
class CheckInCall:
    """The check a call is about, given to `close_check_in` through `AgentContext.check_in`.

    `condition` is the scheduled call's, or None when that call was deleted since it rang.
    """

    ref: CheckRef
    state: CheckInState
    condition: str | None = None

    def close(self, outcome: str):
        self.state.close(self.ref, outcome)


class CloseCheckInArgs(BaseModel):
    outcome: Outcome = Field(
        description=(
            "logged: it is done, or the user logged it on this call. none: there is nothing to do or log (they "
            "skipped the meal, did not work out). later: they asked to be asked again later."
        )
    )


@tool(args_schema=CloseCheckInArgs)
async def close_check_in(runtime: ToolRuntime[AgentContext], outcome: str) -> str:
    """Close the scheduled check-in this call is about, once it is settled."""
    call = runtime.context.check_in if runtime.context else None
    if call is None:
        raise ToolInputError("This call is not about a check-in; there is nothing to close.")
    if outcome not in OUTCOMES:
        raise ToolInputError(f"outcome must be one of {', '.join(OUTCOMES)}.")
    await asyncio.to_thread(call.close, outcome)
    if outcome == "later":
        return "Noted: I will ask again at the next check."
    return "Check-in closed."


# MARK: - Scheduler

# `(reason, voicemail, check, caller) -> result`: one of "rang", "busy", "no_device", "not_delivered", "push_off".
Ring = Callable[[str, str, str, str], Awaitable[str]]


class CheckIns:
    """Runs the checks, rings, and keeps their state; the settings page reads and changes the calls."""

    def __init__(
        self,
        rules: RulesStore,
        state: CheckInState,
        tool_settings: Callable[[], ToolSettings],
        ring: Ring,
        now: Callable[[tzinfo], datetime] = datetime.now,
    ):
        self.rules = rules
        self.state = state
        self._tool_settings = tool_settings
        self._ring = ring
        self._now = now
        # Checks refused as busy: when to try again, and how many tries are left.
        self._retries: dict[str, tuple[datetime, CheckRef, int]] = {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def zone(self) -> tzinfo:
        return owner_zone(self._tool_settings())[0]

    def local_now(self) -> datetime:
        return self._now(self.zone())

    def call(self, encoded: object) -> CheckInCall | None:
        """The check a ring or voicemail names, for its session."""
        ref = CheckRef.parse(encoded)
        if ref is None:
            return None
        scheduled = self.rules.current.get(ref.rule)
        return CheckInCall(ref, self.state, scheduled.condition if scheduled else None)

    # MARK: Running

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self):
        while True:
            try:
                await self.tick()
            except Exception as e:
                logger.error(f"Scheduled calls: tick failed ({type(e).__name__})")
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self):
        """Runs every check that is due and not yet run today, then the busy retries that are due."""
        async with self._lock:
            now = self.local_now()
            rules = self.rules.current
            for ref in due_checks(rules, now):
                if self.state.fired_on(ref.key) == ref.day:
                    continue
                await asyncio.to_thread(self.state.mark_fired, ref)
                await self._check(ref, rules, BUSY_RETRIES)
            for key, (at, ref, left) in list(self._retries.items()):
                if at <= now:
                    del self._retries[key]
                    await self._check(ref, rules, left)

    async def ring_now(self, call_id: str) -> str | None:
        """The page's "Ring now": rings with the call's texts today, without its condition. None: no such call."""
        async with self._lock:
            call = self.rules.current.get(call_id)
            if call is None:
                return None
            now = self.local_now()
            if call.condition == MEAL_NOT_LOGGED:
                started = [w for w in call.windows if time.fromisoformat(w.start) <= now.time()]
                window = started[-1] if started else call.windows[0]
                check, values = window.meal, {"meal": window.meal}
            else:
                passed = [t for t in call.times if time.fromisoformat(t) <= now.time()]
                check = time_check(passed[-1] if passed else call.times[0])
                values = {"days": str(call.days), "chore": call.chore or "your chores"}
            ref = CheckRef(call.id, check, now.date())
            result = await self._ring_with(call, ref, values)
            await asyncio.to_thread(self.state.record, ref, result, "Ring now")
            return result

    async def _ring_with(self, call: ScheduledCall, ref: CheckRef, values: dict[str, str]) -> str:
        said = texts(call, values)
        return await self._ring(said.reason, said.voicemail, ref.encode(), said.caller)

    async def _check(self, ref: CheckRef, rules: CheckInRules, retries_left: int):
        call = rules.get(ref.rule)
        if call is None:
            return
        if self.state.closed_on(ref.key) == ref.day:
            await asyncio.to_thread(self.state.record, ref, "not_needed")
            return
        values = await self._condition(call, ref)
        if isinstance(values, tuple):
            await asyncio.to_thread(self.state.record, ref, *values)
            return
        if values is None:
            await asyncio.to_thread(self.state.record, ref, "not_needed")
            return
        result = await self._ring_with(call, ref, values)
        if result == "busy":
            if retries_left > 0:
                self._retries[ref.key] = (self.local_now() + BUSY_RETRY, ref, retries_left - 1)
            else:
                result = "busy_gave_up"
        await asyncio.to_thread(self.state.record, ref, result)

    async def _condition(self, call: ScheduledCall, ref: CheckRef) -> dict[str, str] | tuple[str, str] | None:
        """The placeholders when the call should ring, None when not, or `(result, detail)` when it cannot tell."""
        settings = self._tool_settings()
        source = "chores" if call.condition == CHORE_DUE else "healthsync"
        try:
            if call.condition == ALWAYS:
                return {}
            if call.condition == MEAL_NOT_LOGGED:
                window = next((w for w in call.windows if w.meal == ref.check), None)
                if window is None or not await meal_missing(settings, window, ref.day):
                    return None
                return {"meal": window.meal}
            if call.condition == NO_WORKOUT:
                closed = self.state.latest_close(call.id)
                if not await workout_missing(settings, call.days, ref.day, closed):
                    return None
                return {"days": str(call.days)}
            chore = await chore_due(settings, call.chore, ref.day)
            return {"chore": chore} if chore else None
        except (ToolUnavailableError, ToolInputError) as e:
            return source, str(e)
        except (KeyError, TypeError, ValueError):
            what = "The chore sheet" if source == "chores" else "HealthSync"
            return source, f"{what} gave an answer WatchTalk cannot read"

    # MARK: Page

    def view(self) -> dict:
        """What the settings page shows: the calls, each one's last result and next check, and the history."""
        rules = self.rules.current
        now = self.local_now()
        settings = self._tool_settings()
        status = {}
        for call in rules.calls:
            upcoming = next_check(call, now)
            status[call.id] = {
                "last": self.state.last(call.id),
                "next": upcoming.isoformat(timespec="minutes") if upcoming else None,
            }
        return {
            "calls": rules.as_dict()["calls"],
            "status": status,
            "history": self.state.history(),
            "results": RESULTS,
            "conditions": [
                {"id": c, "label": CONDITION_LABELS[c], "placeholders": list(PLACEHOLDERS[c])} for c in CONDITIONS
            ],
            "meals": list(MEAL_NAMES),
            "healthsync": bool(settings.healthsync_url and settings.healthsync_token),
            "chores": bool(settings.chores_sheet and settings.chores_list_range and settings.chores_log_range),
            "time_zone": owner_zone(settings)[1],
            "max_calls": MAX_CALLS,
            "max_times": MAX_TIMES,
            "max_name_length": MAX_NAME_LENGTH,
            "max_text_length": MAX_TEXT_LENGTH,
            "workout_days_range": list(WORKOUT_DAYS_RANGE),
        }

    def save(self, data: object):
        self.rules.save(parse_rules(data))
