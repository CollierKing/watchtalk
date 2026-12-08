"""Where each model turn's time went (SPEC section 8.4): content-free stage times.

Two sources fill one record per model turn (one `llm_started` to the next):

```text
[Pipecat UserBotLatencyObserver] -> latency breakdown at bot_started -> parts: endpointing, STT, turn, LLM, TTS ...
[AgentLLMService]                -> ModelCallFrame per model call   -> calls: first token, tokens, Ollama times
[ToolGuard]                      -> tool:<name>:<outcome>:<ms>ms    -> tool_ms
```

The breakdown's parts sum to its `reply_ms`: from the moment the user fell
silent (VAD stop less its `stop_secs`) to the first audio frame. Pipecat names
each part with a stable key (`transcription`, `turn_detection`,
`llm_inference`, `speech_synthesis`, ...). The agent's calls split the LLM
part further: a tool turn has a model call that picks the tool, the tool, and a
model call that writes the answer.

`turn_values` turns a record into the flat numbers that session runs log as
`stage/<name>` metrics. Records hold numbers and Pipecat's part keys only: no
audio, transcripts, prompts, or tokens.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from watchtalk_server.quality import percentile

# MARK: - Constants

# Pipecat's contribution keys in the order they happen in a turn; a key Pipecat
# adds later is kept, after these.
PART_ORDER = (
    "endpointing_wait",
    "transcription",
    "turn_detection",
    "turn_completion",
    "waiting_for_user",
    "llm_inference",
    "awaiting_speakable_text",
    "llm_tool_call",
    "function_handler",
    "sentence_aggregation",
    "speech_synthesis",
    "output_transport",
    "pipeline",
)
# Records kept per session, like the timeline's cap; later turns still count in `quality`.
MAX_TURNS = 200
# Ollama reports its durations in nanoseconds.
NS_PER_MS = 1_000_000
OLLAMA_DURATIONS = {"load_duration": "load_ms", "prompt_eval_duration": "prompt_eval_ms", "eval_duration": "eval_ms"}
# Per-turn values from the agent's model calls, in report order.
AGENT_VALUES = (
    "llm_ttft_ms", "model_calls", "model_ms", "tool_ms", "input_tokens", "output_tokens",
    "load_ms", "prompt_eval_ms", "eval_ms", "tokens_per_s", "cost_usd", "kv_hit_ratio",
)


# MARK: - Model calls


def model_call_stats(
    started: float, first_chunk: float | None, ended: float, response: Mapping[str, Any] | None,
    usage: Mapping[str, Any] | None, tool_calls: int,
) -> dict[str, float]:
    """One model call's numbers: monotonic times in seconds, Ollama's `response_metadata`, LangChain's usage."""
    stats: dict[str, float] = {"call_ms": round((ended - started) * 1000), "tool_calls": tool_calls}
    if first_chunk is not None:
        stats["ttft_ms"] = round((first_chunk - started) * 1000)
    for key, name in OLLAMA_DURATIONS.items():
        value = (response or {}).get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            stats[name] = round(value / NS_PER_MS)
    for key in ("input_tokens", "output_tokens"):
        value = (usage or {}).get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            stats[key] = value
    for resp_key, stat_key in (("cost_usd", "cost_usd"), ("kv_radix_hit_ratio", "kv_hit_ratio")):
        value = (response or {}).get(resp_key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            stats[stat_key] = float(value)
    return stats


# MARK: - TurnStages


@dataclass
class TurnStage:
    at_ms: int
    reply_ms: int | None = None
    parts: dict[str, int] = field(default_factory=dict)
    calls: list[dict[str, float]] = field(default_factory=list)
    tool_ms: int = 0

    def as_dict(self) -> dict:
        record: dict[str, Any] = {"at_ms": self.at_ms, "calls": self.calls, "tool_ms": self.tool_ms}
        if self.reply_ms is not None:
            record["reply_ms"] = self.reply_ms
            record["parts"] = self.parts
        return record


class TurnStages:
    """One session's model turns, filled as their events arrive."""

    def __init__(self, max_turns: int = MAX_TURNS):
        self._turns: list[TurnStage] = []
        self._max = max_turns
        self._open: TurnStage | None = None

    def event(self, ms: int, event: str):
        """A timeline event (section 8.4): `llm_started` opens a turn, a tool event adds its time."""
        if event == "llm_started":
            self._open = TurnStage(at_ms=ms) if len(self._turns) < self._max else None
            if self._open is not None:
                self._turns.append(self._open)
        elif event.startswith("tool:") and self._open is not None:
            # `tool:<name>:<outcome>:<ms>ms`
            last = event.rsplit(":", 1)[-1]
            if last.endswith("ms") and last[:-2].isdigit():
                self._open.tool_ms += int(last[:-2])

    def breakdown(self, total_secs: float, parts: Iterable[tuple[str, float]]):
        """Pipecat's breakdown of the open turn's reply; a second one in the same turn is ignored."""
        if self._open is None or self._open.reply_ms is not None:
            return
        self._open.reply_ms = round(total_secs * 1000)
        for key, secs in parts:
            self._open.parts[key] = self._open.parts.get(key, 0) + round(secs * 1000)

    def model_call(self, stats: dict[str, float]):
        if self._open is not None:
            self._open.calls.append(dict(stats))

    def records(self) -> list[dict]:
        return [turn.as_dict() for turn in self._turns]


# MARK: - Reading records


def turn_values(record: Mapping[str, Any], part_keys: Iterable[str] = ()) -> dict[str, float]:
    """A turn record as flat values. A turn with a breakdown has each of `part_keys` too, 0 where it had none,
    so a part that only some turns have (a tool call, say) still compares across turns."""
    values: dict[str, float] = {}
    if isinstance(record.get("reply_ms"), int | float):
        values["reply_ms"] = record["reply_ms"]
        parts = record.get("parts") or {}
        for key in part_order({*parts, *part_keys}):
            values[f"{key}_ms"] = parts.get(key, 0)
    calls = [c for c in record.get("calls") or [] if isinstance(c, Mapping)]
    if calls:
        if "ttft_ms" in calls[0]:
            values["llm_ttft_ms"] = calls[0]["ttft_ms"]
        values["model_calls"] = len(calls)
        values["model_ms"] = sum(c.get("call_ms", 0) for c in calls)
        for key in ("input_tokens", "output_tokens", "load_ms", "prompt_eval_ms", "eval_ms", "cost_usd"):
            if any(key in c for c in calls):
                values[key] = sum(c.get(key, 0) for c in calls)
        kv_ratios = [c["kv_hit_ratio"] for c in calls if "kv_hit_ratio" in c]
        if kv_ratios:
            values["kv_hit_ratio"] = kv_ratios[-1]
        if values.get("eval_ms") and "output_tokens" in values:
            values["tokens_per_s"] = round(values["output_tokens"] / values["eval_ms"] * 1000, 1)
    if calls or record.get("tool_ms"):
        values["tool_ms"] = record.get("tool_ms", 0)
    return values


def stage_steps(summary: Mapping[str, Any]) -> dict[str, list[tuple[int, float]]]:
    """Each stage value as `(model turn from 1, value)`, in turn order; a turn without the value is left out."""
    records = [r if isinstance(r, Mapping) else {} for r in summary.get("stages") or []]
    seen = {key for r in records for key in (r.get("parts") or {})}
    steps: dict[str, list[tuple[int, float]]] = {}
    for turn, record in enumerate(records, start=1):
        if record:
            for name, value in turn_values(record, seen).items():
                steps.setdefault(name, []).append((turn, value))
    return steps


def stage_series(summary: Mapping[str, Any]) -> dict[str, list[float]]:
    """Each stage value over the session's turns, in turn order."""
    return {name: [value for _, value in pairs] for name, pairs in stage_steps(summary).items()}


def part_order(keys: Iterable[str]) -> list[str]:
    """Pipecat part keys in the order they happen in a turn, unknown ones last."""
    keys = set(keys)
    return [k for k in PART_ORDER if k in keys] + sorted(keys - set(PART_ORDER))


def value_order(names: Iterable[str]) -> list[str]:
    """Stage value names in report order: the reply, its parts, then the agent's values."""
    names = set(names)
    known = ["reply_ms", *(f"{key}_ms" for key in PART_ORDER), *AGENT_VALUES]
    return [n for n in known if n in names] + sorted(names - set(known))


def summarize(series: Mapping[str, list[float]]) -> dict[str, dict[str, float]]:
    """p50 and p90 (nearest rank) of each value."""
    return {
        name: {"p50": percentile(values, 50), "p90": percentile(values, 90)}
        for name in value_order(series)
        if (values := series[name])
    }
