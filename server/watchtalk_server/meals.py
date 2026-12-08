"""Meal tools: log, list and delete meals in the HealthSync database (SPEC section 8.5).

The tools call HealthSync's meal API through the shared client in
`healthsync.py`, with the URL and token from the settings page (section
8.7); they never open its SQLite file.

```text
[agent] -> log_meal(items with kcal) -> PUT /api/health/meals/{uuid} + Bearer -> [HealthSync] -> [meals]
        -> list_meals(day_offset)    -> GET /api/health/meals?from&to&time_zone
        -> delete_meal(meal_id)      -> DELETE /api/health/meals/{uuid}
        -> move_meal(meal_id, day)   -> GET last 31 days -> PUT same uuid, new eaten_at
        -> meal_summary(period, foods) -> GET for the whole range -> code counts and sums
```

Calories are the model's estimates, filled into `log_meal`'s arguments
(45 of 45 valid calls in model checks; estimates run low). Tool
arguments and results never reach the logs (section 8.4).
"""

import re
import uuid
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Annotated, Any, Literal, get_args

import httpx
from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, BeforeValidator, Field, WithJsonSchema

from watchtalk_server.healthsync import (
    SOURCE,
    Period,
    Record,
    clock_time,
    fields,
    local_zone_name,  # noqa: F401 (tests and callers import it from here)
    matches,
    owner_zone,
    period_dates,
    request as healthsync_request,
    singular,
    span_text,
    words,
)
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError

# MARK: - Constants

MEALS_PATH = "/api/health/meals"
MEAL = Record(noun="meal", id_field="meal_id", id_tools="log_meal or list_meals")
MealType = Literal["breakfast", "lunch", "dinner", "snack", "other"]
# When the caller names a meal but no time.
DEFAULT_TIMES: dict[str, time] = {"breakfast": time(8, 0), "lunch": time(12, 30), "dinner": time(19, 0)}
# How far back `move_meal` looks for the meal it moves (as `list_meals`).
MOVE_LOOKBACK_DAYS = 30
MEAL_ID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

# MARK: - Arguments


class MealItem(BaseModel):
    name: str = Field(description="One food or drink, e.g. 'scrambled eggs'.", min_length=1, max_length=200)
    quantity: str | None = Field(
        None, description="Amount as said, e.g. '2', '1 slice', 'large'; null if not said.", max_length=64
    )
    kcal: int = Field(
        description=(
            "Estimated calories for the whole quantity eaten, not per unit (3 slices is three times one "
            "slice); a typical portion if no amount was said."
        ),
        ge=0,
        le=5000,
    )


def _item_fields(value: Any) -> Any:
    """'scrambled eggs|140|2' as a `MealItem`'s fields; anything but a string is left to the model's own check."""
    if not isinstance(value, str):
        return value
    name, kcal, quantity = fields(value, 3)
    number = re.search(r"\d+", kcal)  # "about 140 kcal" too
    if not number:
        raise ValueError("write the item as name|kcal|quantity, with a number of calories")
    return {"name": name, "kcal": number[0], "quantity": quantity or None}


def _known_meal_type(value: Any) -> Any:
    """The model sometimes gives a word that is not one ("bowl"); then the time decides, as for none."""
    return value if not isinstance(value, str) or value in get_args(MealType) else None


# The model writes an item as one short string: each key and bracket of an
# object is a token it generates before the caller hears anything.
# Asked to copy the amount word for word, it kept "six eggs" and "two tacos"
# 10 times in 10; described as an optional field, 0 to 5 times.
ItemText = Annotated[
    MealItem,
    BeforeValidator(_item_fields),
    WithJsonSchema(
        {
            "type": "string",
            "description": (
                "name|kcal|quantity. Copy the amount the user said into quantity, word for word, never dropping it: "
                "'six eggs' is 'eggs|420|6', 'two tacos' 'tacos|400|2'; no amount said, leave it off: 'coffee|5'. "
                "kcal: estimated calories for the whole quantity eaten, not per unit."
            ),
        }
    ),
]


class LogMealArgs(BaseModel):
    items: list[ItemText] = Field(
        description=(
            "Each food or drink separately and once. Either a dish or its parts, never both: 'a burrito bowl with "
            "chicken and rice' is ['chicken|250', 'rice|200'], with no burrito bowl."
        ),
        min_length=1,
        max_length=30,
    )
    description: str | None = Field(
        None,
        description="Only if the user named the meal in words its items do not show, e.g. 'Thanksgiving leftovers'.",
        max_length=1000,
    )
    meal_type: Annotated[MealType | None, BeforeValidator(_known_meal_type)] = Field(
        None, description="If said or clear; null otherwise."
    )
    day_offset: int = Field(
        0,
        description=(
            "Day eaten, counted from the date in the latest time note: 0 that day, -1 the day before, -2 two days "
            "before. Last night's dinner told after midnight is -1."
        ),
        ge=-7,
        le=0,
    )
    time: Annotated[str | None, BeforeValidator(clock_time)] = Field(
        None,
        description=(
            "Only if the user said a clock time: local HH:MM (24 h), e.g. '19:30'. Leave it out for 'breakfast', "
            "'this morning' or 'just now'."
        ),
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
    )


class ListMealsArgs(BaseModel):
    day_offset: int = Field(0, description="Day to list relative to today: 0 today, -1 yesterday.", ge=-30, le=0)


class MealSummaryArgs(BaseModel):
    period: Period = Field(description="The period asked about. Weeks start on Monday; this_week and this_month end today.")
    days: int | None = Field(None, description="For last_n_days only: how many days, ending today.", ge=1, le=366)
    foods: list[str] | None = Field(
        None,
        description=(
            "Foods to count, as single words or short phrases, with any synonyms (e.g. ['sandwich', 'sub']); "
            "null for totals over all meals."
        ),
        max_length=5,
    )


class DeleteMealArgs(BaseModel):
    meal_id: str = Field(description="The meal_id from log_meal or list_meals.", pattern=MEAL_ID_PATTERN)


class MoveMealArgs(BaseModel):
    meal_id: str = Field(description="The meal_id from log_meal or list_meals.", pattern=MEAL_ID_PATTERN)
    day_offset: int = Field(
        description="Day it was really eaten, relative to today: 0 today, -1 yesterday, -2 two days ago.", ge=-7, le=0
    )
    time: Annotated[str | None, BeforeValidator(clock_time)] = Field(
        None,
        description="Only if the user said a new clock time: local HH:MM (24 h). Leave it out otherwise.",
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
    )
    meal_type: Annotated[MealType | None, BeforeValidator(_known_meal_type)] = Field(
        None, description="Only if the user said it was a different meal; null keeps it."
    )


# MARK: - Tools


@tool(args_schema=LogMealArgs)
async def log_meal(
    items: list[ItemText],
    runtime: ToolRuntime[AgentContext],
    description: str | None = None,
    meal_type: MealType | None = None,
    day_offset: int = 0,
    time: str | None = None,
) -> str:
    """Log a meal or snack the user ate, with each item and its estimated calories."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    eaten, meal_type = resolve_meal_time(datetime.now(zone), day_offset, time, meal_type)
    meal_id = str(uuid.uuid4())
    stored_items = [MealItem.model_validate(i).model_dump() for i in items]
    body = {
        "eaten_at": eaten.isoformat(),
        "time_zone": zone_name,
        "meal_type": meal_type,
        "description": meal_description(description or "", stored_items),
        "items": stored_items,
        "source": SOURCE,
    }
    # the MLflow trace of this turn, linked from the dashboard's Meals page.
    if trace := runtime.context.trace_link():
        body["trace_url"] = trace
    meal = (await request(settings, "PUT", f"{MEALS_PATH}/{meal_id}", "Not saved", json=body)).json()
    listed = "; ".join(_item_text(i) for i in meal["items"])
    closed = await runtime.context.logged("meals")
    return (
        f"Saved {meal['meal_type']} on {eaten:%A %d %B} at {eaten:%H:%M}: {listed}. "
        f"About {meal['kcal_total']} kcal in all (estimates). meal_id={meal['meal_id']}{closed}"
    )


@tool(args_schema=ListMealsArgs)
async def list_meals(runtime: ToolRuntime[AgentContext], day_offset: int = 0) -> str:
    """The meals the user logged on one day, with estimated calories."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    day = datetime.now(zone).date() + timedelta(days=day_offset)
    params = {"from": day.isoformat(), "to": day.isoformat(), "time_zone": zone_name}
    meals = (await request(settings, "GET", MEALS_PATH, "Could not read meals", params=params)).json()["meals"]
    if not meals:
        return f"No meals logged on {day:%A %d %B}."
    lines = []
    for meal in meals:
        eaten = datetime.fromisoformat(meal["eaten_at"]).astimezone(zone)
        lines.append(
            f"{eaten:%H:%M} {meal['meal_type']}: {meal['description']}, about {meal['kcal_total']} kcal "
            f"(meal_id={meal['meal_id']})"
        )
    total = sum(m["kcal_total"] for m in meals)
    return f"Meals on {day:%A %d %B}: " + "; ".join(lines) + f". About {total} kcal in all (estimates)."


@tool(args_schema=DeleteMealArgs)
async def delete_meal(meal_id: str, runtime: ToolRuntime[AgentContext]) -> str:
    """Remove a logged meal, for example when the user says to scratch it."""
    await request(runtime.context.settings, "DELETE", f"{MEALS_PATH}/{meal_id.lower()}", "Not deleted")
    return "Deleted."


@tool(args_schema=MoveMealArgs)
async def move_meal(
    meal_id: str,
    day_offset: int,
    runtime: ToolRuntime[AgentContext],
    time: str | None = None,
    meal_type: MealType | None = None,
) -> str:
    """Move a logged meal to the day (and time) it was really eaten, e.g. when the user says it was yesterday's."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    now = datetime.now(zone)
    first = now.date() - timedelta(days=MOVE_LOOKBACK_DAYS)
    params = {"from": first.isoformat(), "to": now.date().isoformat(), "time_zone": zone_name}
    meals = (await request(settings, "GET", MEALS_PATH, "Not moved", params=params)).json()["meals"]
    meal = next((m for m in meals if m["meal_id"].lower() == meal_id.lower()), None)
    if meal is None:
        raise ToolInputError(
            f"No meal with that meal_id in the last {MOVE_LOOKBACK_DAYS} days. Call list_meals for the day it is "
            "logged on and use its meal_id."
        )
    was = datetime.fromisoformat(meal["eaten_at"]).astimezone(zone)
    new_type = meal_type or meal["meal_type"]
    eaten = moved_meal_time(now, was, day_offset, time, new_type)
    if eaten == was and new_type == meal["meal_type"]:
        return f"That {new_type} is already logged on {eaten:%A %d %B} at {eaten:%H:%M}; nothing was changed."
    body = {
        "eaten_at": eaten.isoformat(),
        "time_zone": zone_name,
        "meal_type": new_type,
        "description": meal["description"],
        "items": meal["items"],
        "source": meal.get("source") or SOURCE,
    }
    if meal.get("trace_url"):
        body["trace_url"] = meal["trace_url"]
    # The same meal_id: HealthSync updates the meal in place, so it is never logged twice.
    saved = (await request(settings, "PUT", f"{MEALS_PATH}/{meal['meal_id']}", "Not moved", json=body)).json()
    return (
        f"Moved {meal['meal_type']} ({meal['description']}) from {was:%A %d %B} at {was:%H:%M} to "
        f"{saved['meal_type']} on {eaten:%A %d %B} at {eaten:%H:%M}. meal_id={saved['meal_id']}"
    )


@tool(args_schema=MealSummaryArgs)
async def meal_summary(
    period: str, runtime: ToolRuntime[AgentContext], days: int | None = None, foods: list[str] | None = None
) -> str:
    """Counts and calorie totals over the user's meals for a period, optionally only for some foods."""
    settings = runtime.context.settings
    zone, zone_name = owner_zone(settings)
    first, last = period_dates(datetime.now(zone).date(), period, days)
    params = {"from": first.isoformat(), "to": last.isoformat(), "time_zone": zone_name}
    meals = (await request(settings, "GET", MEALS_PATH, "Could not read meals", params=params)).json()["meals"]
    return summarize(meals, zone, first, last, [f for f in foods or [] if f.strip()])


# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {
    "log_meal": (
        "When the user says they ate or drank something, call log_meal once with every item right away, "
        "estimating a typical portion instead of asking. Say a meal is logged only after log_meal returned without "
        "an error. Never read a meal_id aloud."
    ),
    "move_meal": "A logged meal eaten on another day or at another time goes to move_meal with its meal_id; never log it again.",
    "meal_summary": "For counts or calories over several days, give meal_summary's numbers; never count meals yourself.",
}

# MARK: - Description

MEAL_WORDS = {"breakfast", "lunch", "dinner", "snack", "other", "meal", "brunch", "supper"}


def meal_description(description: str, items: list[dict[str, Any]]) -> str:
    """The model's description, unless it says nothing about the food; then one built from the items.

    In model checks the model sometimes passed only the meal type
    ("Breakfast"); a description that is empty, only meal words, or names
    none of the items is replaced with the item names ("breakfast burrito
    and latte").
    """
    text = description.strip()
    words = {singular(w) for w in re.findall(r"[a-z]+", text.lower())}
    item_words = {singular(w) for item in items for w in re.findall(r"[a-z]+", item["name"].lower())} - MEAL_WORDS
    if text and not words <= MEAL_WORDS and (not item_words or words & item_words):
        return text
    names = [item["name"].strip() for item in items]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# MARK: - Time


def resolve_meal_time(
    now: datetime, day_offset: int, at: str | None, meal_type: str | None
) -> tuple[datetime, str]:
    """When the meal was eaten, in `now`'s zone, and its type.

    A said time wins; else the named meal's usual time; else now (today) or
    noon (an earlier day). Never later than now. Without a type, the time of
    day decides it.
    """
    day: date = now.date() + timedelta(days=day_offset)
    if at:
        wall = time.fromisoformat(at)
    elif meal_type in DEFAULT_TIMES:
        wall = DEFAULT_TIMES[meal_type]
    else:
        wall = now.time().replace(second=0, microsecond=0) if day_offset == 0 else time(12, 0)
    eaten = min(datetime.combine(day, wall, now.tzinfo), now).replace(second=0, microsecond=0)
    return eaten, meal_type or meal_type_at(eaten.hour)


def moved_meal_time(now: datetime, was: datetime, day_offset: int, at: str | None, meal_type: str) -> datetime:
    """A moved meal's new time on the new day, in `now`'s zone; never later than now.

    The said time wins. Else the old clock time, when it fits the meal type;
    else the type's usual time: a dinner logged at 00:35 (log_meal's "now") and moved to yesterday is yesterday's 19:00, not 00:35.
    """
    day = now.date() + timedelta(days=day_offset)
    old = was.astimezone(now.tzinfo).time().replace(second=0, microsecond=0)
    if at:
        wall = time.fromisoformat(at)
    elif meal_type in DEFAULT_TIMES and meal_type_at(old.hour) != meal_type:
        wall = DEFAULT_TIMES[meal_type]
    else:
        wall = old
    return min(datetime.combine(day, wall, now.tzinfo), now).replace(second=0, microsecond=0)


def meal_type_at(hour: int) -> str:
    if 4 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 16:
        return "lunch"
    if 17 <= hour < 22:
        return "dinner"
    return "snack"


# MARK: - Summary


def stated_count(quantity: str | None) -> int:
    """A quantity's leading whole number ("2", "3 slices"), else 1."""
    match = re.match(r"\s*(\d+)\b", quantity or "")
    return int(match.group(1)) if match and 0 < int(match.group(1)) <= 100 else 1


def summarize(meals: list[dict[str, Any]], zone: tzinfo, first: date, last: date, foods: list[str]) -> str:
    span = span_text(first, last)
    if not foods:
        if not meals:
            return f"No meals logged from {span}."
        days = {datetime.fromisoformat(m["eaten_at"]).astimezone(zone).date() for m in meals}
        kcal = sum(m["kcal_total"] for m in meals)
        return (
            f"From {span}: {len(meals)} meals logged on {len(days)} days, about {kcal} kcal in all; "
            f"daily average about {round(kcal / len(days))} kcal over those {len(days)} days (estimates)."
        )
    phrases = [words(f) for f in foods]
    hits = []
    for meal in meals:
        eaten = datetime.fromisoformat(meal["eaten_at"]).astimezone(zone)
        hits += [(eaten, meal, item) for item in meal["items"] if matches(item["name"], phrases)]
    asked = ", ".join(foods)
    if not hits:
        return f"No items matching {asked} logged from {span}."
    count = sum(stated_count(item.get("quantity")) for _, _, item in hits)
    meal_ids = {meal["meal_id"] for _, meal, _ in hits}
    days = {eaten.date() for eaten, _, _ in hits}
    kcal = sum(item["kcal"] for _, _, item in hits)
    examples = "; ".join(
        f"{eaten:%a %d %b} {meal['meal_type']}: {item['name']}"
        + (f" ({item['quantity']})" if item.get("quantity") else "")
        for eaten, meal, item in hits[:5]
    )
    return (
        f"From {span}, {asked}: {count} by stated quantity, in {len(hits)} logged items across "
        f"{len(meal_ids)} meals on {len(days)} days, about {kcal} kcal (estimates). Examples: {examples}."
    )


# MARK: - HTTP


async def request(settings: ToolSettings, method: str, path: str, failed: str, **kwargs: Any) -> httpx.Response:
    """A meal request through the shared HealthSync client (`healthsync.request`)."""
    return await healthsync_request(settings, MEAL, method, path, failed, **kwargs)


def _item_text(item: dict[str, Any]) -> str:
    quantity = f" ({item['quantity']})" if item.get("quantity") else ""
    return f"{item['name']}{quantity} about {item['kcal']} kcal"
