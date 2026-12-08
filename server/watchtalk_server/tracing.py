"""Opt-in traces of agent turns in a local MLflow server (SPEC section 8.6).

Off unless `WATCHTALK_MLFLOW_TRACKING_URI` is set; then MLflow is imported and
`mlflow.langchain.autolog()` records every agent run: the prompt and history,
each model call with its token counts, each tool call with its arguments and
result, and the spoken answer. Each turn is one trace, under a `turn` span
that carries the session id, so a call's turns group as one MLflow session.

```text
[AgentLLMService] -> TurnTraces.turn() -> span "turn" (session, profile, turn n)
                                            +- autolog: LangGraph -> model -> tool -> model
                                         -> async export -> [MLflow] (never blocks a turn)
```

Tools get `trace_link()` through `AgentContext`: a link to the running
turn's trace in the MLflow UI (`WATCHTALK_MLFLOW_UI_URL`), to save next to what
they write.

Traces hold conversation content, unlike the server's logs, so they stay on
the owner's machine. Vendor telemetry is switched off before MLflow is imported.
"""

import asyncio
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from loguru import logger

from watchtalk_server.config import DEFAULT_MLFLOW_EXPERIMENT

# MARK: - Constants

DEFAULT_EXPERIMENT = DEFAULT_MLFLOW_EXPERIMENT
# Set before MLflow is imported. Telemetry is forced off. One HTTP attempt with
# a short timeout: with MLflow's default retries an unreachable server held
# `set_experiment` for about four minutes.
CLIENT_ENV = {"MLFLOW_DISABLE_TELEMETRY": "true", "DO_NOT_TRACK": "true"}
CLIENT_ENV_DEFAULTS = {"MLFLOW_HTTP_REQUEST_MAX_RETRIES": "0", "MLFLOW_HTTP_REQUEST_TIMEOUT": "3"}
# How often a session start tries again to reach an MLflow server that was down.
RETRY_INTERVAL_SECONDS = 60
# Trace metadata keys. `mlflow.trace.session` is MLflow's own session key.
SESSION_KEY = "mlflow.trace.session"
PROFILE_KEY = "watchtalk.profile"
TURN_KEY = "watchtalk.turn"
OUTCOME_KEY = "watchtalk.outcome"
STAGE_PREFIX = "watchtalk.stage."


def configure_client_env(env: dict[str, str] | None = None):
    """Switches MLflow's telemetry off and limits its HTTP retries. Call before importing MLflow."""
    env = os.environ if env is None else env
    env.update(CLIENT_ENV)
    for key, value in CLIENT_ENV_DEFAULTS.items():
        env.setdefault(key, value)


# MARK: - Tracer


class Tracer:
    """The process's connection to MLflow: off, waiting for the server, or ready.

    The MLflow tracing SDK needs its experiment set before any span, so
    autolog starts only once `set_experiment` has succeeded. A server that
    is down at startup is tried again at a later session start, at most once
    per `RETRY_INTERVAL_SECONDS`; until then turns are simply not traced.
    """

    def __init__(
        self,
        tracking_uri: str | None,
        experiment: str = DEFAULT_EXPERIMENT,
        ui_url: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.tracking_uri = tracking_uri
        self.experiment = experiment
        # Where trace links point: an address the owner's other devices can
        # open, which the tracking URI (often loopback) may not be.
        self.ui_url = ui_url or tracking_uri
        self.experiment_id: str | None = None
        self.ready = False
        self._clock = clock
        self._last_attempt: float | None = None
        self._connecting: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.tracking_uri)

    def connect(self) -> bool:
        """Tries once to reach MLflow and start autolog; blocks for at most the HTTP timeout."""
        if not self.enabled or self.ready:
            return self.ready
        self._last_attempt = self._clock()
        configure_client_env()
        try:
            import mlflow

            mlflow.set_tracking_uri(self.tracking_uri)
            experiment = mlflow.set_experiment(self.experiment)
            mlflow.langchain.autolog()
        except Exception as e:  # noqa: BLE001 - tracing never stops the server
            logger.warning(
                f"MLflow at {self.tracking_uri} unreachable ({type(e).__name__}); "
                f"agent turns are not traced until it is"
            )
            return False
        self.experiment_id = experiment.experiment_id
        self.ready = True
        logger.info(f"Tracing agent turns to MLflow at {self.tracking_uri}, experiment {self.experiment!r}")
        return True

    def connect_soon(self):
        """From a session start: retries a down server in the background, so the session never waits."""
        if not self.enabled or self.ready or (self._connecting and not self._connecting.done()):
            return
        if self._last_attempt is not None and self._clock() - self._last_attempt < RETRY_INTERVAL_SECONDS:
            return
        self._connecting = asyncio.create_task(asyncio.to_thread(self.connect))

    def session(self, session_id: str, profile: str) -> "TurnTraces":
        return TurnTraces(self, session_id, profile)

    def link(self, trace_id: str) -> str:
        """The MLflow UI page that opens `trace_id`. `selectedEvaluationId` opens the trace drawer."""
        return f"{self.ui_url}/#/experiments/{self.experiment_id}/traces?selectedEvaluationId={trace_id}"


# MARK: - TurnTraces


class TurnSpan:
    """The open `turn` span; a no-op when the turn is not traced."""

    def __init__(self, span: Any = None):
        self._span = span

    def inputs(self, text: str | None):
        if self._span is not None and text:
            self._span.set_inputs({"user": text})

    def outputs(self, text: str):
        if self._span is not None:
            self._span.set_outputs({"spoken": text})

    def stages(self, calls: list[dict[str, float]]):
        """The agent's model-call numbers as `watchtalk.stage.<name>` attributes: first token, tokens, Ollama times."""
        if self._span is None or not calls:
            return
        from watchtalk_server.stages import turn_values

        for name, value in turn_values({"calls": calls}).items():
            if name != "tool_ms":
                self._span.set_attribute(f"{STAGE_PREFIX}{name}", value)

    def outcome(self, outcome: str, error: bool = False):
        """`answered`, `no_answer`, `error:<type>` or `interrupted`; errors mark the trace failed."""
        if self._span is None:
            return
        from mlflow.entities import SpanStatusCode

        self._span.set_attribute(OUTCOME_KEY, outcome)
        if error:
            self._span.set_status(SpanStatusCode.ERROR)


class TurnTraces:
    """One session's turns: each `turn()` is one trace, tagged with the session."""

    def __init__(self, tracer: Tracer | None, session_id: str, profile: str):
        self._tracer = tracer
        self.session_id = session_id
        self.profile = profile
        self.turns = 0

    def link(self) -> str | None:
        """A link to the trace of the turn running now, or `None` outside a traced turn."""
        if self._tracer is None or not self._tracer.ready:
            return None
        try:
            import mlflow

            trace_id = mlflow.get_active_trace_id()
        except Exception:  # noqa: BLE001 - a missing link never fails a tool
            return None
        return self._tracer.link(trace_id) if trace_id else None

    @contextmanager
    def turn(self) -> Iterator[TurnSpan]:
        if self._tracer is None or not self._tracer.ready:
            yield TurnSpan()
            return
        import mlflow
        from mlflow.entities import SpanType

        self.turns += 1
        with mlflow.start_span(name="turn", span_type=SpanType.AGENT) as span:
            turn = TurnSpan(span)
            try:
                mlflow.update_current_trace(
                    metadata={SESSION_KEY: self.session_id, PROFILE_KEY: self.profile, TURN_KEY: str(self.turns)}
                )
            except Exception as e:  # noqa: BLE001 - a trace without metadata is still a trace
                logger.warning(f"Trace metadata not set ({type(e).__name__})")
            try:
                yield turn
            except asyncio.CancelledError:
                # Barge-in cancels the run. MLflow leaves the turn span OK on
                # cancellation, so it is marked here.
                turn.outcome("interrupted", error=True)
                end_open_spans(span)
                raise


def end_open_spans(root: Any):
    """Ends the spans a cancelled turn left open under `root`, so its trace exports in full.

    LangChain skips the error callback of a model call whose caller is
    cancelled (`agenerate` awaits a `gather` that re-raises the
    cancellation), so autolog's model span never ends. MLflow exports a trace
    with its metadata only once no span of it is open, so without this the
    trace would lose its session and stay in MLflow's memory.
    """
    from mlflow.entities import SpanStatus, SpanStatusCode
    from mlflow.tracing.trace_manager import InMemoryTraceManager

    try:
        with InMemoryTraceManager.get_instance().get_trace(root.trace_id) as trace:
            spans = [] if trace is None else list(trace.span_dict.values())
        # Started last first, so a child ends before its parent.
        for span in reversed(spans):
            if span.span_id != root.span_id and span.end_time_ns is None:
                span.end(status=SpanStatus(SpanStatusCode.ERROR, "interrupted"))
    except Exception as e:  # noqa: BLE001 - tracing never fails a turn
        logger.warning(f"Open spans of an interrupted turn not ended ({type(e).__name__})")


NO_TRACES = TurnTraces(None, "", "")
