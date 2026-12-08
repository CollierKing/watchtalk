"""Where each model turn's time went: recording, run metrics, reports and the dashboard. No models."""

from types import SimpleNamespace

import pytest

from watchtalk_server.agent import ModelCallTimer
from watchtalk_server.benchmark import LABELS, REPORT_METRICS, format_row
from watchtalk_server.call_quality import RunReader, batches, call_from_run, run_stages
from watchtalk_server.frames import ModelCallFrame
from watchtalk_server.latency import aggregate, profile_label, stage_report
from watchtalk_server.metrics import SessionMetrics, summary_line
from watchtalk_server.session_runs import SessionRuns, run_metrics, stage_metric_steps
from watchtalk_server.stages import (
    MAX_TURNS,
    TurnStages,
    model_call_stats,
    stage_series,
    summarize,
    turn_values,
    value_order,
)

from .mlflow_stub import MlflowStub
from .test_session_runs import SERVER, watch_summary

# A tool turn from a `local` benchmark run (test client, 2026-11-26): two model
# calls, the first picking `current_time`.
TOOL_CALLS = [
    {"call_ms": 438, "tool_calls": 1, "ttft_ms": 433, "load_ms": 2, "prompt_eval_ms": 133, "eval_ms": 285,
     "input_tokens": 2901, "output_tokens": 25},
    {"call_ms": 576, "tool_calls": 0, "ttft_ms": 318, "load_ms": 2, "prompt_eval_ms": 244, "eval_ms": 322,
     "input_tokens": 3000, "output_tokens": 20},
]
TOOL_TURN = {
    "at_ms": 2499, "calls": TOOL_CALLS, "tool_ms": 5, "reply_ms": 1842,
    "parts": {"endpointing_wait": 200, "transcription": 279, "turn_detection": 1, "llm_inference": 785,
              "speech_synthesis": 574, "pipeline": 3},
}
PLAIN_TURN = {
    "at_ms": 9000, "calls": [{"call_ms": 300, "tool_calls": 0, "ttft_ms": 250, "input_tokens": 2950,
                              "output_tokens": 18, "load_ms": 1, "prompt_eval_ms": 150, "eval_ms": 240}],
    "tool_ms": 0, "reply_ms": 1100,
    "parts": {"endpointing_wait": 200, "transcription": 250, "llm_inference": 300, "speech_synthesis": 350},
}


def breakdown_parts(record: dict) -> list[tuple[str, float]]:
    return [(key, ms / 1000) for key, ms in record["parts"].items()]


# MARK: - Recording


def test_a_turn_collects_the_breakdown_the_model_calls_and_the_tools():
    stages = TurnStages()
    stages.breakdown(1.0, [("transcription", 0.2)])  # Before any model turn: nowhere to go.
    stages.event(2499, "llm_started")
    for call in TOOL_CALLS:
        stages.model_call(call)
    stages.event(2957, "tool:current_time:ok:5ms")
    stages.breakdown(1.842, breakdown_parts(TOOL_TURN))
    stages.breakdown(0.5, [("transcription", 0.5)])  # A second one in the same turn is ignored.
    assert stages.records() == [TOOL_TURN]


def test_a_turn_without_a_reply_has_no_breakdown():
    stages = TurnStages()
    stages.event(100, "llm_started")
    stages.event(900, "tool:weather:timeout:10000ms")
    stages.event(9000, "llm_started")
    assert stages.records() == [{"at_ms": 100, "calls": [], "tool_ms": 10000}, {"at_ms": 9000, "calls": [], "tool_ms": 0}]


def test_records_stop_at_the_cap():
    stages = TurnStages(max_turns=2)
    for ms in (1, 2, 3):
        stages.event(ms, "llm_started")
        stages.model_call({"call_ms": ms})
    assert [r["at_ms"] for r in stages.records()] == [1, 2]
    assert MAX_TURNS == 200


def test_session_summary_carries_stages_and_models():
    metrics = SessionMetrics("s1", "local")
    metrics.models = {"stt": "whisper", "llm": "qwen3.6:35b-mlx", "tts": "kokoro"}
    metrics.mark("llm_started")
    metrics.model_call(TOOL_CALLS[0])
    metrics.latency_breakdown(1.0, [("llm_inference", 0.6), ("speech_synthesis", 0.4)])
    summary = metrics.as_dict()
    assert summary["models"]["llm"] == "qwen3.6:35b-mlx"
    (record,) = summary["stages"]
    assert record["reply_ms"] == 1000 and record["parts"] == {"llm_inference": 600, "speech_synthesis": 400}
    assert record["calls"] == [TOOL_CALLS[0]]


def test_model_call_stats_from_ollama():
    response = {"total_duration": 382_224_916, "load_duration": 2_360_583, "prompt_eval_duration": 121_216_125,
                "eval_duration": 256_711_458, "prompt_eval_count": 16, "done": True}
    usage = {"input_tokens": 16, "output_tokens": 20, "total_tokens": 36}
    assert model_call_stats(10.0, 10.25, 10.4, response, usage, 0) == {
        "call_ms": 400, "tool_calls": 0, "ttft_ms": 250, "load_ms": 2, "prompt_eval_ms": 121, "eval_ms": 257,
        "input_tokens": 16, "output_tokens": 20,
    }
    # A model that streams nothing and reports no metadata.
    assert model_call_stats(1.0, None, 1.5, None, None, 2) == {"call_ms": 500, "tool_calls": 2}


# MARK: - Agent model calls


class Pushed:
    def __init__(self):
        self.frames = []

    async def push_frame(self, frame):
        self.frames.append(frame)


AGENT = {"langgraph_node": "model", "langgraph_checkpoint_ns": "model:1"}
NESTED = {"langgraph_node": "model", "langgraph_checkpoint_ns": "tools:2|model:3"}


async def test_the_agent_times_its_own_model_calls_only():
    clock = iter([0.0, 0.3, 0.4, 0.45, 2.0, 2.1, 2.2, 2.5])
    pushed = Pushed()
    timer = ModelCallTimer(pushed, clock=lambda: next(clock))
    output = SimpleNamespace(
        response_metadata={"eval_duration": 200_000_000}, usage_metadata={"input_tokens": 9, "output_tokens": 4},
        tool_calls=[{"name": "current_time"}],
    )
    events = [
        {"event": "on_chat_model_start", "run_id": "a", "metadata": AGENT},          # 0.0
        {"event": "on_chat_model_stream", "run_id": "a", "metadata": AGENT},         # 0.3 first chunk
        {"event": "on_chat_model_stream", "run_id": "a", "metadata": AGENT},         # 0.4
        {"event": "on_chat_model_end", "run_id": "a", "metadata": AGENT, "data": {"output": output}},  # 0.45
        {"event": "on_chat_model_start", "run_id": "n", "metadata": NESTED},         # a tool's own call
        {"event": "on_tool_start", "run_id": "t", "metadata": AGENT},
        {"event": "on_chat_model_start", "run_id": "b", "metadata": AGENT},          # 2.0
        {"event": "on_chat_model_stream", "run_id": "b", "metadata": AGENT},         # 2.1
        {"event": "on_chat_model_end", "run_id": "b", "metadata": AGENT, "data": {}},  # 2.2
    ]
    for event in events:
        await timer.event(event)
    assert timer.stats == [
        {"call_ms": 450, "tool_calls": 1, "ttft_ms": 300, "eval_ms": 200, "input_tokens": 9, "output_tokens": 4},
        {"call_ms": 200, "tool_calls": 0, "ttft_ms": 100},
    ]
    assert [type(f) for f in pushed.frames] == [ModelCallFrame, ModelCallFrame]
    assert pushed.frames[0].stats == timer.stats[0]


# MARK: - Values


def test_turn_values_split_the_reply_and_the_model():
    values = turn_values(TOOL_TURN)
    assert values["reply_ms"] == 1842 and values["transcription_ms"] == 279
    assert sum(v for k, v in values.items() if k.endswith("_ms") and k[:-3] in TOOL_TURN["parts"]) == 1842
    assert (values["llm_ttft_ms"], values["model_calls"], values["model_ms"], values["tool_ms"]) == (433, 2, 1014, 5)
    assert (values["input_tokens"], values["output_tokens"], values["eval_ms"]) == (5901, 45, 607)
    assert values["tokens_per_s"] == 74.1


def test_parts_another_turn_had_are_zero_so_turns_compare():
    series = stage_series({"stages": [PLAIN_TURN, TOOL_TURN]})
    assert series["turn_detection_ms"] == [0, 1]
    assert series["pipeline_ms"] == [0, 3]
    assert "llm_tool_call_ms" not in series  # Neither turn had it.


def test_report_order_and_percentiles():
    stats = summarize(stage_series({"stages": [PLAIN_TURN, TOOL_TURN, {"at_ms": 1, "calls": [], "tool_ms": 0}]}))
    names = list(stats)
    assert names[:3] == ["reply_ms", "endpointing_wait_ms", "transcription_ms"]
    assert names.index("speech_synthesis_ms") < names.index("llm_ttft_ms") < names.index("tokens_per_s")
    assert stats["reply_ms"] == {"p50": 1100, "p90": 1842}
    assert value_order(["zeta_ms", "reply_ms"]) == ["reply_ms", "zeta_ms"]


def test_stages_hold_numbers_only():
    for record in (TOOL_TURN, PLAIN_TURN):
        for value in turn_values(record).values():
            assert isinstance(value, int | float)


# MARK: - Session runs


def test_run_metrics_have_each_stage_p50_and_p90_and_a_step_per_turn():
    summary = watch_summary(stages=[PLAIN_TURN, TOOL_TURN])
    metrics = run_metrics(summary)
    assert metrics["stage/reply_ms/p50"] == 1100 and metrics["stage/reply_ms/p90"] == 1842
    assert metrics["stage/llm_ttft_ms/p90"] == 433
    steps = stage_metric_steps(summary)
    assert steps["stage/speech_synthesis_ms"] == [(1, 350), (2, 574)]
    assert steps["stage/tool_ms"] == [(1, 0), (2, 5)]
    # Older summaries have no stages.
    assert not any(key.startswith("stage/") for key in run_metrics(watch_summary()))


async def test_stage_steps_reach_mlflow_and_read_back_for_a_benchmark_batch():
    stub = MlflowStub()
    runs = SessionRuns(stub.uri, "watchtalk-sessions", SERVER)
    try:
        for n, record in enumerate((PLAIN_TURN, TOOL_TURN), start=1):
            runs.log(watch_summary(session_id=f"bench-{n}", stages=[record], first_audio_ms=[record["reply_ms"] - 200]))
            await runs.drain()
        for run in stub.runs.values():
            run["tags"].update(source="benchmark", benchmark="20261126T000000Z", fixture="tool-question")
        (run1, _) = stub.runs_in("watchtalk-sessions")
        assert [m["step"] for m in stub.runs["run1"]["history"]["stage/transcription_ms"]] == [1]
        calls = await RunReader(stub.uri, "watchtalk-sessions").calls()
    finally:
        stub.close()
    assert run1["metrics"]["stage/reply_ms/p50"] == 1100
    (batch,) = batches(calls)
    (fixture,) = batch["fixtures"]
    # Pooled over both sessions' turns, never averaged.
    assert fixture["stages"]["reply_ms"] == {"p50": 1100, "p90": 1842}
    assert fixture["stages"]["model_calls"] == {"p50": 1, "p90": 2}


def test_a_call_reads_its_stages_from_the_run():
    metrics = {"model_turns": 1, **{k: v for k, v in run_metrics(watch_summary(stages=[TOOL_TURN])).items()}}
    run = {"info": {"run_id": "r", "start_time": 0}, "data": {
        "tags": [{"key": "session_id", "value": "s"}],
        "metrics": [{"key": k, "value": v} for k, v in metrics.items()] + [{"key": "stage/odd/p50", "value": 1}],
    }}
    call = call_from_run(run)
    assert call is not None
    assert list(call.stages)[:2] == ["reply_ms", "endpointing_wait_ms"]
    assert call.stages["llm_inference_ms"] == {"p50": 785, "p90": 785}
    assert "odd" not in call.stages  # Without its p90.
    assert call.detail()["stages"] == call.stages
    assert run_stages({"stage/a_ms/p50": 1.0, "stage/a_ms/p90": 2.0, "first_audio_p50_ms": 3.0}) == {
        "a_ms": {"p50": 1.0, "p90": 2.0}
    }


# MARK: - Reports


def test_watchtalk_latency_splits_profiles_by_model_and_reports_stages():
    lines = [
        "INFO " + summary_line(watch_summary(models={"llm": "qwen3.6:35b-mlx"}, stages=[TOOL_TURN])),
        "INFO " + summary_line(watch_summary(models={"llm": "gemma4:12b-mlx"}, stages=[PLAIN_TURN])),
        "INFO " + summary_line(watch_summary()),
    ]
    entries = aggregate(lines)
    assert [e.profile for e in entries] == ["local", "local (gemma4:12b-mlx)", "local (qwen3.6:35b-mlx)"]
    text = stage_report(entries)
    assert "local (qwen3.6:35b-mlx): 1 turns with stage times" in text
    assert "local:" not in text  # No stages in the old summary.
    assert "tokens_per_s" in text and "74.1" in text
    assert profile_label({"profile": "local"}) == "local"


@pytest.mark.parametrize("values, cells", [
    ({"stage/transcription_ms/p50": 279.0, "stage/tokens_per_s/p50": 74.1}, ("279", "74")),
    ({}, ("-", "-")),
])
def test_benchmark_rows_show_stage_columns(values, cells):
    assert len(REPORT_METRICS) == len(LABELS)
    row = format_row("tool-question", values, 0)
    stt, toks = row.split()[1 + REPORT_METRICS.index("stage/transcription_ms/p50")], row.split()[-2]
    assert (stt, toks) == cells
