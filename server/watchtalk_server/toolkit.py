"""What tools build on: input errors the model can fix, and structured model calls (SPEC section 8.5).

A tool's arguments are its structured input: a Pydantic schema the agent
fills, which LangChain checks before the tool runs. When a tool needs the
model to decide something from data it read (for example which section of a
file a new line belongs in), it calls `structured` with a schema built from
that data, so the answer can only be one of the real choices.

```text
agent --args (schema)--> tool --structured(model, Schema)--> ToolStrategy, retried until valid
  ^                        |
  +--- ToolInputError text: the model fixes the call and tries again
```
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ModelRetryMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

from watchtalk_server.tool_settings import ToolSettings

# MARK: - Constants

# Model calls one `structured` answer may take: the first answer and up to two
# corrections after an invalid one.
STRUCTURED_MAX_CALLS = 3
# A failed model call (for example Ollama unreachable for a moment) is tried
# again once after a short wait; a voice turn cannot wait long.
MODEL_RETRIES = 1
MODEL_RETRY_DELAY_SECONDS = 0.25

Schema = TypeVar("Schema", bound=BaseModel)

# MARK: - Errors


class ToolInputError(Exception):
    """Valid arguments that do not fit, said so the model can fix the call.

    Unlike other tool failures, whose text is replaced with the error type,
    this message reaches the model, so it should say what to do instead (for
    example the section names that exist). It is never logged.
    """


class ToolUnavailableError(Exception):
    """A service the tool needs is not set up or not answering, said so the model can tell the caller.

    Its message reaches the model, like `ToolInputError`, but the model
    cannot fix it by changing the call, so it is never retried. It is never
    logged.
    """


class StructuredOutputError(Exception):
    """The model gave no valid answer within `STRUCTURED_MAX_CALLS` calls."""


# MARK: - Context


def _no_trace_link() -> str | None:
    return None


@dataclass(frozen=True)
class AgentContext:
    """Given to every tool through LangChain's `ToolRuntime.context`.

    `trace_link()` is a link to the current turn's MLflow trace (section 8.6),
    for a tool to save next to what it writes, or `None` when tracing is off.
    The trace reaches MLflow just after the turn ends. `settings` is the
    call's snapshot of the settings page (section 8.7). `memory` is the
    call's own scratch space, keyed by tool: it lives in memory only and
    goes when the call ends (the Wikipedia tool keeps articles there).
    `check_in` is the scheduled check-in a call is about (`check_ins.CheckInCall`), or `None`; only then does the agent have `close_check_in`.
    `logged(rule)` closes it when a tool saved what it asks for.
    """

    model: BaseChatModel
    trace_link: Callable[[], str | None] = field(default=_no_trace_link)
    settings: ToolSettings = field(default_factory=ToolSettings)
    memory: dict[str, Any] = field(default_factory=dict)
    check_in: Any = None

    async def logged(self, kind: str) -> str:
        """Closes the call's check-in as logged when it asks for `kind` ("meals", "workouts", "chores").

        Saving the data settles the check-in, whether or not the model goes on to call `close_check_in`.
        Text for the tool's result.
        """
        from watchtalk_server.check_ins import LOGGED_BY

        if self.check_in is None or self.check_in.condition != LOGGED_BY.get(kind):
            return ""
        await asyncio.to_thread(self.check_in.close, "logged")
        return " The check-in is closed."


# MARK: - Structured calls


async def structured(model: BaseChatModel, schema: type[Schema], instructions: str, text: str) -> Schema:
    """Asks the model for one answer matching `schema`, retrying until it is valid.

    The model answers through a tool call (`ToolStrategy`); an answer that
    fails validation goes back to the model with the error, up to
    `STRUCTURED_MAX_CALLS` model calls in all.
    """
    agent = create_agent(
        model,
        tools=[],
        system_prompt=instructions,
        response_format=ToolStrategy(schema, handle_errors=True),
        middleware=[
            model_retry(),
            ModelCallLimitMiddleware(run_limit=STRUCTURED_MAX_CALLS, exit_behavior="end"),
        ],
    )
    result = await agent.ainvoke({"messages": [HumanMessage(text)]})
    answer = result.get("structured_response")
    if not isinstance(answer, schema):
        raise StructuredOutputError(f"No valid {schema.__name__} after {STRUCTURED_MAX_CALLS} model calls")
    return answer


def model_retry(retry_on=None) -> ModelRetryMiddleware:
    """Tries a failed model call again once; after that the failure ends the run."""
    kwargs = {"retry_on": retry_on} if retry_on else {}
    return ModelRetryMiddleware(
        max_retries=MODEL_RETRIES,
        on_failure="error",
        initial_delay=MODEL_RETRY_DELAY_SECONDS,
        jitter=False,
        **kwargs,
    )


# MARK: - Tool schemas the model reads

# JSON Schema keys the model gets nothing from: LangChain still checks every
# argument against the full Pydantic schema before a tool runs, so a limit
# the model ignores comes back as an error it can fix. Leaving them out, and
# writing an optional field as its own type instead of "anyOf: [type, null]",
# cut the first model call's prompt from about 5,370 to 4,570 tokens.
# Defaults stay: without them the suite fell from 99.3% to 97.4%.
UNREAD_SCHEMA_KEYS = frozenset({"pattern", "maxLength", "minLength", "maxItems", "minItems", "maximum", "minimum"})


def slim_schema(value: Any) -> Any:
    """A tool's JSON schema without the keys in `UNREAD_SCHEMA_KEYS`, and with `anyOf: [X, null]` written as X."""
    if isinstance(value, list):
        return [slim_schema(v) for v in value]
    if not isinstance(value, dict):
        return value
    options = value.get("anyOf")
    if isinstance(options, list) and len(options) == 2 and {"type": "null"} in options:
        inner = next(o for o in options if o != {"type": "null"})
        value = {**{k: v for k, v in value.items() if k != "anyOf"}, **inner}
    return {k: slim_schema(v) for k, v in value.items() if k not in UNREAD_SCHEMA_KEYS}


def model_tool(tool: Any) -> dict[str, Any]:
    """`tool` as the model is shown it: its OpenAI definition with a slim parameter schema."""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    definition = convert_to_openai_tool(tool)
    function = definition["function"]
    if "parameters" in function:
        function = {**function, "parameters": slim_schema(function["parameters"])}
    return {**definition, "function": function}


def slim_tools_model(chat_class: type) -> type:
    """A subclass of `chat_class` whose `bind_tools` shows the model slim tool schemas (`model_tool`)."""

    def bind_tools(self, tools, **kwargs):
        return chat_class.bind_tools(self, [model_tool(t) for t in tools], **kwargs)

    return type(f"Slim{chat_class.__name__}", (chat_class,), {"bind_tools": bind_tools, "__module__": __name__})
