"""Tools the agent can call (SPEC section 8.5).

Each tool registers under its name in `TOOLS`; a profile enables tools by
listing their names (`[llm] tools`). Tools are async so that barge-in, which
cancels the agent's run, also cancels a tool still running. A tool's
arguments and results never reach the logs (section 8.4).

A tool's arguments are its structured input: give it a Pydantic
`args_schema` when they have more shape than a string or two. Tools that
need the model's judgement on data they read use `toolkit.structured`, and
reject arguments that do not fit with `toolkit.ToolInputError`.
"""

from collections.abc import Callable

from langchain.tools import BaseTool

from watchtalk_server.chores import HINTS as CHORE_HINTS
from watchtalk_server.chores import READ_ONLY as CHORE_READ_ONLY
from watchtalk_server.chores import REPLY_HINTS as CHORE_REPLY_HINTS
from watchtalk_server.chores import TOOLS as CHORE_TOOLS
from watchtalk_server.domains import HINTS as DOMAIN_HINTS
from watchtalk_server.domains import READ_ONLY as DOMAIN_READ_ONLY
from watchtalk_server.domains import REPLY_HINTS as DOMAIN_REPLY_HINTS
from watchtalk_server.domains import TOOLS as DOMAIN_TOOLS
from watchtalk_server.eluvix import CUES as ELUVIX_CUES
from watchtalk_server.eluvix import HINTS as ELUVIX_HINTS
from watchtalk_server.eluvix import READ_ONLY as ELUVIX_READ_ONLY
from watchtalk_server.eluvix import REPLY_HINTS as ELUVIX_REPLY_HINTS
from watchtalk_server.eluvix import TOOLS as ELUVIX_TOOLS
from watchtalk_server.meals import HINTS as MEAL_HINTS
from watchtalk_server.meals import delete_meal, list_meals, log_meal, meal_summary, move_meal
from watchtalk_server.todos import HINTS as TODO_HINTS
from watchtalk_server.todos import TOOLS as TODO_TOOLS
from watchtalk_server.weather import HINTS as WEATHER_HINTS
from watchtalk_server.weather import READ_ONLY as WEATHER_READ_ONLY
from watchtalk_server.weather import REPLY_HINTS as WEATHER_REPLY_HINTS
from watchtalk_server.weather import TOOLS as WEATHER_TOOLS
from watchtalk_server.wikipedia import HINTS as WIKIPEDIA_HINTS
from watchtalk_server.wikipedia import READ_ONLY as WIKIPEDIA_READ_ONLY
from watchtalk_server.wikipedia import REPLY_HINTS as WIKIPEDIA_REPLY_HINTS
from watchtalk_server.wikipedia import TOOLS as WIKIPEDIA_TOOLS
from watchtalk_server.workouts import HINTS as WORKOUT_HINTS
from watchtalk_server.workouts import READ_ONLY as WORKOUT_READ_ONLY
from watchtalk_server.workouts import TOOLS as WORKOUT_TOOLS

# MARK: - Registry

# Every tool takes at least one argument: with none, qwen3.6 on Ollama writes
# tool calls that Ollama cannot parse.

TOOLS: dict[str, BaseTool] = {
    t.name: t
    for t in (
        log_meal, list_meals, delete_meal, move_meal, meal_summary, *WORKOUT_TOOLS, *TODO_TOOLS, *WEATHER_TOOLS,
        *WIKIPEDIA_TOOLS, *CHORE_TOOLS, *DOMAIN_TOOLS, *ELUVIX_TOOLS,
    )  # fmt: skip
}

# One line per tool for the system prompt, added only when the tool is enabled.
# The time comes from the note before each user turn (`agent.TOOL_INSTRUCTION`);
# the `current_time` tool is gone.
HINTS: dict[str, str] = {
    **MEAL_HINTS,
    **WORKOUT_HINTS,
    **TODO_HINTS,
    **WEATHER_HINTS,
    **WIKIPEDIA_HINTS,
    **CHORE_HINTS,
    **DOMAIN_HINTS,
    **ELUVIX_HINTS,
}


# What the caller hears when a tool turn is slow to answer (# `agent.ToolCue`): one or two words, so the answer waits little behind it.
# A tool not listed gets `agent.DEFAULT_TOOL_CUE`.
WORKING_CUE = "On it."
CHECKING_CUE = "Checking."
CUES: dict[str, str] = {
    "log_meal": WORKING_CUE,
    "delete_meal": WORKING_CUE,
    "move_meal": WORKING_CUE,
    "log_workout": WORKING_CUE,
    "delete_workout": WORKING_CUE,
    "add_todo": WORKING_CUE,
    "complete_todo": WORKING_CUE,
    "list_meals": CHECKING_CUE,
    "meal_summary": CHECKING_CUE,
    "list_workouts": CHECKING_CUE,
    "workout_summary": CHECKING_CUE,
    "list_todos": CHECKING_CUE,
    "weather": CHECKING_CUE,
    "wikipedia": CHECKING_CUE,
    "log_chore": WORKING_CUE,
    "change_chore": WORKING_CUE,
    "chore_status": CHECKING_CUE,
    "check_domains": CHECKING_CUE,
    **ELUVIX_CUES,
}


# Ends a successful result of these tools in place of `agent.OPENING_HINT`:
# a fixed hint, or one chosen from the result (`agent.ReplyHint`).
REPLY_HINTS: dict[str, str | Callable[[str], str]] = {
    **WEATHER_REPLY_HINTS,
    **WIKIPEDIA_REPLY_HINTS,
    **CHORE_REPLY_HINTS,
    **DOMAIN_REPLY_HINTS,
    **ELUVIX_REPLY_HINTS,
}


# Tools that change nothing, so a failed call can safely run again
# (`agent.TOOL_RETRIES`). A tool that writes stays out, so nothing is saved twice.
READ_ONLY: set[str] = {
    "list_meals", "meal_summary", "list_todos", *WORKOUT_READ_ONLY, *WEATHER_READ_ONLY,
    *WIKIPEDIA_READ_ONLY, *CHORE_READ_ONLY, *DOMAIN_READ_ONLY, *ELUVIX_READ_ONLY,
}  # fmt: skip


def tools_named(names: list[str]) -> list[BaseTool]:
    """The registered tools for `names`, in order. Names are checked when the profile loads."""
    return [TOOLS[name] for name in names]


def hints_for(tools: list[BaseTool]) -> list[str]:
    return [HINTS[t.name] for t in tools if t.name in HINTS]
