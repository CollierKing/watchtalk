"""HealthSync client shared by the meal and workout tools.

The tools call HealthSync's API with the URL, token and time zone from the
settings page (SPEC section 8.7); they never open its SQLite file.

```text
[meals.py]    \\
               -> request(settings, method, path) + Bearer -> [HealthSync /api/health/*]
[workouts.py] /   owner_zone(), period_dates(), words()   (shared helpers)
```
"""

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import ToolInputError, ToolUnavailableError

# MARK: - Constants

SOURCE = "watchtalk"
# Per HTTP attempt; a failed attempt is tried once more, within the tool's time limit.
REQUEST_TIMEOUT_SECONDS = 3
RETRY_DELAY_SECONDS = 0.3

Period = Literal["today", "yesterday", "this_week", "last_week", "this_month", "last_month", "last_n_days"]


@dataclass(frozen=True)
class Record:
    """What the error texts call a record type: its noun, ID field and the tools that hand out IDs."""

    noun: str  # "meal"
    id_field: str  # "meal_id"
    id_tools: str  # "log_meal or list_meals"


# MARK: - HTTP


def client(base_url: str, token: str) -> httpx.AsyncClient:
    """Replaced in tests with a stub transport."""
    return httpx.AsyncClient(
        base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=REQUEST_TIMEOUT_SECONDS
    )


async def request(
    settings: ToolSettings, record: Record, method: str, path: str, failed: str, **kwargs: Any
) -> httpx.Response:
    """One HealthSync call, tried once more after a network failure or a 5xx.

    Every request is idempotent (a PUT reuses its client-made ID), so the
    second try cannot store a record twice. Failures become text the model
    can say.
    """
    if not settings.healthsync_url or not settings.healthsync_token:
        raise ToolUnavailableError(
            f"{failed}: {record.noun} logging is not set up. The owner adds the HealthSync URL and token on the "
            "settings page."
        )
    async with client(settings.healthsync_url, settings.healthsync_token) as http:
        for attempt in range(2):
            try:
                response = await http.request(method, path, **kwargs)
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code < 500:
                break
            if attempt == 0:
                await asyncio.sleep(RETRY_DELAY_SECONDS)
    if response is None or response.status_code >= 500 or response.status_code == 429:
        raise ToolUnavailableError(f"{failed}: the HealthSync server is not answering.")
    if response.status_code == 401:
        raise ToolUnavailableError(f"{failed}: HealthSync refused the token. The owner updates it on the settings page.")
    if response.status_code == 404:
        raise ToolInputError(
            f"{failed}: no {record.noun} with that {record.id_field}. Use one from {record.id_tools}."
        )
    if response.status_code == 409:
        raise ToolInputError(f"{failed}: that {record.noun} was deleted.")
    if response.status_code >= 400:
        # HealthSync's errors name the field and rule, never the value.
        raise ToolInputError(f"{failed}: HealthSync refused it ({_error(response)}).")
    return response


def _error(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", response.status_code))
    except ValueError:
        return str(response.status_code)


# MARK: - Time


def owner_zone(settings: ToolSettings) -> tuple[tzinfo, str]:
    """The owner's zone from the settings page, else the host's, with its IANA name for HealthSync."""
    name = settings.time_zone or local_zone_name()
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC"), "UTC"


def local_zone_name() -> str:
    """The host's IANA zone: `TZ`, else the `/etc/localtime` link (macOS and Linux), else UTC."""
    if (tz := os.environ.get("TZ", "").lstrip(":")) and "/" in tz:
        return tz
    target = os.path.realpath("/etc/localtime")
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else "UTC"


def period_dates(today: date, period: str, days: int | None = None) -> tuple[date, date]:
    """The first and last local dates of a period, inclusive."""
    if period == "today":
        return today, today
    if period == "yesterday":
        return today - timedelta(days=1), today - timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    if period == "this_week":
        return monday, today
    if period == "last_week":
        return monday - timedelta(days=7), monday - timedelta(days=1)
    if period == "this_month":
        return today.replace(day=1), today
    if period == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    if period == "last_n_days":
        if not days:
            raise ToolInputError("last_n_days needs days, from 1 to 366.")
        return today - timedelta(days=days - 1), today
    raise ToolInputError(f"Unknown period {period!r}.")


def span_text(first: date, last: date) -> str:
    return f"{first:%A %d %B}" if first == last else f"{first:%d %B} to {last:%d %B}"


def clock_time(value: Any) -> Any:
    """'7:30' as '07:30', so the model need not write the call again; anything else is left to the pattern."""
    return f"0{value}" if isinstance(value, str) and re.fullmatch(r"\d:\d\d", value) else value


# MARK: - Words


def fields(text: str, count: int) -> list[str]:
    """The `count` parts of a 'name|value|value' argument; parts left off at the end are empty."""
    parts = [p.strip() for p in text.split("|")]
    parts = ["" if p.lower() in ("null", "none") else p for p in parts]
    while len(parts) > count and not parts[-1]:
        parts.pop()
    if len(parts) > count:
        raise ValueError(f"use at most {count} parts separated by |")
    return parts + [""] * (count - len(parts))


def words(text: str) -> list[str]:
    """Lowercase words with plurals reduced to the singular, for matching."""
    return [singular(w) for w in re.findall(r"[a-z0-9']+", text.lower())]


def singular(word: str) -> str:
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "sses", "xes", "zes")):
        return word[:-2]
    if len(word) > 2 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def matches(name: str, phrases: list[list[str]]) -> bool:
    """True when the name contains one of the phrases as whole consecutive words."""
    name_words = words(name)
    return any(
        name_words[i : i + len(p)] == p for p in phrases if p for i in range(len(name_words) - len(p) + 1)
    )
