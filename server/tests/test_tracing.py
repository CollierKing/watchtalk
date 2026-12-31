"""Opt-in MLflow traces of agent turns (SPEC section 8.6): no MLflow server, no Ollama.

Traces are captured where MLflow's exporter would send them to the server.
"""

import asyncio
import subprocess
import sys
import time

import pytest
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, HumanMessage

from watchtalk_server.agent import OPENING_HINT
from watchtalk_server.config import DEFAULT_MLFLOW_EXPERIMENT, ConfigError, load_settings
from watchtalk_server.toolkit import AgentContext
from watchtalk_server.tracing import (
    NO_TRACES,
    OUTCOME_KEY,
    PROFILE_KEY,
    RETRY_INTERVAL_SECONDS,
    SESSION_KEY,
    TURN_KEY,
    Tracer,
    configure_client_env,
)

from .test_agent import NO_ANSWER_LINE, FailingModel, ScriptedModel, call, lookup, service, slow, turn, user, said
from .test_config import TOKEN

# Nothing listens here, so a connection attempt fails at once.
CLOSED_URI = "http://127.0.0.1:9"

# MARK: - Fixtures


@pytest.fixture
def captured(monkeypatch):
    """A ready tracer whose traces land in the returned list instead of an MLflow server."""
    configure_client_env()
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    import mlflow
    import mlflow.tracking.fluent as fluent
    from mlflow.tracing.export.mlflow_v3 import MlflowV3SpanExporter

    traces = []
    mlflow.set_tracking_uri(CLOSED_URI)
    # What a successful `set_experiment` leaves behind, without a server.
    monkeypatch.setattr(fluent, "_active_experiment_id", "7")
    # MLflow 3.18's exporter hands each finished trace to `_log_trace`.
    monkeypatch.setattr(MlflowV3SpanExporter, "_log_trace", lambda self, trace, **kw: traces.append(trace))
    mlflow.langchain.autolog()
    tracer = Tracer(CLOSED_URI, ui_url="http://ui.test:5050")
    tracer.ready, tracer.experiment_id = True, "7"
    yield tracer, traces
    mlflow.langchain.autolog(disable=True)


def traced_service(tracer, replies, **kwargs):
    return service(replies, traces=tracer.session("session-1", "local"), **kwargs)


def spans(trace) -> list[str]:
    return [s.name for s in trace.data.spans]


def root(trace):
    return next(s for s in trace.data.spans if s.parent_id is None)


# MARK: - Settings


def settings_env(**extra) -> dict[str, str]:
    return {"WATCHTALK_PROFILE": "fake", "WATCHTALK_TOKENS": TOKEN, **extra}


def test_tracing_is_off_by_default():
    settings = load_settings(settings_env())
    assert settings.mlflow_tracking_uri is None and settings.mlflow_ui_url is None
    assert settings.mlflow_experiment == DEFAULT_MLFLOW_EXPERIMENT


def test_tracing_settings_load():
    settings = load_settings(
        settings_env(
            WATCHTALK_MLFLOW_TRACKING_URI="http://127.0.0.1:5050/",
            WATCHTALK_MLFLOW_EXPERIMENT="calls",
            WATCHTALK_MLFLOW_UI_URL="http://mac.tailnet:5050",
        )
    )
    assert settings.mlflow_tracking_uri == "http://127.0.0.1:5050"
    assert settings.mlflow_experiment == "calls" and settings.mlflow_ui_url == "http://mac.tailnet:5050"


@pytest.mark.parametrize("key", ["WATCHTALK_MLFLOW_TRACKING_URI", "WATCHTALK_MLFLOW_UI_URL"])
def test_tracing_urls_must_be_http(key):
    with pytest.raises(ConfigError, match=key):
        load_settings(settings_env(**{key: "file:///tmp/mlruns"}))


# MARK: - Tracer


def test_tracing_off_never_imports_mlflow():
    code = (
        "import sys\n"
        "from watchtalk_server.tracing import Tracer\n"
        "import watchtalk_server.app, watchtalk_server.agent\n"
        "assert Tracer(None).connect() is False\n"
        "assert not any(m.split('.')[0] == 'mlflow' for m in sys.modules), 'mlflow imported'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True)


def test_client_env_switches_telemetry_off_and_keeps_owner_overrides():
    env = {"MLFLOW_DISABLE_TELEMETRY": "false", "MLFLOW_HTTP_REQUEST_TIMEOUT": "10"}
    configure_client_env(env)
    assert env["MLFLOW_DISABLE_TELEMETRY"] == "true" and env["DO_NOT_TRACK"] == "true"
    assert env["MLFLOW_HTTP_REQUEST_MAX_RETRIES"] == "0" and env["MLFLOW_HTTP_REQUEST_TIMEOUT"] == "10"


def test_unreachable_server_leaves_tracing_off_without_waiting(monkeypatch):
    monkeypatch.setenv("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "0")
    tracer = Tracer(CLOSED_URI)
    started = time.monotonic()
    assert tracer.connect() is False
    assert not tracer.ready and time.monotonic() - started < 10
    with tracer.session("s", "local").turn() as span:
        span.outcome("answered")  # A no-op span: nothing to fail.


async def test_session_start_retries_a_down_server_at_most_once_per_interval(monkeypatch):
    now = [1000.0]
    tracer = Tracer(CLOSED_URI, clock=lambda: now[0])
    attempts = []

    def connect():
        attempts.append(now[0])
        tracer._last_attempt = now[0]
        return False

    monkeypatch.setattr(tracer, "connect", connect)
    tracer._last_attempt = now[0]  # The attempt at startup.
    tracer.connect_soon()
    now[0] += RETRY_INTERVAL_SECONDS
    tracer.connect_soon()
    await tracer._connecting
    tracer.connect_soon()
    assert attempts == [1000.0 + RETRY_INTERVAL_SECONDS]


# MARK: - Traced turns


async def test_tool_turn_is_one_trace_with_session_metadata(captured):
    tracer, traces = captured
    replies = [call("lookup"), AIMessage(content="It is forty-two.")]
    spoken, _ = await turn(traced_service(tracer, replies, tools=[lookup]), user("What is it?"))
    assert spoken == "It is forty-two." and len(traces) == 1
    trace = traces[0]
    meta = trace.info.trace_metadata
    assert (meta[SESSION_KEY], meta[PROFILE_KEY], meta[TURN_KEY]) == ("session-1", "local", "1")
    assert spans(trace)[0] == "turn" and "lookup" in spans(trace)
    assert sum(name == "ScriptedModel" for name in spans(trace)) == 2
    top = root(trace)
    assert top.inputs == {"user": "What is it?"} and top.outputs == {"spoken": "It is forty-two."}
    assert top.attributes[OUTCOME_KEY] == "answered" and trace.info.state == "OK"


async def test_turns_count_up_within_a_session(captured):
    tracer, traces = captured
    svc = traced_service(tracer, [AIMessage(content="One."), AIMessage(content="Two.")])
    await turn(svc, user("First"))
    await turn(svc, user("Second"))
    assert [t.info.trace_metadata[TURN_KEY] for t in traces] == ["1", "2"]


async def test_failed_turn_marks_the_trace_failed(captured):
    tracer, traces = captured
    spoken, _ = await turn(traced_service(tracer, [], model_class=FailingModel), user("Hi"))
    assert spoken == NO_ANSWER_LINE
    assert root(traces[0]).attributes[OUTCOME_KEY] == "error:RuntimeError" and traces[0].info.state == "ERROR"


async def test_turn_without_an_answer_says_so_in_the_trace(captured):
    tracer, traces = captured
    replies = [call("lookup", id=f"call_{i}") for i in range(3)]
    await turn(traced_service(tracer, replies, tools=[lookup], max_calls=2), user("Loop"))
    top = root(traces[0])
    assert top.attributes[OUTCOME_KEY] == "no_answer" and top.outputs == {"spoken": NO_ANSWER_LINE}


async def test_barge_in_marks_the_turn_interrupted(captured):
    # Pipecat cancels the LLM stage's task on an interruption. MLflow alone
    # would record the cancelled turn as OK.
    tracer, traces = captured
    svc = traced_service(tracer, [call("slow"), AIMessage(content="late")], tools=[slow])

    async def run():
        with svc._traces.turn():
            await svc._agent.ainvoke({"messages": [HumanMessage("Go")]})

    task = asyncio.create_task(run())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert root(traces[0]).attributes[OUTCOME_KEY] == "interrupted" and traces[0].info.state == "ERROR"


class BlockingModel(ScriptedModel):
    """A model call that never answers, like Ollama still writing when the user talks over it."""

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        await asyncio.sleep(30)
        yield  # pragma: no cover


async def cancelled_turn(svc):
    """Runs a turn the way the pipeline does and cancels it during the model call, as barge-in does."""
    task = asyncio.create_task(svc._process_context(user("Go")))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def open_traces() -> dict:
    from mlflow.tracing.trace_manager import InMemoryTraceManager

    return InMemoryTraceManager.get_instance()._traces


async def test_turn_cancelled_during_a_model_call_keeps_its_session(captured):
    # A model span left open made MLflow hold the trace back, and it reached
    # the server without metadata.
    tracer, traces = captured
    await cancelled_turn(traced_service(tracer, [], model_class=BlockingModel))
    assert len(traces) == 1
    trace = traces[0]
    meta = trace.info.trace_metadata
    assert (meta[SESSION_KEY], meta[PROFILE_KEY], meta[TURN_KEY]) == ("session-1", "local", "1")
    assert root(trace).attributes[OUTCOME_KEY] == "interrupted" and trace.info.state == "ERROR"
    # LangChain ends the cancelled call's span itself, with the cancellation as its error.
    model = next(s for s in trace.data.spans if s.name == "BlockingModel")
    assert model.status.status_code == "ERROR"
    assert [e.attributes["exception.type"] for e in model.events] == ["CancelledError"]


async def test_span_left_open_by_a_cancelled_turn_ends_as_interrupted(captured):
    tracer, traces = captured
    import mlflow

    with pytest.raises(asyncio.CancelledError):
        with tracer.session("session-1", "local").turn():
            mlflow.start_span_no_context("left open", parent_span=mlflow.get_current_active_span())
            raise asyncio.CancelledError
    assert len(traces) == 1 and traces[0].info.trace_metadata[SESSION_KEY] == "session-1"
    span = next(s for s in traces[0].data.spans if s.name == "left open")
    assert span.status.status_code == "ERROR" and span.status.description == "interrupted"


async def test_session_with_cancelled_turns_leaves_no_trace_in_memory(captured):
    tracer, traces = captured
    before = set(open_traces())
    svc = traced_service(tracer, [], model_class=BlockingModel)
    await cancelled_turn(svc)
    await cancelled_turn(svc)
    assert [t.info.trace_metadata[TURN_KEY] for t in traces] == ["1", "2"]
    assert set(open_traces()) == before


# MARK: - Trace links


@tool
async def link_tool(note: str, runtime: ToolRuntime[AgentContext]) -> str:
    """Saves a note with a link to its trace.

    Args:
        note: The note.
    """
    return runtime.context.trace_link() or "no link"


async def test_tools_get_a_link_to_the_running_turns_trace(captured):
    tracer, traces = captured
    replies = [call("link_tool", {"note": "eggs"}), AIMessage(content="Saved.")]
    context = user("Log eggs")
    await turn(traced_service(tracer, replies, tools=[link_tool]), context)
    link = said(context.get_messages())[2]["content"].removesuffix(OPENING_HINT)
    trace_id = traces[0].info.trace_id
    assert link == f"http://ui.test:5050/#/experiments/7/traces?selectedEvaluationId={trace_id}"


async def test_no_link_outside_a_traced_turn(captured):
    tracer, _ = captured
    assert tracer.session("s", "local").link() is None
    assert NO_TRACES.link() is None
    replies = [call("link_tool", {"note": "eggs"}), AIMessage(content="Saved.")]
    context = user("Log eggs")
    await turn(service(replies, tools=[link_tool]), context)
    assert said(context.get_messages())[2]["content"] == "no link" + OPENING_HINT
