"""Weather tool: today's summary, the next three days, or both (SPEC section 8.5).

Forecasts come from Open-Meteo, which needs no key. Only the place asked
about leaves the host: its name for the lookup, then its coordinates.

```text
[agent] -> weather(days, place?) -> place name -> geocoding-api.open-meteo.com (kept in memory)
                                 -> latitude, longitude -> api.open-meteo.com/v1/forecast -> one line a day
```

What the caller asked for wins; "usual" is the settings page's choice
(section 8.7). Tool arguments and results never reach the logs (section 8.4).
"""

import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

import httpx
from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, BeforeValidator, Field

from watchtalk_server.tool_settings import MAX_PLACE_LENGTH, ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
# Two requests, each tried at most twice, fit the profile's 10 s tool limit.
REQUEST_TIMEOUT_SECONDS = 2
RETRY_DELAY_SECONDS = 0.3
FORECAST_DAYS = 4  # today and the next three
MAX_KNOWN_PLACES = 64

# The first and last + 1 of the four days each answer covers.
SPANS: dict[str, tuple[int, int]] = {
    "today": (0, 1), "tomorrow": (1, 2), "next_3_days": (1, 4), "today_and_next_3_days": (0, 4)
}  # fmt: skip
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
Day = Literal[
    "usual", "today", "tomorrow", "next_3_days", "today_and_next_3_days",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
]  # fmt: skip
DEFAULT_DAYS = "today_and_next_3_days"
DEFAULT_UNITS = "fahrenheit"

UNITS: dict[str, dict[str, str]] = {
    "fahrenheit": {"temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch"},
    "celsius": {"temperature_unit": "celsius", "wind_speed_unit": "kmh", "precipitation_unit": "mm"},
}
# A day's wind worth saying, with the words for its unit.
WINDY: dict[str, tuple[int, str]] = {"fahrenheit": (20, "miles an hour"), "celsius": (32, "kilometers an hour")}

# WMO weather codes as Open-Meteo documents them.
CONDITIONS: dict[int, str] = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "heavy showers", 85: "light snow showers", 86: "heavy snow showers",
    95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with heavy hail",
}  # fmt: skip
FIRST_WET_CODE = 51
# A wet code with no measurable amount and less than this chance is left out.
LIKELY_PERCENT = 20
# At or below this low, precipitation may be snow.
COLD = {"fahrenheit": 37, "celsius": 3}
SNOW_CODES = {71, 73, 75, 77, 85, 86}

# MARK: - Arguments


def _lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


# "Friday" as "friday", so the model need not write the call again.
Days = Annotated[Day, BeforeValidator(_lower)]


class WeatherArgs(BaseModel):
    days: Days = Field(
        "usual",
        description=(
            "'usual' if the user named no day, with or without a place; 'today' only for now, today or tonight; "
            "'tomorrow' for tomorrow; a weekday if the user named one; 'next_3_days' for the coming days without "
            "today; 'today_and_next_3_days' for today and the coming days."
        ),
    )
    place: str | None = Field(
        None,
        description="Only if the user named a place: 'City' or 'City, State or Country' in full, e.g. 'London, United Kingdom'; else null.",
        max_length=MAX_PLACE_LENGTH,
    )


# MARK: - Tool


@tool(args_schema=WeatherArgs)
async def weather(runtime: ToolRuntime[AgentContext], days: str = "usual", place: str | None = None) -> str:
    """The weather forecast: today, the next three days, or both."""
    settings = runtime.context.settings
    units = settings.weather_units or DEFAULT_UNITS
    if days == "usual":
        days = settings.weather_days or DEFAULT_DAYS
    async with client() as http:
        spot = await locate(http, settings, (place or "").strip())
        params = {
            "latitude": spot.latitude,
            "longitude": spot.longitude,
            "current": "temperature_2m,weather_code",
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                "precipitation_sum,cloud_cover_mean,wind_speed_10m_max"
            ),
            # Days are the place's own, so "today" is today there.
            "timezone": "auto",
            "forecast_days": FORECAST_DAYS,
            **UNITS[units],
        }
        data = await get(http, FORECAST_URL, params)
    try:
        return report(spot.name, data, days, units)
    except (KeyError, IndexError, TypeError, ValueError):
        raise ToolUnavailableError("The weather service sent a forecast that could not be read.") from None


TOOLS = (weather,)
READ_ONLY = {"weather"}

# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {}

# In place of `agent.OPENING_HINT` (tools.REPLY_HINTS), which asks for two
# sentences: with it, the model folded four days into one line.
REPLY_HINTS: dict[str, str] = {
    "weather": (
        "\n(Short sentences to be spoken: no list, no markdown, 'degrees' instead of the symbol. Say only what is above, "
        "and ask nothing at the end.)"
    ),
}

# MARK: - Place


@dataclass(frozen=True)
class Spot:
    name: str
    latitude: float
    longitude: float


# Places already looked up, by the words used; coordinates do not change.
_known: dict[str, Spot] = {}


async def locate(http: httpx.AsyncClient, settings: ToolSettings, said: str) -> Spot:
    """The place the user named, else the settings page's."""
    words = said or settings.weather_place
    if not words:
        raise ToolUnavailableError(
            "No place is set for the weather. Ask the user which city, or the owner sets one on the settings page."
        )
    key = words.casefold()
    if key in _known:
        return _known[key]
    data = await get(http, GEOCODING_URL, {"name": words, "count": 1, "language": "en", "format": "json"})
    results = data.get("results")
    if not results:
        if said:
            raise ToolInputError("No place with that name. Use 'City' or 'City, Country' with full names.")
        raise ToolUnavailableError("The place set on the settings page was not found; the owner changes it there.")
    try:
        found = results[0]
        # City, then region or country, as a person would say it.
        parts = dict.fromkeys(p for p in (found["name"], found.get("admin1"), found.get("country")) if p)
        spot = Spot(", ".join(parts), float(found["latitude"]), float(found["longitude"]))
    except (KeyError, IndexError, TypeError, ValueError):
        raise ToolUnavailableError("The weather service sent a place that could not be read.") from None
    if len(_known) >= MAX_KNOWN_PLACES:
        _known.clear()
    _known[key] = spot
    return spot


# MARK: - Report


def report(name: str, data: dict[str, Any], days: str, units: str) -> str:
    """One line a day, close to what is said."""
    daily = data["daily"]
    dates = [date.fromisoformat(d) for d in daily["time"]]
    first, last = span(days, dates)
    lines = [f"Weather for {name}, in degrees {units.capitalize()}."]
    for i in range(first, last):
        label = {0: "Today, ", 1: "Tomorrow, "}.get(i, "") + f"{dates[i]:%A}"
        # In today's own line: on a line of its own, the model said it in place of the last day.
        now = f"now {round(data['current']['temperature_2m'])}, " if i == 0 else ""
        lines.append(f"{label}: {now}{day_text({key: values[i] for key, values in daily.items()}, units)}.")
    if last - first > 1:
        # The last thing read before the reply, naming the days: without it the model sums the later ones up.
        ends = ["Today", "Tomorrow"][first], f"{dates[last - 1]:%A}"
        lines.append(
            "Answer a yes or no question in one sentence. Otherwise say one sentence for each day, from "
            f"{ends[0]} through {ends[1]}, each with its own high and low; never combine or skip a day."
        )
    return "\n".join(lines)


def span(days: str, dates: list[date]) -> tuple[int, int]:
    """The first and last + 1 of `dates` to report; a weekday is the one among them."""
    if days in SPANS:
        return SPANS[days]
    for i, day in enumerate(dates):
        if day.weekday() == WEEKDAYS.index(days):
            return i, i + 1
    raise ToolInputError(f"The forecast only reaches {dates[-1]:%A}. Tell the user so.")


def day_text(day: dict[str, Any], units: str) -> str:
    high, low = round(day["temperature_2m_max"]), round(day["temperature_2m_min"])
    code = day.get("weather_code")
    chance = day.get("precipitation_probability_max")
    sky, wet = condition(day)
    parts = [sky] if sky else []
    parts.append(f"high {high}, low {low}")
    if chance is not None and (wet or chance >= LIKELY_PERCENT):
        snow = low <= COLD[units] or code in SNOW_CODES
        parts.append(f"{round(chance)}% chance of {'rain or snow' if snow else 'rain'}")
    elif chance is not None:
        parts.append("dry")
    wind = day.get("wind_speed_10m_max")
    enough, unit = WINDY[units]
    if wind is not None and wind >= enough:
        parts.append(f"wind to {round(wind)} {unit}")
    return ", ".join(parts)


def condition(day: dict[str, Any]) -> tuple[str | None, bool]:
    """The day's weather in words, and whether it is wet.

    Open-Meteo's daily code is the day's most severe hour, so it can say rain
    on a day with no measurable rain and next to no chance of it. Such a day
    is described by its clouds.
    """
    code = day.get("weather_code")
    if code is None:
        return None, False
    amount, chance, clouds = (
        day.get(k) for k in ("precipitation_sum", "precipitation_probability_max", "cloud_cover_mean")
    )
    dry = amount == 0 and chance is not None and chance < LIKELY_PERCENT
    if code < FIRST_WET_CODE or not dry or clouds is None:
        return CONDITIONS.get(code), code >= FIRST_WET_CODE
    return CONDITIONS[0 if clouds < 20 else 2 if clouds < 70 else 3], False


# MARK: - HTTP


def client() -> httpx.AsyncClient:
    """Replaced in tests with a stub transport."""
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)


async def get(http: httpx.AsyncClient, url: str, params: dict[str, Any]) -> dict[str, Any]:
    """One Open-Meteo request, tried once more after a network failure or a 5xx."""
    for attempt in range(2):
        try:
            response = await http.get(url, params=params)
        except httpx.TransportError:
            response = None
        if response is not None and response.status_code < 500:
            break
        if attempt == 0:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
    if response is not None and response.status_code == 200:
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
    if response is not None and response.status_code == 429:
        raise ToolUnavailableError("The weather service's request limit is reached; try again later.")
    raise ToolUnavailableError("The weather service is not answering.")
