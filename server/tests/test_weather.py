"""Weather tool against a stub Open-Meteo: no network, no Ollama."""

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from watchtalk_server import weather as weather_module
from watchtalk_server.agent import OPENING_HINT
from watchtalk_server.tool_settings import WEATHER_DAYS, WEATHER_UNITS, ToolSettings
from watchtalk_server.toolkit import ToolInputError, ToolUnavailableError
from watchtalk_server.tools import CUES, HINTS, READ_ONLY, REPLY_HINTS, TOOLS
from watchtalk_server.weather import DEFAULT_DAYS, DEFAULT_UNITS, SPANS, UNITS, WINDY, WeatherArgs, condition, day_text

from .test_agent import call, service, turn, user, said
from .test_meals import runtime

SETTINGS = ToolSettings(weather_place="Berlin, Germany")
# 2026-11-24 is a Tuesday.
FORECAST = {
    "current": {"temperature_2m": 35.5, "weather_code": 3},
    "daily": {
        "time": ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"],
        "weather_code": [61, 3, 80, 71],
        "temperature_2m_max": [37.1, 35.1, 43.4, 31.2],
        "temperature_2m_min": [33.0, 31.1, 40.2, 26.0],
        "precipitation_probability_max": [3, 0, 80, 60],
        "precipitation_sum": [0.0, 0.0, 0.2, 0.1],
        "cloud_cover_mean": [92, 87, 95, 99],
        "wind_speed_10m_max": [8.6, 25.4, 8.1, 6.1],
    },
}
TODAY = "Today, Tuesday: now 36, overcast, high 37, low 33, dry."
TOMORROW = "Tomorrow, Wednesday: overcast, high 35, low 31, dry, wind to 25 miles an hour."
THURSDAY = "Thursday: light showers, high 43, low 40, 80% chance of rain."
FRIDAY = "Friday: light snow, high 31, low 26, 60% chance of rain or snow."

# MARK: - Stub Open-Meteo


class StubOpenMeteo:
    """Knows Berlin and Tokyo; `fail` lists failures to give first."""

    PLACES = {
        "Berlin, Germany": {"name": "Berlin", "admin1": "State of Berlin", "country": "Germany", "latitude": 52.5, "longitude": 13.4},
        "Tokyo": {"name": "Tokyo", "admin1": "Tokyo", "country": "Japan", "latitude": 35.7, "longitude": 139.7},
    }

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.fail: list = []
        self.forecast = FORECAST

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure if isinstance(failure, httpx.Response) else httpx.Response(failure, json={"error": True})
        if request.url.host == "geocoding-api.open-meteo.com":
            place = self.PLACES.get(request.url.params["name"])
            # Open-Meteo leaves `results` out when nothing matches.
            return httpx.Response(200, json={"results": [place]} if place else {"generationtime_ms": 0.1})
        return httpx.Response(200, json=self.forecast)

    @property
    def hosts(self) -> list[str]:
        return [r.url.host.split(".")[0] for r in self.requests]


@pytest.fixture
def stub(monkeypatch):
    server = StubOpenMeteo()
    monkeypatch.setattr(weather_module, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(server)))
    monkeypatch.setattr(weather_module, "RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(weather_module, "_known", {})
    return server


async def invoke(settings: ToolSettings = SETTINGS, **args) -> str:
    return await TOOLS["weather"].ainvoke({**args, "runtime": runtime(settings)})


def day_lines(result: str) -> list[str]:
    return result.splitlines()[1:]


# MARK: - Days


async def test_today_and_the_next_three_days_by_default(stub):
    result = await invoke()
    assert result.startswith("Weather for Berlin, State of Berlin, Germany, in degrees Fahrenheit.")
    lines = day_lines(result)
    assert lines[:4] == [TODAY, TOMORROW, THURSDAY, FRIDAY]
    # Names the days, so the model says each one.
    assert "from Today through Friday" in lines[4]


@pytest.mark.parametrize(
    "preference, days, expected",
    [
        ("today", "usual", [TODAY]),
        ("next_3_days", "usual", [TOMORROW, THURSDAY, FRIDAY]),
        ("today_and_next_3_days", "usual", [TODAY, TOMORROW, THURSDAY, FRIDAY]),
        # What the caller asked for wins over the preference.
        ("today", "next_3_days", [TOMORROW, THURSDAY, FRIDAY]),
        ("next_3_days", "today", [TODAY]),
        ("today", "today_and_next_3_days", [TODAY, TOMORROW, THURSDAY, FRIDAY]),
        ("today", "tomorrow", [TOMORROW]),
        # The model writes weekdays as it heard them; code finds the date.
        ("today", "Friday", [FRIDAY]),
        ("today", "tuesday", [TODAY]),
    ],
)
async def test_days_come_from_the_caller_else_the_settings_page(stub, preference, days, expected):
    lines = day_lines(await invoke(ToolSettings(weather_place="Tokyo", weather_days=preference), days=days))
    assert lines[: len(expected)] == expected and len(lines) == len(expected) + (len(expected) > 1)


async def test_a_weekday_past_the_forecast_is_an_input_error(stub):
    with pytest.raises(ToolInputError, match="only reaches Friday"):
        await invoke(days="monday")
    with pytest.raises(ValidationError):
        WeatherArgs(days="next week")


def test_the_settings_pages_choices_are_the_tools():
    assert set(WEATHER_DAYS) <= set(SPANS) and DEFAULT_DAYS == WEATHER_DAYS[0]
    assert set(WEATHER_UNITS) == set(UNITS) == set(WINDY) == set(weather_module.COLD)
    assert DEFAULT_UNITS == WEATHER_UNITS[0]


# MARK: - Place and units


async def test_a_named_place_wins_and_is_looked_up_once(stub):
    assert (await invoke(place="Tokyo")).startswith("Weather for Tokyo, Japan,")
    assert stub.hosts == ["geocoding-api", "api"]
    params = stub.requests[1].url.params
    assert (params["latitude"], params["longitude"]) == ("35.7", "139.7")
    assert params["timezone"] == "auto" and params["forecast_days"] == "4"
    await invoke(place="tokyo")
    assert stub.hosts == ["geocoding-api", "api", "api"]


async def test_units_come_from_the_settings_page(stub):
    await invoke()
    assert stub.requests[-1].url.params["temperature_unit"] == "fahrenheit"
    result = await invoke(ToolSettings(weather_place="Tokyo", weather_units="celsius"))
    params = stub.requests[-1].url.params
    assert (params["temperature_unit"], params["wind_speed_unit"]) == ("celsius", "kmh")
    assert "in degrees Celsius" in result


async def test_without_a_place_the_agent_is_told_to_ask(stub):
    with pytest.raises(ToolUnavailableError, match="which city"):
        await invoke(ToolSettings())
    assert not stub.requests
    assert "Tokyo" in await invoke(ToolSettings(), place="Tokyo")


async def test_an_unknown_place_says_whose_it_is(stub):
    with pytest.raises(ToolInputError, match="City, Country"):
        await invoke(place="Nowhere")
    with pytest.raises(ToolUnavailableError, match="settings page was not found"):
        await invoke(ToolSettings(weather_place="Nowhere"))


# MARK: - A day in words


def test_a_wet_code_without_rain_is_described_by_its_clouds():
    # Seen from Open-Meteo: code 61 (rain) with 0 mm and a 3% chance.
    day = {"weather_code": 61, "precipitation_sum": 0.0, "precipitation_probability_max": 3}
    assert condition({**day, "cloud_cover_mean": 5}) == ("clear", False)
    assert condition({**day, "cloud_cover_mean": 43}) == ("partly cloudy", False)
    assert condition({**day, "cloud_cover_mean": 92}) == ("overcast", False)
    assert condition({**day, "cloud_cover_mean": 92, "precipitation_sum": 0.1}) == ("light rain", True)
    assert condition({**day, "cloud_cover_mean": 92, "precipitation_probability_max": 40}) == ("light rain", True)
    assert condition(day) == ("light rain", True)
    assert condition({"weather_code": 45}) == ("fog", False)


def test_missing_values_are_left_out():
    day = {"temperature_2m_max": 20.4, "temperature_2m_min": -0.4}
    assert day_text(day, "celsius") == "high 20, low 0"
    assert day_text({**day, "weather_code": 4, "precipitation_probability_max": None}, "celsius") == "high 20, low 0"


# MARK: - Failures


async def test_one_network_failure_or_5xx_is_retried(stub):
    stub.fail = [httpx.ConnectTimeout("slow")]
    assert TODAY in await invoke()
    stub.fail = [503]
    assert TODAY in await invoke()


@pytest.mark.parametrize(
    "fail, text",
    [
        ([503, 503], "not answering"),
        ([httpx.ConnectError("down"), httpx.ConnectError("down")], "not answering"),
        ([400], "not answering"),
        ([429], "request limit"),
        ([httpx.Response(200, text="<html>")], "not answering"),
        ([httpx.Response(200, json={"results": [{"name": "Berlin"}]})], "could not be read"),
    ],
)
async def test_failures_become_text_the_model_can_say(stub, fail, text):
    stub.fail = fail
    with pytest.raises(ToolUnavailableError, match=text):
        await invoke()


async def test_an_unreadable_forecast_is_unavailable(stub):
    stub.forecast = {"daily": {"time": []}}
    with pytest.raises(ToolUnavailableError, match="could not be read"):
        await invoke()
    with pytest.raises(ToolUnavailableError, match="could not be read"):
        await invoke(days="friday")


# MARK: - Agent


def test_weather_is_registered():
    # its description is enough; no hint.
    assert "weather" in READ_ONLY and "weather" not in HINTS and "weather" in CUES


async def test_the_agent_calls_the_tool_and_its_own_reply_hint_replaces_the_opening_one(stub):
    svc = service(
        [call("weather", {"days": "today"}), AIMessage("Overcast, with a high of 37.")],
        tools=[TOOLS["weather"]],
        tool_settings=SETTINGS,
        reply_hints=REPLY_HINTS,
    )
    context = user("What's the weather today?")
    spoken, events = await turn(svc, context)
    assert spoken == "Overcast, with a high of 37." and ("weather", "ok") in events
    result = said(context.get_messages())[2]["content"]
    assert TODAY in result and result.endswith(REPLY_HINTS["weather"]) and OPENING_HINT not in result


def test_reply_hints_name_tools():
    assert set(REPLY_HINTS) <= set(TOOLS)
