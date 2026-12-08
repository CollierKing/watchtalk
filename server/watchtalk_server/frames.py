"""Pipecat frames of WatchTalk's own, shared by the pipeline stages and the transport."""

from dataclasses import dataclass

from pipecat.frames.frames import SystemFrame

# MARK: - AgentEventFrame


@dataclass
class AgentEventFrame(SystemFrame):
    """A content-free agent event for the session timeline (section 8.4).

    For example `tool:current_time:ok:12ms` or `agent_error:ResponseError`.
    Never carries a tool's arguments or result, or model output.
    """

    event: str


# MARK: - ModelCallFrame


@dataclass
class ModelCallFrame(SystemFrame):
    """The numbers of one of the agent's own model calls (section 8.4).

    `stages.model_call_stats`: duration, time to first chunk, token counts and
    Ollama's load, prompt and generation times. Never model input or output.
    """

    stats: dict[str, float]


@dataclass
class RouteInfoFrame(SystemFrame):
    """Content-free Switchyard routing telemetry emitted when Eluvix answers a model turn."""

    upstream: str
    model: str
    tier: str
    local: bool
    cost_usd: float
