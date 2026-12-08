"""Meal tools against a stub HealthSync: no network, no Ollama."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from watchtalk_server import healthsync
from watchtalk_server.meals import LogMealArgs, local_zone_name, meal_description, matches, meal_type_at, moved_meal_time, period_dates, resolve_meal_time, stated_count, words
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError
from watchtalk_server.tools import HINTS, READ_ONLY, TOOLS

from .test_agent import call, service, turn, user, said

TOKEN = "hs_test-token"
SETTINGS = ToolSettings(healthsync_url="http://healthsync.test", healthsync_token=TOKEN, time_zone="Asia/Tokyo")
TOKYO = ZoneInfo("Asia/Tokyo")
EGGS = {"description": "two eggs and toast", "items": [{"name": "eggs", "quantity": "2", "kcal": 140}, {"name": "toast", "kcal": 80}]}

# MARK: - Stub HealthSync


class StubHealthSync:
    """Stores meals by (path) meal_id like HealthSync; `fail` lists failures to give first."""

    def __init__(self, fail: list = ()):
        self.meals: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.fail = list(fail)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"success": False, "error": "nope"})
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"success": False, "error": "unauthorized"})
        meal_id = request.url.path.rsplit("/", 1)[-1]
        if request.method == "PUT":
            body = json.loads(request.content)
            meal = {
                **body,
                "meal_id": meal_id,
                "eaten_at": datetime.fromisoformat(body["eaten_at"]).astimezone(ZoneInfo("UTC")).isoformat(),
                "kcal_total": sum(i["kcal"] for i in body["items"]),
            }
            created = meal_id not in self.meals
            self.meals[meal_id] = meal
            return httpx.Response(201 if created else 200, json=meal)
        if request.method == "DELETE":
            if self.meals.pop(meal_id, None) is None:
                return httpx.Response(404, json={"success": False, "error": "no such meal"})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"meals": list(self.meals.values())})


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


def runtime(settings: ToolSettings = SETTINGS, trace: str | None = None, check_in=None) -> ToolRuntime:
    context = AgentContext(model=None, settings=settings, trace_link=lambda: trace, check_in=check_in)
    return ToolRuntime(state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id="t", store=None)


async def invoke(name: str, settings: ToolSettings = SETTINGS, trace: str | None = None, **args) -> str:
    return await TOOLS[name].ainvoke({**args, "runtime": runtime(settings, trace)})


class FakeCheckIn:
    """Stands in for `check_ins.CheckInCall`: the condition of its scheduled call and the outcomes it was closed with."""

    def __init__(self, condition: str):
        self.condition = condition
        self.closed: list[str] = []

    def close(self, outcome: str):
        self.closed.append(outcome)


# MARK: - Time


def test_meal_time_resolution():
    now = datetime(2026, 11, 22, 14, 40, 31, tzinfo=TOKYO)
    at = lambda *args: resolve_meal_time(now, *args)  # noqa: E731
    assert at(0, "08:15", None) == (datetime(2026, 11, 22, 8, 15, tzinfo=TOKYO), "breakfast")
    assert at(-1, None, "dinner") == (datetime(2026, 11, 21, 19, 0, tzinfo=TOKYO), "dinner")
    assert at(0, None, None) == (datetime(2026, 11, 22, 14, 40, tzinfo=TOKYO), "lunch")
    assert at(-2, None, None) == (datetime(2026, 11, 20, 12, 0, tzinfo=TOKYO), "lunch")
    # A usual or said time later today is clamped to now.
    assert at(0, None, "dinner") == (datetime(2026, 11, 22, 14, 40, tzinfo=TOKYO), "dinner")
    assert at(0, "20:00", "dinner")[0] == datetime(2026, 11, 22, 14, 40, tzinfo=TOKYO)
    assert [meal_type_at(h) for h in (3, 7, 12, 16, 19, 23)] == ["snack", "breakfast", "lunch", "snack", "dinner", "snack"]
    assert local_zone_name()


# MARK: - Tools


async def test_log_meal_stores_items_in_the_owners_zone(stub):
    result = await invoke("log_meal", **EGGS, meal_type="breakfast", day_offset=-1)
    [request] = stub.requests
    assert request.method == "PUT" and request.headers["authorization"] == f"Bearer {TOKEN}"
    body = json.loads(request.content)
    assert body["time_zone"] == "Asia/Tokyo" and body["eaten_at"].endswith("T08:00:00+09:00")
    assert body["items"] == [{"name": "eggs", "quantity": "2", "kcal": 140}, {"name": "toast", "quantity": None, "kcal": 80}]
    assert body["source"] == "watchtalk" and body["meal_type"] == "breakfast"
    meal_id = request.url.path.rsplit("/", 1)[-1]
    assert "eggs (2) about 140 kcal; toast about 80 kcal" in result
    assert "About 220 kcal in all (estimates)" in result and f"meal_id={meal_id}" in result


async def test_a_retry_after_a_timeout_leaves_one_meal(stub):
    stub.fail = [httpx.ReadTimeout("slow")]
    await invoke("log_meal", **EGGS)
    assert len(stub.meals) == 1
    assert len({r.url.path for r in stub.requests}) == 1 and len(stub.requests) == 2


@pytest.mark.parametrize(
    "fail, settings, text",
    [
        ([], ToolSettings(), "not set up"),
        ([500, 503], SETTINGS, "not answering"),
        ([httpx.ConnectError("refused")] * 2, SETTINGS, "not answering"),
        ([], ToolSettings(healthsync_url="http://healthsync.test", healthsync_token="wrong"), "refused the token"),
    ],
)
async def test_failures_say_the_meal_was_not_saved(stub, fail, settings, text):
    stub.fail = list(fail)
    with pytest.raises(ToolUnavailableError, match=f"Not saved: .*{text}"):
        await invoke("log_meal", settings, **EGGS)
    assert stub.meals == {}


async def test_an_unreachable_server_is_not_answering():
    settings = ToolSettings(healthsync_url="http://127.0.0.1:9", healthsync_token=TOKEN)
    with pytest.raises(ToolUnavailableError, match="not answering"):
        await TOOLS["list_meals"].ainvoke({"runtime": runtime(settings)})


async def test_list_and_delete_meals(stub):
    assert (await invoke("list_meals")).startswith("No meals logged on")
    # Yesterday, so the time is never later than now.
    logged = await invoke("log_meal", **EGGS, time="08:15", day_offset=-1)
    meal_id = logged.rsplit("meal_id=", 1)[1]
    listed = await invoke("list_meals", day_offset=-1)
    assert "08:15 breakfast: two eggs and toast, about 220 kcal" in listed and meal_id in listed
    yesterday = (datetime.now(TOKYO) - timedelta(days=1)).date().isoformat()
    assert dict(stub.requests[-1].url.params) == {"from": yesterday, "to": yesterday, "time_zone": "Asia/Tokyo"}
    assert await invoke("delete_meal", meal_id=meal_id.upper()) == "Deleted."
    with pytest.raises(ToolInputError, match="no meal with that meal_id"):
        await invoke("delete_meal", meal_id=meal_id)


# MARK: - Move


def test_moved_meal_time_keeps_a_fitting_clock_time_and_never_passes_now():
    now = datetime(2026, 12, 5, 0, 30, tzinfo=TOKYO)
    late = datetime(2026, 12, 5, 0, 26, tzinfo=TOKYO)
    evening = datetime(2026, 12, 4, 20, 15, tzinfo=TOKYO)
    # A dinner logged after midnight (log_meal's "now") moves to the usual dinner time.
    assert moved_meal_time(now, late, -1, None, "dinner") == datetime(2026, 12, 4, 19, 0, tzinfo=TOKYO)
    # A time that fits the meal, or a snack's, is kept.
    assert moved_meal_time(now, evening, -2, None, "dinner") == datetime(2026, 12, 3, 20, 15, tzinfo=TOKYO)
    assert moved_meal_time(now, late, -1, None, "snack") == datetime(2026, 12, 4, 0, 26, tzinfo=TOKYO)
    assert moved_meal_time(now, late, -1, "19:30", "dinner") == datetime(2026, 12, 4, 19, 30, tzinfo=TOKYO)
    # Today at a later time is clamped to now.
    assert moved_meal_time(now, late, 0, "19:30", "dinner") == now
    # The old time is read in the owner's zone, whatever zone it came in.
    utc = evening.astimezone(ZoneInfo("UTC"))
    assert moved_meal_time(now, utc, -2, None, "dinner") == datetime(2026, 12, 3, 20, 15, tzinfo=TOKYO)


async def test_move_meal_saves_the_same_meal_on_another_day(stub):
    logged = await invoke("log_meal", **EGGS, meal_type="dinner", time="19:10", day_offset=-1, trace="http://mlflow.test/t/1")
    meal_id = logged.rsplit("meal_id=", 1)[1]
    result = await invoke("move_meal", meal_id=meal_id.upper(), day_offset=-2)
    assert len(stub.meals) == 1
    get, put = stub.requests[-2:]
    today = datetime.now(TOKYO).date()
    assert get.method == "GET" and dict(get.url.params) == {
        "from": (today - timedelta(days=30)).isoformat(), "to": today.isoformat(), "time_zone": "Asia/Tokyo"
    }
    assert put.method == "PUT" and put.url.path.endswith(f"/{meal_id}")
    body = json.loads(put.content)
    assert body["eaten_at"] == f"{today - timedelta(days=2)}T19:10:00+09:00" and body["meal_type"] == "dinner"
    assert body["items"] == stub.meals[meal_id]["items"] and body["description"] == "two eggs and toast"
    assert body["trace_url"] == "http://mlflow.test/t/1" and body["source"] == "watchtalk"
    two_days_ago = today - timedelta(days=2)
    assert f"to dinner on {two_days_ago:%A %d %B} at 19:10" in result and f"meal_id={meal_id}" in result


async def test_move_meal_changes_the_time_and_meal_type_when_said(stub):
    logged = await invoke("log_meal", **EGGS, meal_type="dinner", time="19:10", day_offset=-1)
    meal_id = logged.rsplit("meal_id=", 1)[1]
    await invoke("move_meal", meal_id=meal_id, day_offset=-1, time="8:05", meal_type="breakfast")
    body = json.loads(stub.requests[-1].content)
    assert body["eaten_at"].endswith("T08:05:00+09:00") and body["meal_type"] == "breakfast"


async def test_move_meal_to_where_it_is_changes_nothing(stub):
    logged = await invoke("log_meal", **EGGS, meal_type="lunch", time="12:00", day_offset=-1)
    meal_id = logged.rsplit("meal_id=", 1)[1]
    result = await invoke("move_meal", meal_id=meal_id, day_offset=-1)
    assert "nothing was changed" in result and stub.requests[-1].method == "GET"


async def test_move_meal_with_an_unknown_id_says_to_list_meals(stub):
    with pytest.raises(ToolInputError, match="Call list_meals"):
        await invoke("move_meal", meal_id="00000000-0000-4000-8000-000000000000", day_offset=-1)
    assert [r.method for r in stub.requests] == ["GET"]


def test_registry_hints_and_read_only():
    assert {"log_meal", "list_meals", "delete_meal", "move_meal"} <= set(TOOLS)
    # a hint only where the description is not enough.
    assert {"log_meal", "move_meal", "meal_summary"} <= set(HINTS) and "list_meals" not in HINTS
    assert "list_meals" in READ_ONLY and not {"log_meal", "delete_meal", "move_meal"} & READ_ONLY
    assert "Say a meal is logged only after log_meal returned without an error." in HINTS["log_meal"]


# MARK: - In the agent


async def test_agent_passes_the_call_settings_and_reports_unavailable(stub):
    args = {**EGGS, "meal_type": "breakfast"}
    replies = [call("log_meal", args), AIMessage(content="Saved.")]
    spoken, tools = await turn(service(replies, tools=[TOOLS["log_meal"]], tool_settings=SETTINGS), user("eggs"))
    assert spoken == "Saved." and tools == [("log_meal", "ok")] and len(stub.meals) == 1

    replies = [call("log_meal", args), AIMessage(content="It was not saved.")]
    context = user("eggs")
    spoken, tools = await turn(service(replies, tools=[TOOLS["log_meal"]]), context)
    assert tools == [("log_meal", "unavailable")]
    assert "meal logging is not set up" in said(context.get_messages())[2]["content"]


# MARK: - Summary


@pytest.mark.parametrize(
    "period, days, expected",
    [
        ("today", None, ("2026-11-22", "2026-11-22")),
        ("yesterday", None, ("2026-11-21", "2026-11-21")),
        ("this_week", None, ("2026-11-16", "2026-11-22")),  # 22 Nov 2026 is a Sunday.
        ("last_week", None, ("2026-11-09", "2026-11-15")),
        ("this_month", None, ("2026-11-01", "2026-11-22")),
        ("last_month", None, ("2026-10-01", "2026-10-31")),
        ("last_n_days", 7, ("2026-11-16", "2026-11-22")),
    ],
)
def test_period_dates(period, days, expected):
    first, last = period_dates(date(2026, 11, 22), period, days)
    assert (first.isoformat(), last.isoformat()) == expected


def test_last_n_days_needs_days_and_march_has_a_last_month():
    with pytest.raises(ToolInputError):
        period_dates(date(2026, 11, 22), "last_n_days")
    assert period_dates(date(2026, 3, 31), "last_month") == (date(2026, 2, 1), date(2026, 2, 28))


def test_food_matching_is_by_whole_word_ignoring_case_and_plurals():
    phrase = lambda *foods: [words(f) for f in foods]  # noqa: E731
    assert matches("Turkey Sandwich", phrase("sandwiches"))
    assert matches("ice cream sandwich", phrase("ice cream"))
    assert matches("two cherries", phrase("cherry"))
    assert matches("BLT", phrase("sandwich", "blt"))
    assert not matches("creamy soup", phrase("cream"))
    assert not matches("sandwich bread", phrase("ice cream"))
    assert [stated_count(q) for q in ("2", "3 slices", "handful", None, "0")] == [2, 3, 1, 1, 1]


def seed(stub, *meals_):
    for i, (eaten_at, meal_type, items) in enumerate(meals_):
        stub.meals[f"m{i}"] = {
            "meal_id": f"m{i}",
            "eaten_at": eaten_at,
            "meal_type": meal_type,
            "description": "x",
            "items": items,
            "kcal_total": sum(i["kcal"] for i in items),
        }


async def test_meal_summary_counts_foods_and_totals(stub):
    seed(
        stub,
        ("2026-11-03T03:30:00+00:00", "lunch", [{"name": "turkey sandwich", "quantity": None, "kcal": 400}]),
        ("2026-11-03T10:00:00+00:00", "dinner", [{"name": "sandwiches", "quantity": "2", "kcal": 700}, {"name": "soup", "quantity": None, "kcal": 200}]),
        ("2026-11-10T03:30:00+00:00", "lunch", [{"name": "BLT", "quantity": None, "kcal": 500}]),
        ("2026-11-11T00:00:00+00:00", "breakfast", [{"name": "eggs", "quantity": "2", "kcal": 140}]),
    )
    text = await invoke("meal_summary", period="this_month", foods=["sandwich", "BLT"])
    today = datetime.now(TOKYO).date()
    assert dict(stub.requests[-1].url.params) == {
        "from": today.replace(day=1).isoformat(), "to": today.isoformat(), "time_zone": "Asia/Tokyo"
    }
    assert "sandwich, BLT: 4 by stated quantity, in 3 logged items across 3 meals on 2 days, about 1600 kcal" in text
    assert "Tue 03 Nov lunch: turkey sandwich" in text and "sandwiches (2)" in text

    totals = await invoke("meal_summary", period="last_n_days", days=30)
    assert "4 meals logged on 3 days, about 1940 kcal in all; daily average about 647 kcal over those 3 days" in totals
    assert (await invoke("meal_summary", period="today", foods=["pizza"])).startswith("No items matching pizza")
    stub.meals.clear()
    assert (await invoke("meal_summary", period="yesterday")).startswith("No meals logged from")


def test_meal_summary_is_registered_read_only():
    assert "meal_summary" in TOOLS and "meal_summary" in READ_ONLY and "never count meals yourself" in HINTS["meal_summary"]


# MARK: - Items as text


@pytest.mark.parametrize(
    "text, expected",
    [
        ("scrambled eggs|140|2", {"name": "scrambled eggs", "quantity": "2", "kcal": 140}),
        ("coffee|5", {"name": "coffee", "quantity": None, "kcal": 5}),
        (" toast | about 80 kcal | 1 slice ", {"name": "toast", "quantity": "1 slice", "kcal": 80}),
        ("apple|95|null", {"name": "apple", "quantity": None, "kcal": 95}),
        ("coffee|5||", {"name": "coffee", "quantity": None, "kcal": 5}),
        ({"name": "latte", "kcal": 190}, {"name": "latte", "quantity": None, "kcal": 190}),
    ],
)
async def test_log_meal_reads_an_item_as_text_or_as_an_object(stub, text, expected):
    await invoke("log_meal", items=[text], day_offset=-1)
    assert json.loads(stub.requests[-1].content)["items"] == [expected]


@pytest.mark.parametrize("text", ["eggs", "eggs||2", "eggs|a few|2", "|100", "eggs|140|2|extra", "eggs|99999"])
def test_an_item_without_a_name_or_a_number_of_calories_is_invalid(text):
    with pytest.raises(ValidationError):
        LogMealArgs(items=[text])


def test_a_word_that_is_not_a_meal_type_is_left_out():
    assert LogMealArgs(items=["coffee|5"], meal_type="lunch").meal_type == "lunch"
    assert LogMealArgs(items=["coffee|5"], meal_type="bowl").meal_type is None


def test_a_time_without_its_leading_zero_is_read():
    assert LogMealArgs(items=["coffee|5"], time="7:30").time == "07:30"
    for bad in ("24:00", "7:3", "noon"):
        with pytest.raises(ValidationError):
            LogMealArgs(items=["coffee|5"], time=bad)


async def test_the_model_fixes_an_item_without_calories(stub):
    replies = [
        call("log_meal", {"items": ["turkey sandwich||", "apple|95"]}),
        call("log_meal", {"items": ["turkey sandwich|400", "apple|95"]}, id="call_2"),
        AIMessage(content="Lunch is logged."),
    ]
    spoken, tools = await turn(service(replies, tools=[TOOLS["log_meal"]], tool_settings=SETTINGS), user("lunch"))
    assert spoken == "Lunch is logged." and tools == [("log_meal", "invalid_args"), ("log_meal", "ok")]
    [meal] = stub.meals.values()
    assert meal["description"] == "turkey sandwich and apple"


def test_the_model_is_offered_items_as_text():
    parameters = convert_to_openai_tool(TOOLS["log_meal"])["function"]["parameters"]
    assert parameters["properties"]["items"]["items"]["type"] == "string"
    assert parameters["required"] == ["items"]


# MARK: - Description and trace link


@pytest.mark.parametrize(
    "description, items, expected",
    [
        ("Breakfast", ["breakfast burrito", "latte"], "breakfast burrito and latte"),
        ("  ", ["banana"], "banana"),
        ("lunch", ["turkey sandwich", "apple", "chips"], "turkey sandwich, apple and chips"),
        ("my usual", ["oatmeal"], "oatmeal"),
        ("a breakfast burrito and a latte", ["breakfast burrito", "latte"], "a breakfast burrito and a latte"),
        ("two eggs and toast", ["egg", "toast"], "two eggs and toast"),
        ("leftover chili with cornbread", ["chili", "cornbread"], "leftover chili with cornbread"),
    ],
)
def test_meal_description_falls_back_to_the_items(description, items, expected):
    assert meal_description(description, [{"name": name} for name in items]) == expected


async def test_log_meal_sends_a_built_description_and_the_trace_link(stub):
    trace = "http://ui.test:5050/#/experiments/4/traces?selectedEvaluationId=tr-1"
    items = [{"name": "breakfast burrito", "kcal": 400}, {"name": "latte", "kcal": 190}]
    await invoke("log_meal", trace=trace, description="Breakfast", items=items, meal_type="breakfast", day_offset=-1)
    body = json.loads(stub.requests[-1].content)
    assert body["description"] == "breakfast burrito and latte" and body["trace_url"] == trace


async def test_log_meal_sends_no_trace_link_with_tracing_off(stub):
    await invoke("log_meal", **EGGS, day_offset=-1)
    assert "trace_url" not in json.loads(stub.requests[-1].content)


# MARK: - Check-in calls


async def test_logging_a_meal_closes_a_meal_check_in(stub):
    # Saving the meal settles the call's check-in, even if the model never calls close_check_in.
    meals = FakeCheckIn("meal_not_logged")
    result = await TOOLS["log_meal"].ainvoke({**EGGS, "runtime": runtime(check_in=meals)})
    assert result.endswith("The check-in is closed.") and meals.closed == ["logged"]
    workouts = FakeCheckIn("no_workout")
    result = await TOOLS["log_meal"].ainvoke({**EGGS, "runtime": runtime(check_in=workouts)})
    assert "check-in" not in result and workouts.closed == []
    assert "check-in" not in await invoke("log_meal", **EGGS)


async def test_a_failed_save_leaves_the_check_in_open(stub):
    stub.fail = [500, 500, 500]
    meals = FakeCheckIn("meal_not_logged")
    with pytest.raises(ToolUnavailableError):
        await TOOLS["log_meal"].ainvoke({**EGGS, "runtime": runtime(check_in=meals)})
    assert meals.closed == []
