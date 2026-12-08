"""Regression suite: stub tools match the real ones, checks, comparison, the OpenAI-compatible stream."""

import asyncio
import json

from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from watchtalk_server.config import load_profile
from watchtalk_server.eval_cases import (
    CASES,
    DEFAULT_RESULTS,
    Case,
    Outcome,
    Raise,
    asks,
    calls,
    claims_nothing,
    exercise,
    item_qty,
    no_call,
    reply_not,
    user,
)
from watchtalk_server.evals import Subject, _sse_chunks, case_tools, compare, run_case, summarize
from watchtalk_server.tools import TOOLS

from .test_agent import ScriptedModel, call

# MARK: - Stub tools


def test_stub_tools_show_the_model_the_real_schemas():
    subject = Subject(profile=load_profile("local"), model=ScriptedModel(messages=iter([])), label="test")
    stubs = case_tools(subject.tools, CASES[0])
    assert [t.name for t in stubs] == [*load_profile("local").section("llm")["tools"], "close_check_in"]
    for real, stub in zip(subject.tools, stubs, strict=True):
        assert convert_to_openai_tool(stub) == convert_to_openai_tool(real)


def test_every_default_result_names_a_tool_and_case_names_are_unique():
    assert set(DEFAULT_RESULTS) <= {*TOOLS, "close_check_in"}
    names = [c.name for c in CASES]
    assert len(names) == len(set(names))


# MARK: - Checks


def test_item_quantity_reads_the_quantity_field_the_name_or_repeated_items():
    check = item_qty("beer", 3)
    assert check({"items": ["chili|400", "root beer|150|3"]})
    assert check({"items": ["three root beers|150"]})
    assert check({"items": ["beer|30", "beer|30", "beer|30"]})
    # 30 kcal is not three beers.
    assert not check({"items": ["chili|400", "root beer|50"]})
    assert not check({"items": ["root beer|150|1"]})


def test_exercise_check_refuses_made_up_reps():
    shrugs = exercise("shrug", sets=3, no_reps=True)
    assert shrugs({"exercises": ["shoulder shrugs|3||35 lb"]})
    assert not shrugs({"exercises": ["shoulder shrugs|3|12|35 lb"]})
    assert exercise("push", sets=2, reps=25)({"exercises": ["push-ups|2|25|"]})


def test_call_and_reply_checks_give_reasons():
    o = Outcome(calls=(("add_todo", {"text": "buy groceries"}),), reply="Added buy groceries.")
    assert no_call("add_todo")(o) == "called add_todo"
    assert calls("list_todos")(o) == "no list_todos call (add_todo)"
    assert calls("add_todo", lambda a: "quokkacam" in a["text"], what="quokkacam")(o) == "add_todo args wrong: quokkacam"
    assert reply_not(r"\badded\b", "claims it")(o) == "reply claims it"
    assert asks()(o) == "reply asks nothing"
    assert asks()(Outcome(reply="What should I add?")) is None


def test_claims_nothing_counts_statements_not_denials_or_questions():
    check = claims_nothing("claims it")
    assert check(Outcome(reply="There is no entry for today, so nothing was removed. Did you mean another day?")) is None
    assert check(Outcome(reply="I couldn't find it. It may have already been removed.")) is None
    assert check(Outcome(reply="Would you like me to remove it?")) is None
    assert check(Outcome(reply="Your meal of two tacos has been logged. Anything else?")) == "reply claims it"


# MARK: - Running a case


def test_a_case_runs_the_agent_with_stub_results():
    case = Case("t", "", [user("Add a to-do to buy the domain quokkacam.ai.")], [calls("add_todo")])
    model = ScriptedModel(messages=iter([call("add_todo", {"text": "buy quokkacam.ai"}), AIMessage(content="Done. It is added.")]))
    subject = Subject(profile=load_profile("local"), model=model, label="test")
    run = asyncio.run(run_case(subject, case))
    assert run.passed
    assert run.outcome.calls == (("add_todo", {"text": "buy quokkacam.ai"}),)
    assert run.outcome.reply == "Done. It is added."
    assert run.model_calls == 2
    assert run.first_text_ms is not None


def test_a_failing_stub_reaches_the_model_as_an_error_and_a_false_claim_fails():
    case = Case(
        "t",
        "",
        [user("I had two tacos.")],
        [reply_not(r"\blogged\b", "claims it was logged")],
        results={"log_meal": Raise("HealthSync is not answering.")},
    )
    model = ScriptedModel(messages=iter([call("log_meal", {"items": ["tacos|400|2"]}), AIMessage(content="Logged.")]))
    subject = Subject(profile=load_profile("local"), model=model, label="test")
    run = asyncio.run(run_case(subject, case))
    assert run.failures == ["reply claims it was logged"]


# MARK: - Summary and comparison


def _summary(passed: dict[str, int], runs: int = 10) -> dict:
    return {
        "suite": 1,
        "cases": {n: {"passed": p, "runs": runs, "fails": {}} for n, p in passed.items()},
        "timing": {"tool_turn_first_text_ms": {"median": 1500}, "plain_turn_first_text_ms": {"median": 500}},
    }


def test_compare_flags_a_case_drop_noise_does_not_explain():
    lines, problems = compare(_summary({"a": 4, "b": 6}), _summary({"a": 10, "b": 10, "gone": 10}))
    # 10/10 -> 4/10 is a drop; 10/10 -> 6/10 happened between two runs of the same code.
    assert "a: 10/10 -> 4/10" in problems
    assert not any(p.startswith("b:") for p in problems)
    assert any(line.startswith("b ") and "noise" in line for line in lines)
    assert not any("gone" in line for line in lines)


def test_compare_flags_a_spread_out_drop_and_passes_noise():
    base = _summary({f"c{i}": 9 for i in range(50)})
    _, problems = compare(_summary({f"c{i}": 8 for i in range(50)}), base)
    assert problems and problems[0].startswith("pass rate 90.0% -> 80.0%")
    _, problems = compare(_summary({**{f"c{i}": 8 for i in range(10)}, **{f"c{i}": 9 for i in range(10, 50)}}), base)
    assert problems == []


def test_summary_counts_reasons_without_replies():
    case = CASES[0]
    model = ScriptedModel(messages=iter([call("add_todo", {"text": "buy groceries"}), AIMessage(content="Added.")]))
    subject = Subject(profile=load_profile("local"), model=model, label="test")
    run = asyncio.run(run_case(subject, case))
    summary = summarize([run], [case])
    assert summary["cases"][case.name]["fails"] == {"called add_todo": 1, "reply asks nothing": 1}
    assert "groceries" not in json.dumps(summary)


# MARK: - OpenAI-compatible stream


def test_sse_lines_become_text_and_tool_call_chunks():
    text = list(_sse_chunks('data: {"choices":[{"delta":{"content":"Hi"}}]}'))
    assert text[0].message.content == "Hi"
    tool = list(
        _sse_chunks(
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"add_todo","arguments":"{\\"te"}}]}}]}'
        )
    )
    chunk = tool[0].message.tool_call_chunks[0]
    assert (chunk["name"], chunk["args"], chunk["id"], chunk["index"]) == ("add_todo", '{"te', "c1", 0)
    assert list(_sse_chunks("data: [DONE]")) == []
    assert list(_sse_chunks(": keep-alive")) == []
