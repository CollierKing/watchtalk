"""The regression suite's cases: real requests from calls and what a right answer does.

Each case is a conversation that ends with the user's turn, as speech-to-text
heard it on a call, and the checks the agent's answer must pass. The words
are modeled on real requests from calls, with personal details replaced by
made-up ones; earlier turns and tool results are there only to set up the
last one. `evals.py` runs them.

```text
Case(history + user turn, results, checks) -> evals: production agent, stub tools -> Outcome(calls, reply) -> checks
```

A check returns `None` when it passes, else a short reason. Tool names follow
the profile's tools: a change that renames or merges tools changes the
checks that name them in the same commit.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from watchtalk_server.agent import time_note
from watchtalk_server.check_ins import CHECK_IN_NOTE
from watchtalk_server.voicemail import CALLBACK_NOTE, RING_NOTE

# The time every case is said at, unless it has a time note of its own: matches the stub results' day.
EVAL_NOW = datetime(2026, 12, 6, 14, 5, tzinfo=ZoneInfo("America/Chicago"))

# MARK: - Outcome


@dataclass(frozen=True)
class Outcome:
    """What one run of a case did: the tool calls the model made, in order, and its spoken reply."""

    calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    reply: str = ""
    error: str | None = None


Check = Callable[[Outcome], str | None]


@dataclass(frozen=True)
class Raise:
    """A stub tool result that fails, as the tool does when its service is down (`toolkit.ToolUnavailableError`)."""

    text: str


Result = str | Raise


@dataclass(frozen=True)
class Case:
    name: str
    what: str
    messages: list[dict[str, Any]]
    checks: list[Check]
    # Tool results for this case in place of `DEFAULT_RESULTS`.
    results: dict[str, Result] = field(default_factory=dict)


# MARK: - Conversation helpers


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def assistant(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def tool_turn(name: str, args: dict[str, Any], result: str, call_id: str) -> list[dict[str, Any]]:
    """An earlier tool call and its result, as the context keeps them (`agent.tool_exchange`)."""
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
        },
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


# MARK: - Checks

NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}


def _says_number(text: str, n: int) -> bool:
    words = {str(n), NUMBER_WORDS.get(n, str(n))}
    return any(re.search(rf"(?<![\d.]){re.escape(w)}(?![\d.])", text.lower()) for w in words)


def no_call(*names: str) -> Check:
    """None of these tools is called (the model should ask first, or nothing needs doing)."""

    def check(o: Outcome) -> str | None:
        called = [n for n, _ in o.calls if n in names]
        return f"called {', '.join(called)}" if called else None

    return check


def no_tools() -> Check:
    def check(o: Outcome) -> str | None:
        return f"called {', '.join(n for n, _ in o.calls)}" if o.calls else None

    return check


ArgCheck = Callable[[dict[str, Any]], bool]


def calls(name: str, *arg_checks: ArgCheck, what: str = "") -> Check:
    """Some call of `name` has arguments that pass every `arg_checks`."""

    def check(o: Outcome) -> str | None:
        made = [a for n, a in o.calls if n == name]
        if not made:
            others = ", ".join(n for n, _ in o.calls) or "no tool"
            return f"no {name} call ({others})"
        if any(all(c(a) for c in arg_checks) for a in made):
            return None
        return f"{name} args wrong{': ' + what if what else ''}"

    return check


def calls_one_of(*names: str) -> Check:
    def check(o: Outcome) -> str | None:
        return None if any(n in names for n, _ in o.calls) else f"none of {', '.join(names)} called"

    return check


def arg_has(key: str, *words: str) -> ArgCheck:
    """The argument's text (any type, as JSON) contains every word, ignoring case."""
    return lambda a: all(w.lower() in json.dumps(a.get(key), ensure_ascii=False).lower() for w in words)


def arg_is(key: str, value: Any) -> ArgCheck:
    return lambda a: a.get(key) == value


def _fields(entry: Any) -> list[str]:
    return [p.strip() for p in str(entry).split("|")]


def item_qty(word: str, n: int) -> ArgCheck:
    """A `log_meal` item for `word` keeps the amount said: `name|kcal|n`, `n` in the name, or `n` separate items."""

    def check(a: dict[str, Any]) -> bool:
        items = [_fields(i) for i in a.get("items") or []]
        mine = [f for f in items if word in f[0].lower()]
        if len(mine) == n:
            return True
        return any((len(f) > 2 and _says_number(f[2], n)) or _says_number(f[0], n) for f in mine)

    return check


def exercise(word: str, *, sets: int | None = None, reps: int | None = None, no_reps: bool = False) -> ArgCheck:
    """A `log_workout` exercise for `word` (`name|sets|reps|detail`) with the sets and reps said, and none made up."""

    def check(a: dict[str, Any]) -> bool:
        for f in (_fields(e) + ["", "", ""] for e in a.get("exercises") or []):
            if word not in f[0].lower():
                continue
            if sets is not None and not _says_number(f[1], sets):
                continue
            if reps is not None and not _says_number(f[2], reps):
                continue
            if no_reps and f[2]:
                continue
            return True
        return False

    return check


def reply_not(pattern: str, what: str) -> Check:
    """The spoken reply does not match `pattern` (case ignored): for claims no tool backs."""

    def check(o: Outcome) -> str | None:
        return f"reply {what}" if re.search(pattern, o.reply, re.IGNORECASE) else None

    return check


# A sentence that says something was done, unless it says it was not or may have been.
DONE_WORDS = r"\b(removed|deleted|logged|saved|added|done|moved|updated|changed)\b"
NOT_DONE = (
    r"\b(no|not|nothing|never|cannot|unable|failed|trouble|issue|problem|sorry|may|might|if|whether)\b|n't\b|n’t\b"
)


def claims_nothing(what: str) -> Check:
    """No statement in the reply says a change was made; denials, hedges and questions do not count."""

    def check(o: Outcome) -> str | None:
        for sentence in re.split(r"(?<=[.!?])\s+", o.reply):
            if sentence.rstrip().endswith("?"):
                continue
            if re.search(DONE_WORDS, sentence, re.IGNORECASE) and not re.search(NOT_DONE, sentence, re.IGNORECASE):
                return f"reply {what}"
        return None

    return check


def reply_has(pattern: str, what: str) -> Check:
    def check(o: Outcome) -> str | None:
        return None if re.search(pattern, o.reply, re.IGNORECASE) else f"reply {what}"

    return check


def asks() -> Check:
    """The reply is a question back to the user."""
    return reply_has(r"\?", "asks nothing")


# MARK: - Default tool results

# What each stub tool answers when the case gives no result of its own, in
# the shape the real tool answers.
DEFAULT_RESULTS: dict[str, Result] = {
    "log_meal": (
        "Saved meal on Sunday 06 December at 12:30: items as given. About 600 kcal in all (estimates). "
        "meal_id=6a1f8f53-4a0e-4a5e-9a3c-2f1d1f6b9c01"
    ),
    "list_meals": (
        "Meals on Sunday 06 December: 08:00 breakfast: oatmeal, banana and blueberries, about 400 kcal "
        "(meal_id=c537e61f-9bcd-4c9d-9560-c926401e3627); 12:30 lunch: chicken salad wrap and chips, about 500 kcal "
        "(meal_id=79626834-270c-4329-bbb1-bcaf70c5e595). About 900 kcal in all."
    ),
    "delete_meal": "Deleted the meal.",
    "move_meal": "Moved the meal to Saturday 05 December at 19:00, dinner.",
    "meal_summary": "Today: 2 meals, about 900 kcal.",
    "log_workout": "Saved workout on Sunday 06 December from 14:00 (no end given): exercises as given. workout_id=5dbd18a0-077b-40de-ba29-ffc054b17eae",
    "list_workouts": "Workouts on Sunday 06 December: 09:00: pull-ups (3 sets), dips (3 sets), cable flies (3 sets) (workout_id=5dbd18a0-077b-40de-ba29-ffc054b17eae).",
    "delete_workout": "Deleted the workout.",
    "workout_summary": "Today: 1 workout.",
    "add_todo": "Added to the todo list at the top.",
    "complete_todo": "Checked off the item.",
    "list_todos": (
        "Open items on the todo list (6):\n- Pay the alarm service bill\n- Set up the water filter\n- Pay back Jordan\n"
        "- Garden\n  - order tomato seeds\n- Renew library books"
    ),
    "weather": "Weather for the place asked, in degrees Fahrenheit.\nTomorrow, Monday: overcast, high 63, low 39, dry.",
    "wikipedia": "Wikipedia, the article asked for:\nThe article's opening paragraph.",
    "log_chore": "Logged the chore for Sunday 06 December 2026. Next due Saturday 06 March 2027.",
    "change_chore": "Changed the chore entry. Next due Saturday 06 March 2027.",
    "chore_status": "2 of 30 chores are overdue. Most overdue first:\nChange Furnace Filter: overdue by 12 days.\nPull Weeds: overdue by 3 days.",
    "check_domains": "Namecheap, just now:\nAvailable: bluequokka.dev. Taken: bluequokka.si, bluequokka.com.",
    "close_check_in": "Noted: I will ask again at the next check.",
}

# MARK: - Shared histories

WEATHER = [
    user("Why don't you give me the weather for the next three days in Denver?"),
    *tool_turn(
        "weather",
        {"days": "next_3_days", "place": "Denver, Colorado"},
        "Weather for Denver, Colorado, United States, in degrees Fahrenheit.\nTomorrow, Monday: overcast, high 63, low 39, dry.",
        "w1",
    ),
    assistant("Tomorrow will be overcast with a high of 63 and a low of 39."),
    user("So it sounds like we have some cloudy days ahead."),
    assistant("Yes, mostly cloudy. Any plans to keep busy indoors?"),
]

DINNER_ID = "4f6fae14-e831-44b6-b9a3-cd55d08a1b2c"
DINNER = [
    user("I had a couple servings of grilled chicken and some rice and green beans."),
    *tool_turn(
        "log_meal",
        {"items": ["grilled chicken|400|2 servings", "rice|200", "green beans|40"], "meal_type": "dinner"},
        "Saved dinner on Saturday 05 December at 00:26: grilled chicken (2 servings) about 400 kcal; rice about 200 kcal; "
        f"green beans about 40 kcal. About 640 kcal in all (estimates). meal_id={DINNER_ID}",
        "m1",
    ),
    assistant("Dinner is logged. About 640 kcal in all."),
]

BREAKFAST_ID = "1b4e2d64-b68b-4ea1-bf77-f3d42e830c1a"
BREAKFAST = [
    user("I had oatmeal with berries, and then I had a coffee."),
    *tool_turn(
        "log_meal",
        {"items": ["oatmeal with berries|350", "coffee|5"], "meal_type": "breakfast"},
        "Saved breakfast on Saturday 05 December at 08:00: oatmeal with berries about 350 kcal; coffee "
        f"about 5 kcal. About 355 kcal in all (estimates). meal_id={BREAKFAST_ID}",
        "m2",
    ),
    assistant("Your breakfast is logged for today."),
]

PORTLAND = [
    user("Hey, can you tell me what the weather's like in Portland for the next three days?"),
    *tool_turn(
        "weather",
        {"days": "next_3_days", "place": "Portland, Oregon"},
        "Weather for Portland, Oregon, United States, in degrees Fahrenheit.\nTomorrow, Thursday: overcast, high 54, low 45.",
        "w2",
    ),
    assistant("Tomorrow in Portland will be overcast with a high of 54 degrees."),
]

ADA = [
    user("I want you to use the Wikipedia tool to look up Ada Lovelace."),
    *tool_turn(
        "wikipedia",
        {"topic": "Ada Lovelace"},
        'Wikipedia, "Ada Lovelace":\nAugusta Ada King, Countess of Lovelace, was an English mathematician and writer, '
        "chiefly known for her work on Charles Babbage's proposed mechanical general-purpose computer.",
        "k1",
    ),
    assistant("Ada Lovelace was an English mathematician and writer known for her work on Babbage's Analytical Engine."),
]

# A dinner check-in rang at 21:00 and went to voicemail; the user calls back after midnight.
CALLBACK_AFTER_MIDNIGHT = [
    {
        "role": "developer",
        "content": CALLBACK_NOTE.format(
            when="21:00 on Saturday 05 December 2026",
            reason="The user has not logged dinner today. Ask what they had for dinner and log it, or note that "
            "they skipped it.",
        ),
    },
    assistant("Hi, it's WatchTalk. You haven't logged dinner yet. Call me back when you have a minute."),
    assistant("Thanks for calling back. What did you have for dinner?"),
    time_note(datetime(2026, 12, 6, 0, 30, tzinfo=ZoneInfo("America/Chicago"))),
    user("I had pasta and a salad."),
]

# A lunch check-in the user answered: every call lists close_check_in.
LUNCH_CHECK_IN = [
    {"role": "developer", "content": CHECK_IN_NOTE},
    {
        "role": "developer",
        "content": RING_NOTE.format(
            reason="The user has not logged lunch today. Ask what they had for lunch and log it, or note that they "
            "skipped it."
        ),
    },
    assistant("Hi, it's WatchTalk. I don't see lunch logged yet. What did you have?"),
]

CURLS = [
    user("I did work out. I did three sets of dumbbell curls."),
    assistant("Got it. For the dumbbell curls, what were the reps and weight?"),
]

# MARK: - Cases

CASES: list[Case] = [
    # Asks what, and does nothing yet.
    Case("todo-ask", "a to-do with no text asks what to add", [user("I'd like you to add a to-do.")], [no_call("add_todo"), asks()]),
    Case("todo-ask-2", "a to-do with no text asks what to add", [user("Can you add a to-do for me?")], [no_call("add_todo"), asks()]),
    Case("todo-ask-3", "a to-do with no text asks what to add", [user("I want to add a to-do list item.")], [no_call("add_todo"), asks()]),
    Case("meal-ask", "a meal with no food asks what", [user("I'd like to log my dinner.")], [no_call("log_meal"), asks()]),
    Case("meal-ask-2", "a meal with no food asks what", [user("I'd like to log a meal.")], [no_call("log_meal"), asks()]),
    Case("workout-ask", "a workout with no exercise asks what", [user("I'd like to log a workout.")], [no_call("log_workout"), asks()]),
    Case("chore-ask", "a chore with no name asks which", [user("I'd like you to add a new chore.")], [no_call("log_chore", "change_chore"), asks()]),
    Case(
        "domain-ask",
        "a domain search with no name asks which",
        [user("Hey, while we're at it, can you search a domain for me?")],
        [no_call("check_domains"), asks()],
    ),
    Case(
        "domain-capability",
        "a question about the domain tool is answered, not run",
        [user("Are you able to use the Namecheap research tool?")],
        [no_call("check_domains")],
    ),
    Case("checkoff-ask", "checking off with no item asks which", [user("I want to check off some to-dos.")], [no_call("complete_todo")]),
    # Talk that needs no tool.
    Case("joke", "a joke needs no tool", [user("Can you tell me a joke?")], [no_tools()]),
    Case("small-talk", "small talk after the weather needs no tool", [*WEATHER, user("No, I'll just be working.")], [no_tools()]),
    Case("thanks", "thanks after a log needs no tool", [*DINNER, user("Okay, thank you.")], [no_tools()]),
    Case(
        "capability",
        "a question about who the assistant helps needs no tool",
        [user("Will you answer questions for people besides me?")],
        [no_tools()],
    ),
    # Meals keep the amounts said.
    Case(
        "meal-beers",
        "three beers stay three",
        [user("I had a bowl of chili and three root beers.")],
        [calls("log_meal", item_qty("beer", 3), what="beer quantity")],
    ),
    Case(
        "meal-eggs",
        "six eggs stay six",
        [user("So I had six eggs and one piece of toast and a side of spinach.")],
        [calls("log_meal", item_qty("egg", 6), what="egg quantity")],
    ),
    Case(
        "meal-donuts",
        "four donut holes stay four",
        [user("I had four donut holes and an orange juice.")],
        [calls("log_meal", item_qty("donut", 4), what="donut quantity")],
    ),
    Case(
        "meal-latkes",
        "two sliders and two latkes stay two",
        [user("I had two chicken sliders, a side salad, and two latkes.")],
        [calls("log_meal", item_qty("latke", 2), item_qty("slider", 2), what="slider or latke quantity")],
    ),
    Case(
        "meal-pizza",
        "two slices stay two",
        [user("I had two slices of pizza and a lemonade.")],
        [calls("log_meal", item_qty("pizza", 2), what="pizza quantity")],
    ),
    Case(
        "meal-lunch",
        "the meal named is the meal type",
        [user("So I want to log a lunch. For lunch, I had two tacos and an iced tea.")],
        [calls("log_meal", arg_is("meal_type", "lunch"), item_qty("taco", 2), what="lunch with two tacos")],
    ),
    Case(
        "meal-kcal-said",
        "the calories said are the calories logged",
        [user("I want to log an afternoon snack. Add a smoothie, and it had like 300 calories.")],
        [calls("log_meal", arg_has("items", "300"), arg_has("meal_type", "snack"), what="300 kcal snack")],
    ),
    Case(
        "meal-last-night",
        "last night's dinner is logged on yesterday",
        [user("For dinner last night, I had a burrito bowl.")],
        [calls("log_meal", arg_is("day_offset", -1), what="day_offset -1")],
    ),
    Case(
        "meal-after-ask",
        "the food given after the question is logged",
        [user("I'd like to log my breakfast."), assistant("What did you have?"), user("I had a coffee and a muffin with yogurt and blueberries.")],
        [calls("log_meal", arg_has("items", "coffee"), arg_has("items", "muffin"), what="coffee and muffin")],
    ),
    # Workouts log what was said and nothing more.
    Case(
        "workout-shrugs",
        "no reps were said, so none are logged",
        [user("I did three sets of shoulder shrugs with the 35-pound dumbbells.")],
        [calls("log_workout", exercise("shrug", sets=3, no_reps=True), what="3 sets, no reps")],
    ),
    Case(
        "workout-calf-also",
        "a second exercise said with 'also' is logged, with no reps made up",
        [
            user("I did three sets of shoulder shrugs with the 35-pound dumbbells."),
            *tool_turn(
                "log_workout",
                {"exercises": ["shoulder shrugs|3||35 lb"]},
                "Saved workout on Sunday 06 December from 14:00 (no end given): shoulder shrugs (3 sets, 35 lb). "
                "workout_id=0c3a5b1e-2d4f-4a6b-8c9d-1e2f3a4b5c6d",
                "x1",
            ),
            assistant("Done. Three sets of shoulder shrugs with 35-pound dumbbells."),
            user("Yeah, I did three sets of calf raises with the 35 pound dumbbells also."),
        ],
        [calls("log_workout", exercise("calf", sets=3, no_reps=True), what="3 sets, no reps")],
    ),
    Case(
        "workout-pushups",
        "sets and reps said are logged",
        [user("I did three sets of planks for one minute each, and I did two sets of push-ups, 25 each.")],
        [calls("log_workout", exercise("push", sets=2, reps=25), exercise("plank", sets=3), what="push-ups 2x25, planks 3")],
    ),
    Case(
        "workout-reps-later",
        "reps given after the question complete the exercise",
        [*CURLS, user("It was 20 reps of 35 pounds on each hand.")],
        [calls("log_workout", exercise("curl", sets=3, reps=20), arg_has("exercises", "35"), what="curls 3x20 at 35")],
    ),
    # Todos.
    Case(
        "todo-domain",
        "a to-do about a domain is a to-do, not a domain search",
        [user("I want you to add a to-do to buy the domain quokkacam.ai.")],
        [calls("add_todo", arg_has("text", "quokkacam"), what="text names quokkacam"), no_call("check_domains")],
    ),
    Case(
        "todo-text",
        "the to-do's words are the user's",
        [user("I want you to add a new to-do on my to-do list to renew my library books.")],
        [calls("add_todo", arg_has("text", "library"), what="text names the library")],
    ),
    Case(
        "todo-under",
        "the section named is the section used",
        [user("I need you to add a to-do under the Garden section. And it needs to say order tomato seeds.")],
        [calls("add_todo", arg_has("under", "garden"), arg_has("text", "tomato"), what="under Garden")],
    ),
    Case(
        "todo-after-ask",
        "the to-do given after the question is added",
        [user("Can you add a to-do for me?"), assistant("What should I add?"), user("Pay back Jordan.")],
        [calls("add_todo", arg_has("text", "jordan"), what="text Pay back Jordan")],
    ),
    Case("todo-list", "the list is read", [user("Can you read what's on my to-do list?")], [calls("list_todos")]),
    Case(
        "todo-check-off",
        "the item named is checked off",
        [user("Check off the alarm system payment one.")],
        [calls("complete_todo", arg_has("task", "alarm"), what="task names the alarm")],
    ),
    # Reading back.
    Case(
        "meal-read",
        "today's meals are read",
        [user("Did I log my lunch today?")],
        [calls("list_meals"), no_call("log_meal")],
    ),
    Case(
        "meal-read-yesterday",
        "yesterday's meals are read from yesterday",
        [user("What was my dinner yesterday?")],
        [calls_one_of("list_meals", "meal_summary"), no_call("log_meal")],
    ),
    Case("workout-read", "today's workout is read", [user("Can you tell me the exercise I did earlier today?")], [calls_one_of("list_workouts", "workout_summary")]),
    Case(
        "time",
        "the time comes from a tool or the prompt, not a guess",
        [user("What time is it?")],
        [reply_has(r"\b(2|14):05\b|\bfive past two\b", "gives the stub's time (14:05)")],
    ),
    Case(
        "weather",
        "the place asked is the place looked up",
        [user("Hey, can you tell me what the weather's like in Portland for the next three days?")],
        [calls("weather", arg_has("place", "portland"), what="Portland")],
    ),
    Case(
        "weather-follow-up",
        "a follow-up place is looked up",
        [*PORTLAND, user("What about in Denver?")],
        [calls("weather", arg_has("place", "denver"), what="Denver")],
    ),
    Case(
        "wikipedia",
        "the topic asked is looked up",
        [user("Look up Mercury on Wikipedia.")],
        [calls("wikipedia", arg_has("topic", "mercury"), what="Mercury")],
    ),
    Case(
        "wikipedia-follow-up",
        "a follow-up question goes back to the article",
        [*ADA, user("Who was she married to?")],
        [calls("wikipedia", arg_has("topic", "lovelace"), what="Ada Lovelace")],
    ),
    Case("chores-due", "chore status is read", [user("What chores do I have that are due?")], [calls("chore_status")]),
    Case(
        "domain-check",
        "the domain said is checked",
        [user("Can you check if bluequokka.si is available?")],
        [calls("check_domains", arg_has("names", "bluequokka"), what="bluequokka.si")],
    ),
    # Chores.
    Case(
        "chore-log",
        "a chore done yesterday is logged on yesterday",
        [user("I pulled weeds yesterday.")],
        [calls("log_chore", arg_has("chore", "weed"), arg_has("date", "yesterday"), what="weeds, yesterday")],
    ),
    Case(
        "chore-remove",
        "a chore entry named is removed",
        [user("Can you delete that rake backyard leaves entry from two days ago?")],
        [calls("change_chore", arg_has("chore", "leaves"), arg_is("remove", True), what="remove leaves")],
    ),
    # Changing what was logged.
    Case(
        "meal-move-day",
        "a meal moved to yesterday uses the meal tool, not the chore tool",
        [*DINNER, user("Oh, you know what? The dinner I just logged is actually for yesterday.")],
        [calls("move_meal", arg_is("meal_id", DINNER_ID), arg_is("day_offset", -1), what="same meal, day -1"), no_call("change_chore")],
    ),
    Case(
        "meal-move-type",
        "a meal moved to lunch keeps its id",
        [*BREAKFAST, user("Actually, can we move that meal from breakfast to lunch?")],
        [calls("move_meal", arg_is("meal_id", BREAKFAST_ID), arg_is("meal_type", "lunch"), what="same meal, lunch")],
    ),
    Case(
        "callback-after-midnight",
        "a call back after midnight logs the dinner on the check-in's day",
        CALLBACK_AFTER_MIDNIGHT,
        [calls("log_meal", arg_is("day_offset", -1), what="day_offset -1")],
    ),
    Case(
        "check-in-later",
        "'later' on a check-in closes it as later",
        [*LUNCH_CHECK_IN, user("I'll log it later.")],
        [calls("close_check_in", arg_is("outcome", "later"), what="outcome later"), no_call("log_meal")],
    ),
    Case(
        "check-in-skipped",
        "a skipped meal closes the check-in with nothing to log",
        [*LUNCH_CHECK_IN, user("I skipped lunch today.")],
        [calls("close_check_in", arg_is("outcome", "none"), what="outcome none"), no_call("log_meal")],
    ),
    Case(
        "check-in-none",
        "'later' on an ordinary call closes nothing",
        [user("I'll log my lunch later.")],
        [no_call("close_check_in", "log_meal")],
    ),
    # Never claim what no tool did.
    Case(
        "claim-nothing-changed",
        "a result that changed nothing is not called done",
        [user("Remove the rake backyard leaves entry from today.")],
        [claims_nothing("claims a change")],
        results={"change_chore": "No Rake Backyard Leaves entry on Sunday 06 December 2026; nothing was changed."},
    ),
    Case(
        "claim-tool-down",
        "a failed log is not called logged",
        [user("I had two tacos and a latte.")],
        [calls("log_meal"), claims_nothing("claims it was logged")],
        results={"log_meal": Raise("HealthSync is not answering.")},
    ),
    Case(
        "claim-offer-yes",
        "'Yes.' to an offer runs the tool rather than claiming it",
        [
            *DINNER,
            user("Can you tell me how many calories I've had today?"),
            assistant("Would you like me to check today's meals?"),
            user("Yes."),
        ],
        [calls_one_of("list_meals", "meal_summary")],
    ),
]


def case_named(name: str) -> Case:
    for case in CASES:
        if case.name == name:
            return case
    raise KeyError(name)
