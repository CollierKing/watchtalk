"""Regression suite for the agent: real requests, the production agent, stub tools, a pass rate.

Each case (`eval_cases.py`) runs through the same agent a Watch call runs:
the profile's prompt with the tool instruction and hints, every tool's real
name, description and argument schema, and the same middleware
(`agent.build_agent`). Only what the tools do is replaced: a stub returns a
fixed result, so nothing is saved and every run sees the same data. The
model is the profile's, or another Ollama model (`--model`), or any
OpenAI-compatible server such as llama-server (`--endpoint`).

```text
cases -> build_agent(profile prompt, stub tools, middleware) -> model (Ollama | --endpoint) -> calls + reply -> checks
                                                               +-> first answer text ms per turn
--speed -> raw chat calls -> cold prompt tok/s, decode tok/s, cached prompt ms, warm tool call ms, memory
--against baseline.json -> side by side per case -> --gate: exit 1 on a drop
```

    uv run watchtalk-eval                                   # the local profile's model, 10 runs per case
    uv run watchtalk-eval --runs 3 --case todo-ask --case meal-beers
    uv run watchtalk-eval --model qwen4:35b-a3b-q4_K_M --speed --against evals/baselines/<earlier>.json
    uv run watchtalk-eval --endpoint http://127.0.0.1:8080/v1 --model qwen4 --param '{"reasoning_effort": "low"}'

Run it with no call in progress: it shares Ollama with the server. Each
run's calls and replies go to `evals/runs/` (git-ignored: replies can hold
what the owner said); `--save` writes the summary, which holds none of them.
Tool time is not in the timings (stubs answer at once); a live tool turn
adds its tool's own time.
"""

import argparse
import asyncio
import json
import math
import statistics
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.chat_models import agenerate_from_stream
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, convert_to_messages, convert_to_openai_messages
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool, StructuredTool

from watchtalk_server.agent import OPENING_HINT, _longest_messages, agent_prompt, build_agent, spoken_text, with_time_notes
from watchtalk_server.config import SERVER_ROOT, Profile, load_profile
from watchtalk_server.eval_cases import CASES, DEFAULT_RESULTS, EVAL_NOW, Case, Outcome, Raise, Result
from watchtalk_server.toolkit import AgentContext, ToolUnavailableError, model_tool, slim_tools_model

EVALS_DIR = SERVER_ROOT / "evals"
BASELINES_DIR = EVALS_DIR / "baselines"
RUNS_DIR = EVALS_DIR / "runs"
DEFAULT_RUNS = 10
DEFAULT_PROFILE = "local"
OLLAMA_URL = "http://127.0.0.1:11434"
# Bumped when cases or checks change in a way that makes old results incomparable.
SUITE_VERSION = 1
# `--gate` fails only on a drop that run-to-run noise would explain less than
# 1 time in 100. Two runs of the same code differ a lot per case (todo-ask
# 10/10, then 6/10) and by about a point overall.
# Overall: one-sided z of the two pass rates above this (a drop of about 4.5 points at 92% x 500).
GATE_Z = 2.33
# One case: one-sided Fisher exact p below this (10/10 -> 4/10 is 0.005; 10/10 -> 5/10 is 0.016).
GATE_CASE_P = 0.01
SPEED_RUNS = 5
CANDIDATE_KEEP_ALIVE = "5m"

# MARK: - Stub tools


def stub_tool(real: BaseTool, result: Result) -> BaseTool:
    """`real` as the model sees it (name, description, argument schema), answering `result` without doing anything."""

    async def run(**kwargs: Any) -> str:
        if isinstance(result, Raise):
            raise ToolUnavailableError(result.text)
        return result

    return StructuredTool(
        name=real.name,
        description=real.description,
        args_schema=real.args_schema,
        coroutine=run,
        response_format=real.response_format,
    )


def case_tools(real: list[BaseTool], case: Case) -> list[BaseTool]:
    return [stub_tool(t, case.results.get(t.name, DEFAULT_RESULTS.get(t.name, "Done."))) for t in real]


# MARK: - Agent under test


@dataclass
class Subject:
    """The agent's prompt, real tools and limits from the profile, and the model under test."""

    profile: Profile
    model: BaseChatModel
    label: str
    tools: list[BaseTool] = field(default_factory=list)
    prompt: str = ""

    def __post_init__(self):
        from watchtalk_server.pipelines import call_tools
        from watchtalk_server.tool_settings import ToolSettings

        # A call's tools and hints, as with nothing turned off on the settings page.
        self.tools, hints = call_tools(self.profile, ToolSettings())
        self.prompt = agent_prompt(self.profile.system_prompt, self.tools, hints)

    def agent(self, case: Case):
        from watchtalk_server.pipelines import DEFAULT_MAX_MODEL_CALLS, DEFAULT_TOOL_TIMEOUT_SECONDS
        from watchtalk_server.tools import READ_ONLY, REPLY_HINTS

        llm = self.profile.section("llm")

        async def report(tool: str, outcome: str, ms: int) -> None:
            return None

        return build_agent(
            self.model,
            case_tools(self.tools, case),
            self.prompt,
            read_only_tools=READ_ONLY,
            tool_timeout_seconds=llm.get("tool_timeout_seconds", DEFAULT_TOOL_TIMEOUT_SECONDS),
            max_model_calls=llm.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS),
            report=report,
            # A voice turn retries a failed model call until it has spoken; a case has said nothing yet.
            may_retry_model=lambda e: True,
            reply_hints=REPLY_HINTS,
            default_hint=OPENING_HINT,
        )


class ModelErrors(AsyncCallbackHandler):
    """Counts failed model calls, such as Ollama rejecting a malformed tool call, retried or not."""

    def __init__(self):
        self.count = 0
        self.kinds: Counter[str] = Counter()

    async def on_llm_error(self, error, *, run_id, **kwargs):
        self.count += 1
        self.kinds[type(error).__name__] += 1


@dataclass
class Run:
    case: str
    outcome: Outcome
    failures: list[str]
    first_text_ms: int | None
    total_ms: int
    model_calls: int
    model_errors: int
    round: int = 0

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def tool_turn(self) -> bool:
        return bool(self.outcome.calls)


async def run_case(subject: Subject, case: Case) -> Run:
    agent = subject.agent(case)
    # Each user turn gets its time note, as on a call; a case's own note keeps its time.
    messages: list[BaseMessage] = convert_to_messages(with_time_notes(case.messages, EVAL_NOW))
    errors = ModelErrors()
    spoken: list[str] = []
    final: list | None = None
    first: float | None = None
    model_calls = 0
    error = None
    start = time.monotonic()
    try:
        async for event in agent.astream_events(
            {"messages": messages}, {"callbacks": [errors]}, version="v2", context=AgentContext(model=subject.model)
        ):
            if event["event"] == "on_chain_end":
                final = _longest_messages(event, final)
            elif event["event"] == "on_chat_model_start" and (event.get("metadata") or {}).get("langgraph_node") == "model":
                model_calls += 1
            elif text := spoken_text(event):
                first = first or time.monotonic()
                spoken.append(text)
    except Exception as e:  # noqa: BLE001 - a failed turn is a failed case, with its type
        error = type(e).__name__
    total = time.monotonic() - start
    calls = tuple(
        (c["name"], dict(c["args"]))
        for m in (final or [])[len(messages) :]
        if isinstance(m, AIMessage)
        for c in m.tool_calls
    )
    outcome = Outcome(calls=calls, reply="".join(spoken).strip(), error=error)
    failures = [f"turn failed ({error})"] if error else []
    failures += [reason for check in case.checks if (reason := check(outcome))]
    return Run(
        case=case.name,
        outcome=outcome,
        failures=failures,
        first_text_ms=round((first - start) * 1000) if first else None,
        total_ms=round(total * 1000),
        model_calls=model_calls,
        model_errors=errors.count,
    )


async def run_suite(subject: Subject, cases: list[Case], runs: int, log: Path | None = None, echo=print) -> list[Run]:
    """Every case `runs` times, one case after another in each round, as turns follow each other on a call."""
    results: list[Run] = []
    # Loads the model and caches the prompt and tools, as a call's connect-time prime does,
    # so the first round's timings are a call's, not a model load's.
    await run_case(subject, Case("warm-up", "", [{"role": "user", "content": "Hello."}], []))
    out = log.open("a") if log else None
    try:
        for round_ in range(runs):
            for case in cases:
                run = await run_case(subject, case)
                run.round = round_
                results.append(run)
                if out:
                    out.write(json.dumps({"round": round_, **_run_record(run)}, ensure_ascii=False) + "\n")
                    out.flush()
            done = Counter(r.case for r in results if r.passed)
            echo(f"round {round_ + 1}/{runs}: {sum(done.values())}/{len(results)} passed so far")
    finally:
        if out:
            out.close()
    return results


def _run_record(run: Run) -> dict[str, Any]:
    return {
        "case": run.case,
        "passed": run.passed,
        "failures": run.failures,
        "calls": [{"name": n, "args": a} for n, a in run.outcome.calls],
        "reply": run.outcome.reply,
        "first_text_ms": run.first_text_ms,
        "total_ms": run.total_ms,
        "model_calls": run.model_calls,
        "model_errors": run.model_errors,
    }


# MARK: - Summary


def _median(values: list[int]) -> int | None:
    return round(statistics.median(values)) if values else None


def _p90(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.9 * (len(ordered) - 1)))]


def summarize(results: list[Run], cases: list[Case]) -> dict[str, Any]:
    """Pass counts per case with the reasons for failing, and the answer timings: no replies or arguments."""
    per_case: dict[str, Any] = {}
    for case in cases:
        mine = [r for r in results if r.case == case.name]
        reasons = Counter(f for r in mine for f in r.failures)
        per_case[case.name] = {"passed": sum(r.passed for r in mine), "runs": len(mine), "fails": dict(reasons.most_common())}
    # Timings from the first round only: later rounds repeat whole prompts Ollama has cached, which a
    # call's new words never are, so their first words come far sooner than on a call.
    first = [r for r in results if r.round == 0 and r.first_text_ms is not None]
    tool_turns = [r.first_text_ms for r in first if r.tool_turn]
    plain_turns = [r.first_text_ms for r in first if not r.tool_turn]
    passed = sum(c["passed"] for c in per_case.values())
    total = sum(c["runs"] for c in per_case.values())
    return {
        "passed": passed,
        "total": total,
        "rate": round(100 * passed / total, 1) if total else 0.0,
        "cases": per_case,
        "timing": {
            "tool_turn_first_text_ms": {"median": _median(tool_turns), "p90": _p90(tool_turns), "n": len(tool_turns)},
            "plain_turn_first_text_ms": {"median": _median(plain_turns), "p90": _p90(plain_turns), "n": len(plain_turns)},
            "model_calls_per_turn": round(statistics.mean(r.model_calls for r in results), 2) if results else None,
            "model_errors": sum(r.model_errors for r in results),
            "turns_failed": sum(r.outcome.error is not None for r in results),
        },
    }


# MARK: - Comparison


def drop_p(base_pass: int, base_runs: int, cur_pass: int, cur_runs: int) -> float:
    """One-sided Fisher exact p: the chance of this few passes now if both runs had the same pass rate."""
    passes, total = base_pass + cur_pass, base_runs + cur_runs
    if total == 0 or cur_runs == 0:
        return 1.0
    ways = math.comb(total, passes)
    return sum(
        math.comb(cur_runs, k) * math.comb(base_runs, passes - k)
        for k in range(max(0, passes - base_runs), cur_pass + 1)
    ) / ways


def drop_z(base_pass: int, base_runs: int, cur_pass: int, cur_runs: int) -> float:
    """How many standard errors the pass rate fell, with the two runs pooled (negative: it rose)."""
    if not base_runs or not cur_runs:
        return 0.0
    pooled = (base_pass + cur_pass) / (base_runs + cur_runs)
    spread = math.sqrt(pooled * (1 - pooled) * (1 / base_runs + 1 / cur_runs))
    diff = base_pass / base_runs - cur_pass / cur_runs
    return diff / spread if spread else (math.inf if diff > 0 else 0.0)


def compare(current: dict[str, Any], baseline: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Lines setting the two side by side on the cases both ran, and the reasons `--gate` fails (empty: passes)."""
    common = [name for name in current["cases"] if name in baseline["cases"]]
    lines = [f"{'case':24} {'baseline':>9} {'now':>9}"]
    problems: list[str] = []
    cur_pass = cur_total = base_pass = base_total = 0
    for name in common:
        c, b = current["cases"][name], baseline["cases"][name]
        cur_pass, cur_total = cur_pass + c["passed"], cur_total + c["runs"]
        base_pass, base_total = base_pass + b["passed"], base_total + b["runs"]
        mark = ""
        if drop_p(b["passed"], b["runs"], c["passed"], c["runs"]) < GATE_CASE_P:
            mark = "  <- drop"
            problems.append(f"{name}: {b['passed']}/{b['runs']} -> {c['passed']}/{c['runs']}")
        elif c["runs"] and b["runs"] and c["passed"] / c["runs"] != b["passed"] / b["runs"]:
            mark = "  up" if c["passed"] / c["runs"] > b["passed"] / b["runs"] else "  down (noise)"
        lines.append(f"{name:24} {b['passed']:>4}/{b['runs']:<4} {c['passed']:>4}/{c['runs']:<4}{mark}")
    cur_rate = 100 * cur_pass / cur_total if cur_total else 0
    base_rate = 100 * base_pass / base_total if base_total else 0
    lines.append(f"{'same cases':24} {base_rate:>8.1f}% {cur_rate:>8.1f}%")
    if drop_z(base_pass, base_total, cur_pass, cur_total) > GATE_Z:
        problems.insert(0, f"pass rate {base_rate:.1f}% -> {cur_rate:.1f}% on the same {len(common)} cases")
    for key in ("tool_turn_first_text_ms", "plain_turn_first_text_ms"):
        b = (baseline.get("timing") or {}).get(key, {}).get("median")
        c = (current.get("timing") or {}).get(key, {}).get("median")
        lines.append(f"{key:24} {_ms(b):>9} {_ms(c):>9}  (median)")
    if baseline.get("suite") != current.get("suite"):
        lines.append(f"note: suite version {baseline.get('suite')} -> {current.get('suite')}; only shared cases compared")
    return lines, problems


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value} ms"


# MARK: - OpenAI-compatible model


class OpenAICompatibleChat(BaseChatModel):
    """A chat model on an OpenAI-compatible `/chat/completions` (llama-server, vLLM, Ollama's `/v1`), streamed.

    For candidates Ollama cannot serve. `extra_body` goes into every request
    as is: the reasoning level and sampling the server takes, e.g.
    `{"reasoning_effort": "low"}` or `{"chat_template_kwargs": {"enable_thinking": false}}`.
    """

    base_url: str
    model: str
    max_tokens: int = 512
    extra_body: dict[str, Any] = {}
    tools: list[dict[str, Any]] = []
    timeout: float = 120.0

    @property
    def _llm_type(self) -> str:
        return "openai-compatible"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tools": [model_tool(t) for t in tools]})

    def _body(self, messages: list[BaseMessage], stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": convert_to_openai_messages(messages),
            "max_tokens": self.max_tokens,
            "stream": stream,
        }
        if self.tools:
            body["tools"] = self.tools
        return {**body, **self.extra_body}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError("OpenAICompatibleChat is async only")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return await agenerate_from_stream(self._astream(messages, stop, run_manager, **kwargs))

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs) -> AsyncIterator[ChatGenerationChunk]:
        url = self.base_url.rstrip("/") + "/chat/completions"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream("POST", url, json=self._body(messages, stream=True)) as response:
                if response.status_code >= 400:
                    await response.aread()
                    response.raise_for_status()
                async for line in response.aiter_lines():
                    for chunk in _sse_chunks(line):
                        if run_manager and chunk.message.content:
                            await run_manager.on_llm_new_token(chunk.message.content, chunk=chunk)
                        yield chunk


def _sse_chunks(line: str) -> Iterator[ChatGenerationChunk]:
    """The message chunks in one server-sent event line of a streamed chat completion."""
    if not line.startswith("data:"):
        return
    data = line[len("data:") :].strip()
    if not data or data == "[DONE]":
        return
    for choice in json.loads(data).get("choices") or []:
        delta = choice.get("delta") or {}
        tool_chunks = [
            {
                "name": (c.get("function") or {}).get("name"),
                "args": (c.get("function") or {}).get("arguments"),
                "id": c.get("id"),
                "index": c.get("index", i),
            }
            for i, c in enumerate(delta.get("tool_calls") or [])
        ]
        content = delta.get("content") or ""
        if content or tool_chunks:
            yield ChatGenerationChunk(message=AIMessageChunk(content=content, tool_call_chunks=tool_chunks))


# MARK: - Speed baseline


@dataclass
class RawReply:
    prompt_tokens: int
    prompt_ms: float
    eval_tokens: int
    eval_ms: float
    wall_ms: float


class Backend:
    """One raw chat call without LangChain, with the server's own prompt and decode timings."""

    def __init__(self, model: str, endpoint: str | None, params: dict[str, Any], extra_body: dict[str, Any]):
        self.model = model
        self.endpoint = endpoint
        self.params = params
        self.extra_body = extra_body
        self.client = httpx.Client(timeout=300)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, n: int = 1) -> RawReply:
        start = time.monotonic()
        if self.endpoint is None:
            options = {**(self.params.get("model_kwargs") or {}), "num_predict": n, "temperature": 0, "seed": 1}
            body: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": bool(self.params.get("reasoning", False)),
                "keep_alive": self.params.get("keep_alive", -1),
                "options": options,
            }
            if tools:
                body["tools"] = tools
            r = self.client.post(f"{OLLAMA_URL}/api/chat", json=body)
            r.raise_for_status()
            data = r.json()
            return RawReply(
                data.get("prompt_eval_count", 0),
                data.get("prompt_eval_duration", 0) / 1e6,
                data.get("eval_count", 0),
                data.get("eval_duration", 0) / 1e6,
                (time.monotonic() - start) * 1000,
            )
        body = {"model": self.model, "messages": messages, "max_tokens": n, "temperature": 0, "seed": 1, **self.extra_body}
        if tools:
            body["tools"] = tools
        r = self.client.post(self.endpoint.rstrip("/") + "/chat/completions", json=body)
        r.raise_for_status()
        data = r.json()
        # llama-server reports its own timings; other servers give only the wall clock.
        t = data.get("timings") or {}
        usage = data.get("usage") or {}
        return RawReply(
            t.get("prompt_n", usage.get("prompt_tokens", 0)),
            t.get("prompt_ms", 0.0),
            t.get("predicted_n", usage.get("completion_tokens", 0)),
            t.get("predicted_ms", 0.0),
            (time.monotonic() - start) * 1000,
        )

    def memory_gb(self) -> float | None:
        if self.endpoint is not None:
            return None
        try:
            models = self.client.get(f"{OLLAMA_URL}/api/ps").json().get("models") or []
        except httpx.HTTPError:
            return None
        for m in models:
            if m.get("name") == self.model or m.get("model") == self.model:
                return round(m.get("size_vram", m.get("size", 0)) / 1e9, 1)
        return None


def speed(backend: Backend, subject: Subject, runs: int = SPEED_RUNS) -> dict[str, Any]:
    """Fixed inputs: a cold ~3.5k-token prompt, the same prompt cached, 256 tokens of prose, and a warm tool call."""
    tools = [model_tool(t) for t in subject.tools]
    filler = (subject.prompt + "\n") * 2
    rows: dict[str, list[float]] = {k: [] for k in ("cold_prompt_tok_s", "cached_prompt_ms", "decode_tok_s", "warm_tool_call_ms")}
    tokens: list[int] = []
    for _ in range(runs):
        prompt = [{"role": "system", "content": f"run {uuid.uuid4()}\n{filler}"}, {"role": "user", "content": "Say OK."}]
        cold = backend.chat(prompt)
        tokens.append(cold.prompt_tokens)
        if cold.prompt_ms:
            rows["cold_prompt_tok_s"].append(cold.prompt_tokens / (cold.prompt_ms / 1000))
        cached = backend.chat(prompt)
        rows["cached_prompt_ms"].append(cached.prompt_ms or cached.wall_ms)
        prose = backend.chat(
            [{"role": "user", "content": "Write about 200 words describing a walk through a city park in autumn."}], n=256
        )
        if prose.eval_ms:
            rows["decode_tok_s"].append(prose.eval_tokens / (prose.eval_ms / 1000))
        turn = [{"role": "system", "content": subject.prompt}, {"role": "user", "content": "I had four donut holes and a glass of milk."}]
        backend.chat(turn, tools, n=128)
        rows["warm_tool_call_ms"].append(backend.chat(turn, tools, n=128).wall_ms)
    out: dict[str, Any] = {k: round(statistics.median(v), 1) if v else None for k, v in rows.items()}
    out["cold_prompt_tokens"] = round(statistics.median(tokens)) if tokens else None
    out["memory_gb"] = backend.memory_gb()
    out["runs"] = runs
    return out


# MARK: - Command line


def _git_commit() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=SERVER_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _server_version() -> str:
    import tomllib

    with (SERVER_ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["project"]["version"]


def make_subject(profile_name: str, model: str | None, endpoint: str | None, params: dict[str, Any]) -> tuple[Subject, Backend]:
    from langchain_ollama import ChatOllama

    profile = load_profile(profile_name)
    profile_params = dict(profile.section("llm").get("params", {}))
    if endpoint is None:
        ollama_params = {**profile_params, **params, **({"model": model} if model else {})}
        if model and model != profile_params.get("model") and "keep_alive" not in params:
            # The profile keeps its model loaded for good; a candidate is unloaded 5 minutes after the run.
            ollama_params["keep_alive"] = CANDIDATE_KEEP_ALIVE
        chat_model: BaseChatModel = slim_tools_model(ChatOllama)(**ollama_params)
        name = ollama_params["model"]
        backend = Backend(name, None, ollama_params, {})
        label = f"ollama:{name}"
    else:
        if not model:
            raise SystemExit("--endpoint needs --model: the name the server knows the model by")
        max_tokens = profile_params.get("num_predict", 512)
        chat_model = OpenAICompatibleChat(base_url=endpoint, model=model, max_tokens=max_tokens, extra_body=params)
        backend = Backend(model, endpoint, {}, params)
        label = f"endpoint:{model}"
    return Subject(profile=profile, model=chat_model, label=label), backend


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watchtalk-eval", description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="profile whose prompt, tools and model to use")
    parser.add_argument("--model", help="another model: an Ollama model name, or the model name at --endpoint")
    parser.add_argument("--endpoint", help="an OpenAI-compatible base URL, e.g. http://127.0.0.1:8080/v1 (llama-server)")
    parser.add_argument(
        "--param",
        default="{}",
        help="JSON object: ChatOllama arguments over the profile's (e.g. {\"reasoning\": true}), or with --endpoint "
        "fields added to every request (e.g. {\"reasoning_effort\": \"low\"})",
    )
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="runs per case (default %(default)s)")
    parser.add_argument("--case", action="append", default=[], help="run only this case (repeatable)")
    parser.add_argument("--list", action="store_true", help="list the cases and exit")
    parser.add_argument("--speed", action="store_true", help="also measure the model's speed baseline")
    parser.add_argument("--against", type=Path, help="a saved summary to compare with, side by side")
    parser.add_argument("--gate", action="store_true", help="with --against: exit 1 when the pass rate dropped")
    parser.add_argument("--save", type=Path, help="write the summary here (no replies or arguments)")
    args = parser.parse_args(argv)

    if args.list:
        for case in CASES:
            print(f"{case.name:24} {case.what}")
        return 0
    cases = [c for c in CASES if not args.case or c.name in args.case]
    if unknown := set(args.case) - {c.name for c in CASES}:
        parser.error(f"unknown case: {', '.join(sorted(unknown))}")
    if args.gate and not args.against:
        parser.error("--gate needs --against")
    params = json.loads(args.param)
    if not isinstance(params, dict):
        parser.error("--param must be a JSON object")

    subject, backend = make_subject(args.profile, args.model, args.endpoint, params)
    stamp = datetime.now(UTC)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    log = RUNS_DIR / f"{stamp:%Y%m%dT%H%M%SZ}-{subject.label.replace(':', '-').replace('/', '-')}.jsonl"
    print(f"{subject.label}: {len(cases)} cases x {args.runs} runs; each run's calls and replies in {log}")
    results = asyncio.run(run_suite(subject, cases, args.runs, log))
    summary = {
        "suite": SUITE_VERSION,
        "date": stamp.isoformat(timespec="seconds"),
        "server_version": _server_version(),
        "commit": _git_commit(),
        "profile": args.profile,
        "model": subject.label,
        "params": params,
        "runs": args.runs,
        **summarize(results, cases),
    }
    if args.speed:
        print("speed baseline...")
        summary["speed"] = speed(backend, subject)

    print(f"\n{'case':24} passed   failures")
    for name, c in summary["cases"].items():
        fails = "; ".join(f"{reason} x{n}" for reason, n in c["fails"].items())
        print(f"{name:24} {c['passed']:>2}/{c['runs']:<4} {fails}")
    timing = summary["timing"]
    print(f"\npassed {summary['passed']}/{summary['total']} ({summary['rate']}%)")
    print(
        f"first answer text, median: tool turns {_ms(timing['tool_turn_first_text_ms']['median'])}, "
        f"plain turns {_ms(timing['plain_turn_first_text_ms']['median'])}; "
        f"model errors {timing['model_errors']}, failed turns {timing['turns_failed']}"
    )
    if "speed" in summary:
        print("speed: " + ", ".join(f"{k} {v}" for k, v in summary["speed"].items()))
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(json.dumps(summary, indent=2) + "\n")
        print(f"saved {args.save}")
    if args.against:
        baseline = json.loads(args.against.read_text())
        lines, problems = compare(summary, baseline)
        print(f"\nagainst {args.against.name} ({baseline.get('model')}):")
        print("\n".join(lines))
        if "speed" in summary and "speed" in baseline:
            for key, now in summary["speed"].items():
                print(f"{'speed ' + key:24} {baseline['speed'].get(key)!s:>9} {now!s:>9}")
        if args.gate and problems:
            print("\nGATE FAILED:\n" + "\n".join(f"- {p}" for p in problems))
            return 1
        if args.gate:
            print("\ngate passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
