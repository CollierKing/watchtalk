"""Scheduled calls (SPEC section 6.16)."""

import json
import stat
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain.tools import ToolRuntime

from watchtalk_server import chores, healthsync
from watchtalk_server.app import create_app
from watchtalk_server.check_ins import (
    BUSY_RETRIES,
    BUSY_RETRY,
    CHECK_IN_HINT,
    CHECK_IN_NOTE,
    GRACE,
    CheckIns,
    CheckInRules,
    CheckInState,
    CheckRef,
    RulesError,
    RulesStore,
    ScheduledCall,
    chore_due,
    close_check_in,
    due_checks,
    meal_missing,
    next_check,
    parse_rules,
    texts,
    workout_missing,
)
from watchtalk_server.chores import Chore, Entry, Sheet
from watchtalk_server.config import load_profile
from watchtalk_server.pipelines import agent_service
from watchtalk_server.push import DeviceStore, PendingRing, Ringer
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError
from watchtalk_server.voicemail import Voicemails, VoicemailStore, callback_opening, ring_opening

from .test_push import AUTH, DEVICE, OTHER_DEVICE, FakeApns, make_settings
from .test_voicemail import FakeWebSocket

TOKEN = "hs_test-token"
TOKYO = ZoneInfo("Asia/Tokyo")
SETTINGS = ToolSettings(healthsync_url="http://healthsync.test", healthsync_token=TOKEN, time_zone="Asia/Tokyo")
MONDAY = date(2027, 1, 18)


def at(day: date, clock: str) -> datetime:
    hour, minute = map(int, clock.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TOKYO)


# MARK: - Stub HealthSync


class StubHealthSync:
    """Answers meal and workout lists from `meals` and `workouts`; `fail` gives an HTTP status first."""

    def __init__(self):
        self.meals: list[dict] = []
        self.workouts: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.fail: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            return httpx.Response(self.fail, json={"error": "nope"})
        if request.url.path.endswith("/meals"):
            return httpx.Response(200, json={"meals": self.meals})
        return httpx.Response(200, json={"workouts": self.workouts})


@pytest.fixture
def stub(monkeypatch):
    server = StubHealthSync()
    real = healthsync.client

    def stub_client(base_url, token):
        http = real(base_url, token)
        http._transport = httpx.MockTransport(server)
        return http

    monkeypatch.setattr(healthsync, "client", stub_client)
    monkeypatch.setattr(healthsync, "RETRY_DELAY_SECONDS", 0)
    return server


def meal(meal_type: str, eaten: datetime) -> dict:
    return {"meal_type": meal_type, "eaten_at": eaten.isoformat(), "description": "x", "kcal_total": 1}


# MARK: - Calls


def default(call_id: str) -> ScheduledCall:
    return CheckInRules().get(call_id)


def call_data(**changes) -> dict:
    """A valid "Always" call as the page sends it, with `changes`."""
    data = {
        "id": "pills", "name": "Pills", "enabled": True, "weekdays": [0, 1, 2, 3, 4, 5, 6], "condition": "always",
        "times": ["09:00", "21:00"], "windows": [], "days": 3, "chore": "", "caller": "Pill reminder",
        "prompt": "Remind the user to take their pills.", "voicemail": "Hi, it's WatchTalk. Time for your pills.",
    }  # fmt: skip
    return {**data, **changes}


def with_calls(*calls: dict) -> dict:
    return {"version": 2, "calls": list(calls)}


def test_default_calls_round_trip():
    rules = CheckInRules()
    assert parse_rules(json.loads(json.dumps(rules.as_dict()))) == rules
    assert [c.id for c in rules.calls] == ["meals", "workouts"]
    assert [w.meal for w in default("meals").windows] == ["breakfast", "lunch", "dinner"]
    assert default("workouts").days == 3 and default("workouts").times == ("18:00",)


def test_the_two_rules_of_252_are_migrated():
    old = {
        "meals": {
            "enabled": False, "weekdays": [0, 1], "prompt": "P {meal}", "voicemail": "V {meal}",
            "windows": [
                {"meal": "breakfast", "start": "06:00", "end": "09:00"},
                {"meal": "lunch", "start": "11:00", "end": "13:00"},
                {"meal": "dinner", "start": "17:00", "end": "20:00"},
            ],
        },
        "workouts": {"enabled": True, "weekdays": [5], "check_time": "19:30", "days": 5, "prompt": "P", "voicemail": "V"},
    }  # fmt: skip
    meals, workouts = parse_rules(old).calls
    assert (meals.id, meals.enabled, meals.weekdays, meals.windows[0].end, meals.prompt) == (
        "meals", False, (0, 1), "09:00", "P {meal}",
    )
    assert (workouts.times, workouts.days, workouts.weekdays) == (("19:30",), 5, (5,))
    assert meals.caller == "{meal} check-in" and workouts.caller == "Workout check-in"



def test_the_two_rules_of_252_get_the_same_checks():
    old = {
        "meals": {
            "enabled": True, "weekdays": [0], "prompt": "P", "voicemail": "V",
            "windows": [{"meal": "lunch", "start": "noon", "end": "13:00"}],
        },
        "workouts": {"enabled": True, "weekdays": [5], "check_time": "19:30", "days": 5, "prompt": "P", "voicemail": "V"},
    }  # fmt: skip
    with pytest.raises(RulesError):
        parse_rules(old)

def test_a_new_call_gets_an_id_and_sorted_times():
    rules = parse_rules(with_calls(call_data(id=None, times=["21:00", "09:00"])), new_id=lambda: "abc123")
    assert rules.calls[0].id == "abc123" and rules.calls[0].times == ("09:00", "21:00")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"enabled": "yes"}, "on or off"),
        ({"weekdays": [7]}, "weekdays"),
        ({"condition": "rain"}, "what it rings for"),
        ({"times": []}, "1 to 6 times"),
        ({"times": ["09:00", "09:00"]}, "each time only once"),
        ({"times": ["7pm"]}, "a time such as"),
        ({"name": "  "}, "name must be one line"),
        ({"name": "x" * 41}, "1 to 40"),
        ({"caller": ""}, "caller title"),
        ({"prompt": "two\nlines"}, "one line"),
        ({"voicemail": "x" * 501}, "1 to 500"),
        ({"days": 0}, "from 1 to 14"),
        ({"days": 3.5}, "from 1 to 14"),
        ({"id": "Not An Id"}, "id must be"),
        ({"condition": "meal_not_logged", "windows": []}, "1 to 4 meal windows"),
        ({"condition": "meal_not_logged", "windows": [{"meal": "brunch", "start": "10:00", "end": "11:00"}]}, "snack"),
        ({"condition": "meal_not_logged", "windows": [{"meal": "lunch", "start": "13:00", "end": "11:00"}]}, "end after"),
        (
            {"condition": "meal_not_logged", "windows": [{"meal": "lunch", "start": "11:00", "end": "13:00"}] * 2},
            "one window per meal",
        ),
    ],
)
def test_invalid_calls_are_refused(changes, message):
    with pytest.raises(RulesError, match=message):
        parse_rules(with_calls(call_data(**changes)))


def test_the_list_is_checked_as_a_whole():
    with pytest.raises(RulesError, match="same id"):
        parse_rules(with_calls(call_data(), call_data()))
    with pytest.raises(RulesError, match="At most 20"):
        parse_rules(with_calls(*[call_data(id=f"c{i}") for i in range(21)]))
    with pytest.raises(RulesError, match="list of calls"):
        parse_rules({"calls": "none"})


def test_rules_store_is_private_and_falls_back_to_defaults(tmp_path):
    path = tmp_path / "check-ins.local.json"
    store = RulesStore(path)
    assert store.current == CheckInRules()
    rules = parse_rules(with_calls(call_data()))
    store.save(rules)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["version"] == 2
    assert RulesStore(path).current == rules
    path.write_text('{"meals": 1}')
    assert RulesStore(path).current == CheckInRules()


# MARK: - Checks


def test_due_checks_run_at_their_time_within_the_grace():
    rules = CheckInRules()
    assert due_checks(rules, at(MONDAY, "09:59")) == []
    assert due_checks(rules, at(MONDAY, "10:00")) == [CheckRef("meals", "breakfast", MONDAY)]
    late = at(MONDAY, "10:00") + GRACE - timedelta(minutes=1)
    assert due_checks(rules, late) == [CheckRef("meals", "breakfast", MONDAY)]
    assert due_checks(rules, at(MONDAY, "10:00") + GRACE) == []
    assert due_checks(rules, at(MONDAY, "18:05")) == [CheckRef("workouts", "t1800", MONDAY)]
    pills = parse_rules(with_calls(call_data()))
    assert due_checks(pills, at(MONDAY, "21:00")) == [CheckRef("pills", "t2100", MONDAY)]


def test_due_checks_keep_to_weekdays_and_switches():
    weekend = replace(default("meals"), weekdays=(5, 6))
    rules = CheckInRules((weekend, replace(default("workouts"), enabled=False)))
    assert due_checks(rules, at(MONDAY, "14:00")) == []
    assert due_checks(rules, at(MONDAY, "18:00")) == []
    assert due_checks(rules, at(MONDAY + timedelta(days=5), "14:00")) == [
        CheckRef("meals", "lunch", MONDAY + timedelta(days=5))
    ]


def test_next_check():
    assert next_check(default("meals"), at(MONDAY, "12:00")) == at(MONDAY, "14:00")
    assert next_check(default("meals"), at(MONDAY, "21:00")) == at(MONDAY + timedelta(days=1), "10:00")
    assert next_check(replace(default("workouts"), enabled=False), at(MONDAY, "12:00")) is None


def test_texts_fill_their_placeholders_and_capitalize_the_caller():
    said = texts(default("meals"), {"meal": "lunch"})
    assert "lunch" in said.reason and "{meal}" not in said.reason and "lunch" in said.voicemail
    assert said.caller == "Lunch check-in"
    said = texts(default("workouts"), {"days": "3"})
    assert "3 days" in said.reason and "3 days" in said.voicemail and said.caller == "Workout check-in"


@pytest.mark.parametrize("value", [None, 7, "meals/lunch/someday", "meals", "Meals/lunch/2027-01-18", "a/b c/2027-01-18"])
def test_unknown_check_refs_are_none(value):
    assert CheckRef.parse(value) is None


def test_check_refs_round_trip():
    for ref in (CheckRef("meals", "dinner", MONDAY), CheckRef("pills", "t0900", MONDAY)):
        assert CheckRef.parse(ref.encode()) == ref
    # An older ring or voicemail still names its check.
    assert CheckRef.parse("workouts/daily/2027-01-18") == CheckRef("workouts", "daily", MONDAY)


# MARK: - Conditions


async def test_a_meal_window_is_covered_by_its_type_or_anything_eaten_inside_it(stub):
    lunch = default("meals").windows[1]
    assert await meal_missing(SETTINGS, lunch, MONDAY)
    stub.meals = [meal("breakfast", at(MONDAY, "08:00")), meal("snack", at(MONDAY, "15:00"))]
    assert await meal_missing(SETTINGS, lunch, MONDAY)
    stub.meals = [meal("snack", at(MONDAY, "12:15"))]
    assert not await meal_missing(SETTINGS, lunch, MONDAY)
    stub.meals = [meal("lunch", at(MONDAY, "15:30"))]
    assert not await meal_missing(SETTINGS, lunch, MONDAY)
    params = stub.requests[0].url.params
    assert (params["from"], params["to"], params["time_zone"]) == ("2027-01-18", "2027-01-18", "Asia/Tokyo")


async def test_a_workout_gap_counts_from_the_last_workout_or_close(stub):
    assert await workout_missing(SETTINGS, 3, MONDAY, None)
    assert stub.requests[0].url.params["from"] == "2027-01-16"
    stub.workouts = [{"started_at": "2027-01-16T09:00:00+09:00"}]
    assert not await workout_missing(SETTINGS, 3, MONDAY, None)
    stub.workouts = []
    requests = len(stub.requests)
    assert not await workout_missing(SETTINGS, 3, MONDAY, MONDAY - timedelta(days=2))
    assert len(stub.requests) == requests
    assert await workout_missing(SETTINGS, 3, MONDAY, MONDAY - timedelta(days=3))


class StubSheet:
    """The chore sheet as `chores.load` reads it: chores with cadences and a log."""

    def __init__(self, chores_: list[Chore], log: list[Entry], fail: Exception | None = None):
        self.sheet = Sheet(chores_, log)
        self.fail = fail

    async def __call__(self, _google, _where):
        if self.fail:
            raise self.fail
        return self.sheet


@pytest.fixture
def sheet(monkeypatch):
    stub_sheet = StubSheet(
        [Chore("Vacuum", 7), Chore("Clean Refrigerator", 30), Chore("Water plants", None)],
        [Entry("Vacuum", MONDAY - timedelta(days=7)), Entry("Clean Refrigerator", MONDAY - timedelta(days=10))],
    )
    monkeypatch.setattr(chores, "load", stub_sheet)
    monkeypatch.setattr(chores, "client", lambda: object())
    monkeypatch.setattr(chores, "setup", lambda _settings: object())
    return stub_sheet


async def test_a_chore_is_due_by_its_cadence(sheet):
    assert await chore_due(SETTINGS, "vacuum", MONDAY) == "Vacuum"
    assert await chore_due(SETTINGS, "Clean Refrigerator", MONDAY) is None
    assert await chore_due(SETTINGS, "Vacuum", MONDAY - timedelta(days=1)) is None
    # Any chore: the most overdue one with a cadence.
    assert await chore_due(SETTINGS, "", MONDAY + timedelta(days=21)) == "Vacuum"
    assert await chore_due(SETTINGS, "", MONDAY - timedelta(days=1)) is None
    sheet.sheet = Sheet(sheet.sheet.chores, [])
    assert await chore_due(SETTINGS, "Clean Refrigerator", MONDAY) == "Clean Refrigerator"


async def test_a_chore_that_cannot_be_due_says_why(sheet):
    with pytest.raises(ToolInputError, match="No chore named 'Dust'"):
        await chore_due(SETTINGS, "Dust", MONDAY)
    with pytest.raises(ToolInputError, match="no cadence"):
        await chore_due(SETTINGS, "water plants", MONDAY)


# MARK: - Scheduler


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self, zone):
        return self.now.astimezone(zone)


class Rings:
    def __init__(self, result: str = "rang"):
        self.result = result
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(self, reason: str, voicemail: str, check_in: str, caller: str) -> str:
        self.calls.append((reason, voicemail, check_in, caller))
        return self.result


def make_check_ins(tmp_path, clock: Clock, rings: Rings, settings: ToolSettings = SETTINGS) -> CheckIns:
    return CheckIns(
        RulesStore(tmp_path / "check-ins.local.json"),
        CheckInState(tmp_path / "state" / "check-ins.json"),
        lambda: settings,
        rings,
        now=clock,
    )


async def test_a_missed_meal_rings_once_with_its_texts(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "14:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    await check_ins.tick()
    ((reason, voicemail, check_in, caller),) = rings.calls
    assert check_in == "meals/lunch/2027-01-18"
    said = texts(default("meals"), {"meal": "lunch"})
    assert (reason, voicemail, caller) == (said.reason, said.voicemail, "Lunch check-in")
    clock.now += timedelta(minutes=1)
    await check_ins.tick()
    # A restarted server does not ring again for the same check.
    await make_check_ins(tmp_path, clock, rings).tick()
    assert len(rings.calls) == 1
    assert check_ins.state.last("meals")["result"] == "rang"
    assert stat.S_IMODE((tmp_path / "state" / "check-ins.json").stat().st_mode) == 0o600


async def test_a_covered_or_closed_window_does_not_ring(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "10:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    stub.meals = [meal("breakfast", at(MONDAY, "08:00"))]
    await check_ins.tick()
    assert rings.calls == [] and check_ins.state.last("meals")["result"] == "not_needed"
    check_ins.state.close(CheckRef("meals", "lunch", MONDAY), "none")
    clock.now = at(MONDAY, "14:00")
    requests = len(stub.requests)
    await check_ins.tick()
    assert rings.calls == [] and len(stub.requests) == requests


async def test_an_always_call_rings_at_each_time_without_asking_anyone(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "09:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    check_ins.rules.save(parse_rules(with_calls(call_data())))
    await check_ins.tick()
    clock.now = at(MONDAY, "21:00")
    await check_ins.tick()
    assert [c[2] for c in rings.calls] == ["pills/t0900/2027-01-18", "pills/t2100/2027-01-18"]
    assert rings.calls[0][:2] == ("Remind the user to take their pills.", "Hi, it's WatchTalk. Time for your pills.")
    assert rings.calls[0][3] == "Pill reminder" and stub.requests == []


async def test_a_chore_call_rings_about_the_due_chore(tmp_path, sheet):
    clock, rings = Clock(at(MONDAY, "09:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    chore_call = call_data(
        id="chores", condition="chore_due", times=["09:00"], chore="", caller="{chore}",
        prompt="{chore} is due. Ask whether it is done.", voicemail="Hi, {chore} is due.",
    )  # fmt: skip
    check_ins.rules.save(parse_rules(with_calls(chore_call)))
    await check_ins.tick()
    assert rings.calls == [("Vacuum is due. Ask whether it is done.", "Hi, Vacuum is due.", "chores/t0900/2027-01-18", "Vacuum")]
    sheet.fail = ToolUnavailableError("No chore sheet is set up.")
    clock.now += timedelta(days=1)
    await check_ins.tick()
    last = check_ins.state.last("chores")
    assert (last["result"], last["detail"]) == ("chores", "No chore sheet is set up.")


async def test_a_busy_ring_is_tried_again_then_given_up(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "18:00")), Rings("busy")
    check_ins = make_check_ins(tmp_path, clock, rings)
    check_ins.rules.save(CheckInRules((replace(default("meals"), enabled=False), default("workouts"))))
    await check_ins.tick()
    assert len(rings.calls) == 1
    for _ in range(BUSY_RETRIES):
        clock.now += BUSY_RETRY
        await check_ins.tick()
    assert len(rings.calls) == 1 + BUSY_RETRIES
    assert check_ins.state.last("workouts")["result"] == "busy_gave_up"
    clock.now += BUSY_RETRY
    await check_ins.tick()
    assert len(rings.calls) == 1 + BUSY_RETRIES


async def test_healthsync_trouble_rings_nobody(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "10:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    stub.fail = 503
    await check_ins.tick()
    unset = make_check_ins(tmp_path / "unset", Clock(at(MONDAY, "14:00")), rings, ToolSettings(time_zone="Asia/Tokyo"))
    await unset.tick()
    assert rings.calls == []
    last = check_ins.state.last("meals")
    assert last["result"] == "healthsync" and "not answering" in last["detail"]
    assert "not set up" in unset.state.last("meals")["detail"]


async def test_an_unreadable_answer_is_a_result_not_a_crash(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "10:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    stub.meals = [{"meal_type": "snack"}]
    await check_ins.tick()
    assert rings.calls == [] and "cannot read" in check_ins.state.last("meals")["detail"]


async def test_ring_now_skips_the_condition(tmp_path, stub):
    clock, rings = Clock(at(MONDAY, "12:00")), Rings()
    check_ins = make_check_ins(tmp_path, clock, rings)
    stub.meals = [meal("lunch", at(MONDAY, "12:00"))]
    assert await check_ins.ring_now("meals") == "rang"
    assert rings.calls[0][2:] == ("meals/lunch/2027-01-18", "Lunch check-in")
    assert check_ins.state.history()[0]["detail"] == "Ring now"
    # Nothing is marked as run: the 14:00 check still runs.
    assert check_ins.state.fired_on("meals/lunch") is None
    assert await check_ins.ring_now("workouts") == "rang"
    assert rings.calls[1][2] == "workouts/t1800/2027-01-18"
    assert await check_ins.ring_now("nobody") is None


# MARK: - Closing


def tool_runtime(check_in) -> ToolRuntime:
    context = AgentContext(model=None, settings=SETTINGS, check_in=check_in)
    return ToolRuntime(state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id="t", store=None)


async def test_close_check_in_outcomes(tmp_path, stub):
    check_ins = make_check_ins(tmp_path, Clock(at(MONDAY, "20:00")), Rings())
    call = check_ins.call("workouts/t1800/2027-01-18")
    assert call.condition == "no_workout"
    assert "ask again" in await close_check_in.ainvoke({"outcome": "later", "runtime": tool_runtime(call)})
    assert check_ins.state.closed_on("workouts/t1800") is None
    assert await close_check_in.ainvoke({"outcome": "none", "runtime": tool_runtime(call)}) == "Check-in closed."
    assert check_ins.state.closed_on("workouts/t1800") == MONDAY
    assert check_ins.state.latest_close("workouts") == MONDAY
    assert check_ins.state.last("workouts")["result"] == "closed:none"
    # The next three days need no call.
    assert not await workout_missing(SETTINGS, 3, MONDAY + timedelta(days=2), MONDAY)
    # A deleted call's check can still be closed, but nothing logged closes it.
    assert check_ins.call("gone/t0900/2027-01-18").condition is None


async def test_logging_closes_only_the_call_that_asks_for_it(tmp_path):
    check_ins = make_check_ins(tmp_path, Clock(at(MONDAY, "20:00")), Rings())
    workouts = AgentContext(model=None, settings=SETTINGS, check_in=check_ins.call("workouts/t1800/2027-01-18"))
    assert await workouts.logged("meals") == ""
    assert await workouts.logged("chores") == ""
    assert await workouts.logged("workouts") == " The check-in is closed."
    assert check_ins.state.last("workouts")["result"] == "closed:logged"
    check_ins.rules.save(parse_rules(with_calls(call_data(id="vac", condition="chore_due", chore="Vacuum"))))
    chores_ = AgentContext(model=None, settings=SETTINGS, check_in=check_ins.call("vac/t0900/2027-01-18"))
    assert await chores_.logged("chores") == " The check-in is closed."


async def test_close_check_in_needs_a_check_in():
    with pytest.raises(ToolInputError):
        await close_check_in.coroutine(runtime=tool_runtime(None), outcome="logged")


def test_every_call_lists_the_tool_so_a_check_in_starts_with_the_same_prompt():
    profile = load_profile("local")
    plain = agent_service(profile)
    about = agent_service(profile, check_in=object())
    # the same prompt and tools, so a check-in reuses the prompt Ollama cached; the tool refuses outside one.
    assert "close_check_in" in plain._tool_names and CHECK_IN_HINT in plain.system_prompt
    assert about.system_prompt == plain.system_prompt and about._tool_names == plain._tool_names


# MARK: - Rings, voicemails and sessions


class Harness:
    def __init__(self, apns, tmp_path):
        self.fake = FakeApns()
        store = DeviceStore(tmp_path / "devices.json")
        store.register(DEVICE, "production")
        self.ringer = Ringer(apns, store, client=self.fake.client())
        self.ringer.alerts.register(OTHER_DEVICE, "development")
        self.voicemails = Voicemails(
            load_profile("fake"), VoicemailStore(tmp_path / "voicemail"), self.ringer, env={}
        )
        settings = replace(
            make_settings(apns), settings_file=tmp_path / "settings.local.json", check_in_state=tmp_path / "state.json"
        )
        self.app = create_app(settings, ringer=self.ringer, voicemails=self.voicemails)
        self.check_ins: CheckIns = self.app.state.check_ins


REF = "meals/lunch/2027-01-18"


async def test_a_missed_check_in_leaves_its_own_words(apns, tmp_path):
    h = Harness(apns, tmp_path)
    ring = await h.ringer.ring("The user has not logged lunch.", "Hi, log your lunch.", REF)
    h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    voicemail = h.voicemails.store.newest()
    assert voicemail.transcript == "Hi, log your lunch." and voicemail.check_in == REF
    assert h.check_ins.state.last("meals")["result"] == "voicemail"
    await h.ringer.close()


async def test_sessions_about_a_check_in_carry_it(apns, tmp_path):
    from watchtalk_server.session import WireSession

    h = Harness(apns, tmp_path)

    def session() -> WireSession:
        app = h.app
        return WireSession(
            FakeWebSocket(), make_settings(apns), tool_settings=app.state.tool_settings,
            voicemails=h.voicemails, check_ins=h.check_ins,
        )

    ring = await h.ringer.ring("The user has not logged lunch.", "Hi.", REF)
    answered = PendingRing(0.0, "The user has not logged lunch.", "Hi.", REF)
    s = session()
    s.answers_ring = True
    s._choose_opening(answered, None)
    note = {"role": "developer", "content": CHECK_IN_NOTE}
    assert s.opening.messages == [note, *ring_opening("The user has not logged lunch.").messages]
    assert s.opening.check_in.ref == CheckRef.parse(REF)

    h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    voicemail = h.voicemails.store.newest()
    s = session()
    s._choose_opening(None, voicemail.id)
    assert s.opening.messages == [note, *callback_opening(voicemail).messages]
    assert s.opening.check_in.ref == CheckRef.parse(REF)

    plain = PendingRing(0.0, "Just saying hi.")
    s = session()
    s.answers_ring = True
    s._choose_opening(plain, None)
    assert s.opening.check_in is None
    await h.ringer.close()


async def test_an_answered_check_in_ring_is_recorded(apns, tmp_path):
    h = Harness(apns, tmp_path)
    plain = await h.ringer.ring("Just saying hi.")
    assert h.app.state.answer_ring(plain.call_id) is not None
    assert h.check_ins.state.last("meals") is None
    ring = await h.ringer.ring("Why.", "Hi.", REF)
    assert h.app.state.answer_ring(ring.call_id).check_in == REF
    assert h.check_ins.state.last("meals")["result"] == "answered"
    await h.ringer.close()


# MARK: - API


def test_check_in_api(apns, tmp_path):
    h = Harness(apns, tmp_path)
    api = "/api/dashboard/check-ins"
    with TestClient(h.app, base_url="http://localhost") as client:
        view = client.get(api).json()
        assert view["calls"] == json.loads(json.dumps(CheckInRules().as_dict()))["calls"]
        assert set(view["status"]) == {"meals", "workouts"} and view["healthsync"] is False
        assert [c["id"] for c in view["conditions"]] == ["always", "meal_not_logged", "no_workout", "chore_due"]
        calls = [*view["calls"], call_data(id=None)]
        saved = client.put(api, json={"version": 2, "calls": calls})
        assert saved.status_code == 200
        new_id = saved.json()["calls"][2]["id"]
        assert len(new_id) == 8 and set(saved.json()["status"]) == {"meals", "workouts", new_id}
        assert json.loads((tmp_path / "check-ins.local.json").read_text())["calls"][2]["name"] == "Pills"
        bad = client.put(api, json={"version": 2, "calls": [call_data(days=40)]})
        assert bad.status_code == 400 and "from 1 to 14" in bad.json()["error"]
        assert client.put(api, content=b"x", headers={"content-type": "text/plain"}).status_code == 415
        rung = client.post(f"{api}/workouts/ring")
        assert rung.status_code == 200 and rung.json()["result"] == "rang"
        assert json.loads(h.fake.requests[-1].content)["caller"] == "Workout check-in"
        rung = client.post(f"{api}/{new_id}/ring")
        assert json.loads(h.fake.requests[-1].content)["caller"] == "Pill reminder"
        assert client.post(f"{api}/chores/ring").status_code == 404
        # Through the tunnel, the page's API is refused like the rest of the web app.
        assert client.get(api, headers={"host": "agent.example.com"}).status_code == 421


def test_ring_endpoint_reasons_are_unchanged(apns, tmp_path):
    h = Harness(apns, tmp_path)

    class OpenSession:
        closed = False

    with TestClient(h.app) as client:
        h.app.state.sessions.add(OpenSession())
        assert client.post("/calls", headers=AUTH).json() == {"error": "busy"}
        h.app.state.sessions.clear()
        h.ringer.store.remove(DEVICE)
        assert client.post("/calls", headers=AUTH).json() == {"error": "no_device"}
