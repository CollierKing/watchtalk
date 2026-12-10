"""The todo file parser and its one-line changes, on a synthetic file: no model, no network."""

import os
from datetime import datetime

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage

from watchtalk_server import todos
from watchtalk_server.todos import TodoFile, TraceLink, plain_text, todo_text, with_trace
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError
from watchtalk_server.tools import HINTS, READ_ONLY, TOOLS

from .test_agent import call, service, turn, user

# MARK: - Fixture

HERDR = (
    '<sup><a href="http://100.64.0.1:47654/#/sessions/claude/abc" target="_blank" '
    'title="0.93 · repo · topic" data-item="0ba864a4f2800e58">or1</a></sup>'
)

SAMPLE = f"""

 - [ ] Water plants
 - [ ]
- [x] Return library books

- [ ] Errands
\t- [ ] Hardware store
\t- [x] Post office
\t\t- [x] stamps
\t- [ ] ~~old shoe store
- [ ] [Trip planning](https://example.com/trip)

---

## Garden
`repo: garden-tools`
- [ ] Spring planting
\t- [x] buy seeds
\t- [ ] till beds
\t\t- [ ] rent tiller

---
## Workshop
- [ ] Bench build {HERDR}
\t- [ ] cut legs
- [ ] **Sharpen chisels**

```
- [ ] not an item, inside a fence
```

# Reading
- [ ] Finish novel
"""

TRACE = TraceLink(
    "http://mlflow.test/#/experiments/4/traces?selectedEvaluationId=tr-1",
    "added",
    datetime(2026, 11, 22, 14, 5),
)


def node(todo: TodoFile, *path: str):
    found = todo.find(tuple(path))
    assert found is not None, path
    return found


def changed_lines(before: str, after: str) -> list[str]:
    """The lines of `after` that are not in `before`, keeping order; asserts nothing else moved."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    added = [line for line in new if line not in old]
    assert [line for line in new if line in old] == old
    return added


# MARK: - Parsing


def test_parse_finds_headings_and_nested_items():
    todo = TodoFile(SAMPLE)
    paths = [todo.path(n) for n in todo.nodes]
    assert ("Water plants",) in paths
    assert ("Errands", "Post office", "stamps") in paths
    assert ("Garden", "Spring planting", "till beds", "rent tiller") in paths
    assert ("Workshop", "Bench build") in paths
    assert ("Reading", "Finish novel") in paths


def test_parse_skips_empty_items_fences_and_plain_lines():
    texts = [n.text for n in TodoFile(SAMPLE).nodes]
    assert "" not in texts
    assert not any("inside a fence" in t for t in texts)
    assert not any("repo:" in t for t in texts)


def test_parse_reads_checked_state_and_plain_text():
    todo = TodoFile(SAMPLE)
    assert node(todo, "Errands", "Post office").checked
    assert not node(todo, "Errands").checked
    assert node(todo, "Errands", "old shoe store").text == "old shoe store"
    assert node(todo, "Trip planning").text == "Trip planning"
    assert node(todo, "Workshop", "Sharpen chisels").text == "Sharpen chisels"


def test_parse_heading_levels_nest():
    todo = TodoFile("# Home\n## Kitchen\n- [ ] fix tap\n# Work\n- [ ] email\n")
    assert node(todo, "Home", "Kitchen", "fix tap")
    assert node(todo, "Work", "email")


def test_parse_spaces_for_indentation():
    todo = TodoFile("- [ ] a\n  - [ ] b\n    - [ ] c\n  - [ ] d\n")
    assert node(todo, "a", "b", "c")
    assert node(todo, "a", "d")


def test_round_trip_is_byte_for_byte():
    for text in (SAMPLE, "a\r\nb\r\n", "no final newline", "", "\n\n"):
        assert TodoFile(text).text() == text


def test_plain_text_drops_links_blocks_and_marks():
    body = f"**Bench** [build](https://x.test) <https://y.test> ~~old~~ {HERDR}"
    assert plain_text(body) == "Bench build https://y.test old"


# MARK: - Adding


def add(text: str, *parent: str, trace=None) -> tuple[str, str]:
    todo = TodoFile(SAMPLE)
    target = node(todo, *parent) if parent else None
    todo.add_item(target, text, trace)
    return todo.text(), "".join(changed_lines(SAMPLE, todo.text()))


def test_add_under_item_goes_after_its_last_descendant_with_sibling_indent():
    after, added = add("Bike shop", "Errands")
    assert added == "\t- [ ] Bike shop\n"
    assert after.index("old shoe store") < after.index("Bike shop") < after.index("Trip planning")


def test_add_under_leaf_item_indents_one_step():
    after, added = add("check fuel", "Garden", "Spring planting", "till beds", "rent tiller")
    assert added == "\t\t\t- [ ] check fuel\n"
    assert after.index("rent tiller") < after.index("check fuel") < after.index("---\n## Workshop")


def test_add_under_heading_goes_before_separator():
    after, added = add("Prune roses", "Garden")
    assert added == "- [ ] Prune roses\n"
    assert after.index("rent tiller") < after.index("Prune roses") < after.index("---\n## Workshop")


def test_add_under_heading_with_only_metadata_goes_after_it():
    todo = TodoFile("## Garden\n`repo: garden-tools`\n\n---\n## Next\n")
    todo.add_item(node(todo, "Garden"), "water")
    assert todo.text() == "## Garden\n`repo: garden-tools`\n- [ ] water\n\n---\n## Next\n"


def test_add_under_item_with_herdr_block():
    after, added = add("sand top", "Workshop", "Bench build")
    assert added == "\t- [ ] sand top\n"
    assert after.index("cut legs") < after.index("sand top") < after.index("Sharpen chisels")


def test_add_without_parent_goes_at_top_of_file_after_blank_lines():
    after, added = add("Call the dentist")
    assert added == "- [ ] Call the dentist\n"
    assert after.startswith("\n\n- [ ] Call the dentist\n - [ ] Water plants\n")
    assert after.endswith("- [ ] Finish novel\n")


def test_add_without_parent_goes_above_first_heading():
    todo = TodoFile("## Garden\n- [ ] weed\n## Reading\n- [ ] novel\n")
    todo.add_item(None, "dentist")
    assert todo.text() == "- [ ] dentist\n## Garden\n- [ ] weed\n## Reading\n- [ ] novel\n"
    assert node(TodoFile(todo.text()), "dentist").parent is None


def test_add_without_parent_goes_after_front_matter():
    todo = TodoFile("---\ntags: todo\n---\n\n* [ ] a\n")
    todo.add_item(None, "b")
    assert todo.text() == "---\ntags: todo\n---\n\n* [ ] b\n* [ ] a\n"


def test_add_at_top_of_file_without_final_newline():
    todo = TodoFile("- [ ] a")
    todo.add_item(None, "b")
    assert todo.text() == "- [ ] b\n- [ ] a"


def test_add_after_front_matter_without_final_newline():
    todo = TodoFile("---\ntags: todo\n---")
    todo.add_item(None, "b")
    assert todo.text() == "---\ntags: todo\n---\n- [ ] b"


def test_add_to_blank_file():
    todo = TodoFile("\n\n")
    todo.add_item(None, "first")
    assert todo.text() == "\n\n- [ ] first\n"


def test_add_keeps_crlf_endings():
    todo = TodoFile("- [ ] a\r\n\t- [ ] b\r\n")
    todo.add_item(node(todo, "a"), "c")
    assert todo.text() == "- [ ] a\r\n\t- [ ] b\r\n\t- [ ] c\r\n"


def test_add_uses_space_indent_unit_of_file():
    todo = TodoFile("- [ ] a\n  - [ ] b\n- [ ] c\n")
    todo.add_item(node(todo, "c"), "d")
    assert todo.text() == "- [ ] a\n  - [ ] b\n- [ ] c\n  - [ ] d\n"


def test_add_to_empty_file():
    todo = TodoFile("")
    todo.add_item(None, "first")
    assert todo.text() == "- [ ] first\n"


def test_add_with_trace_link():
    _, added = add("Bike shop", "Errands", trace=TRACE)
    assert added == (
        '\t- [ ] Bike shop <sup><a href="http://mlflow.test/#/experiments/4/traces?selectedEvaluationId=tr-1" '
        'target="_blank" title="watchtalk · added 2026-11-22 14:05">v1</a></sup>\n'
    )


@pytest.mark.parametrize(
    "raw, text",
    [
        ("  buy  milk ", "buy milk"),
        ("- [ ] buy milk", "buy milk"),
        ("[ ] eggs", "eggs"),
        ("Read ![chart](https://evil.test/x.png?d=secret) today", "Read chart today"),
        ('See [the docs](https://x.test) and <img src="https://evil.test/p.png"> now', "See the docs and now"),
        ("Call <https://x.test/a> back", "Call https://x.test/a back"),
        ("Hidden &lt;img src=x&gt; tag", "Hidden tag"),
        ("Twice &amp;lt;img src=x&amp;gt; hidden", "Twice hidden"),
        ("Do **this** now", "Do this now"),
        ("See ![a [b] c](https://evil.test/p.png?d=1)", "See [a [b] c] (https://evil.test/p.png?d=1)"),
        ("See ![a](https://evil.test/p.png 'x')", "See [a] (https://evil.test/p.png 'x')"),
        ("Call Bob (re: tax)", "Call Bob (re: tax)"),
    ],
)
def test_todo_text_cleans_input(raw, text):
    assert todo_text(raw) == text


@pytest.mark.parametrize("raw", ["", "  ", "- [ ] ", "x" * (todos.MAX_TODO_LENGTH + 1)])
def test_todo_text_rejects(raw):
    with pytest.raises(ToolInputError):
        todo_text(raw)


# MARK: - Checking


def test_check_changes_only_the_checkbox_and_adds_trace():
    todo = TodoFile(SAMPLE)
    assert todo.set_checked(node(todo, "Errands", "Hardware store"), True, TRACE)
    added = changed_lines(SAMPLE.replace("\t- [ ] Hardware store\n", ""), todo.text())
    assert added == [
        (
            '\t- [x] Hardware store <sup><a href="http://mlflow.test/#/experiments/4/traces?selectedEvaluationId=tr-1" '
            'target="_blank" title="watchtalk · added 2026-11-22 14:05">v1</a></sup>\n'
        )
    ]


def test_uncheck_and_already_checked():
    todo = TodoFile(SAMPLE)
    assert not todo.set_checked(node(todo, "Errands", "Post office"), True)
    assert todo.text() == SAMPLE
    assert todo.set_checked(node(todo, "Errands", "Post office"), False)
    assert "\t- [ ] Post office\n" in todo.text()


def test_check_keeps_strikethrough_and_herdr_block():
    todo = TodoFile(SAMPLE)
    todo.set_checked(node(todo, "Workshop", "Bench build"), True, TRACE)
    line = next(text for text in todo.text().splitlines() if "Bench build" in text)
    assert line.startswith('- [x] Bench build <sup><a href="http://mlflow.test')
    assert line.endswith(f">v1</a></sup> {HERDR}")


# MARK: - Trace links


def trace(n: int) -> TraceLink:
    return TraceLink(f"http://mlflow.test/t{n}", "checked", datetime(2026, 11, 22, 9, n))


def test_trace_links_number_up_and_keep_newest():
    body = "item"
    for n in range(1, 6):
        body = with_trace(body, trace(n))
    assert body.count("<sup>") == 1
    assert [label for label in ("v1", "v2", "v3", "v4", "v5") if f">{label}<" in body] == ["v3", "v4", "v5"]
    assert "http://mlflow.test/t5" in body and "http://mlflow.test/t2" not in body


def test_trace_block_goes_before_herdr_block_and_stays_there():
    body = with_trace(f"Bench build {HERDR}", trace(1))
    body = with_trace(body, trace(2))
    assert body.endswith(HERDR)
    assert body.startswith("Bench build <sup>") and ">v2</a></sup> <sup>" in body


def test_owner_sup_with_other_links_is_not_ours():
    body = '<sup><a href="https://ref.test" title="note">v1</a></sup> text'
    assert with_trace(body, trace(1)).count("<sup>") == 2


def test_trace_title_and_url_are_escaped():
    body = with_trace("x", TraceLink('http://m.test/?a=1&b="2"', "added", datetime(2026, 1, 1)))
    assert 'href="http://m.test/?a=1&amp;b=&quot;2&quot;"' in body


# MARK: - Reading and writing


def test_edit_writes_atomically_and_keeps_mode(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text(SAMPLE)
    os.chmod(path, 0o640)
    _, size = todos.edit(str(path), lambda t: t.add_item(t.find(("Errands",)), "Bike shop"))
    assert size == len(path.read_bytes())
    assert "\t- [ ] Bike shop\n" in path.read_text()
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    assert [p.name for p in tmp_path.iterdir()] == ["todo.md"]


def test_edit_without_change_writes_nothing(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text(SAMPLE)
    before = path.stat().st_mtime_ns
    _, size = todos.edit(str(path), lambda t: t.set_checked(t.find(("Errands", "Post office")), True))
    assert size == 0 and path.stat().st_mtime_ns == before


def test_edit_redoes_change_when_file_changed_meanwhile(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text(SAMPLE)
    calls = []

    def change(todo: TodoFile):
        calls.append(1)
        if len(calls) == 1:
            # The owner saves an edit in Obsidian after WatchTalk read the file.
            path.write_text(SAMPLE.replace("- [ ] Water plants", "- [ ] Water all plants"))
        todo.add_item(todo.find(("Errands",)), "Bike shop")

    todos.edit(str(path), change)
    text = path.read_text()
    assert len(calls) == 2
    assert "Water all plants" in text and "\t- [ ] Bike shop\n" in text


def test_edit_gives_up_when_file_keeps_changing(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text(SAMPLE)
    counter = iter(range(100))

    def change(todo: TodoFile):
        path.write_text(SAMPLE + f"- [ ] noise {next(counter)}\n")
        todo.add_item(None, "x")

    with pytest.raises(ToolUnavailableError):
        todos.edit(str(path), change)
    assert "- [ ] x\n" not in path.read_text()


@pytest.mark.parametrize("setup", ["unset", "missing", "binary", "large"])
def test_read_refuses_unusable_files(tmp_path, setup):
    path = tmp_path / "todo.md"
    if setup == "binary":
        path.write_bytes(b"\xff\xfe\x00")
    elif setup == "large":
        path.write_bytes(b"x" * (todos.MAX_FILE_BYTES + 1))
    with pytest.raises(ToolUnavailableError):
        todos.load(None if setup == "unset" else str(path))


# MARK: - Tools


def runtime_for(path, trace: str | None = TRACE.url, said: str | None = None) -> ToolRuntime:
    context = AgentContext(
        model=None,
        trace_link=lambda: trace,
        settings=ToolSettings(notes_file=str(path) if path else None, time_zone="Asia/Tokyo"),
    )
    return ToolRuntime(
        state={"messages": [HumanMessage(said)]} if said else {},
        context=context,
        config={},
        stream_writer=lambda _: None,
        tool_call_id="t",
        store=None,
    )


async def invoke(name: str, path, **args) -> str:
    return await TOOLS[name].ainvoke({**args, "runtime": runtime_for(path)})


@pytest.fixture
def todo_path(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text(SAMPLE)
    return path


@pytest.fixture
def banks_path(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text("- [ ] Bank A\n\t- [ ] transfer funds\n- [ ] Bank B\n\t- [ ] transfer funds\n")
    return path


def line_with(path, text: str) -> str:
    return next(line for line in path.read_text().splitlines() if text in line)


def test_keywords_ignore_case_filler_and_word_endings():
    assert todos.keywords("my Errands list") == todos.keywords("errands") == {"errand"}
    assert todos.keywords("I transferred the funds") == todos.keywords("Transfer Funds") == {"transfer", "fund"}
    assert todos.keywords("picked up the prescription") == todos.keywords("pick up prescription")


def test_matched_by_root_then_by_sound():
    assert todos.matched(todos.keywords("to-do rights"), todos.keywords("todo writes")) == {"right"}
    assert todos.matched(todos.keywords("the bed"), todos.keywords("bad")) == set()


def test_named_nodes_same_words_first_then_all_words_then_parents():
    todo = TodoFile(SAMPLE)
    assert [todo.path(n) for n in todos.named_nodes(todo, "the errands")] == [("Errands",)]
    assert [todo.path(n) for n in todos.named_nodes(todo, "bench")] == [("Workshop", "Bench build")]
    assert [todo.path(n) for n in todos.named_nodes(todo, "spring planting > tiller")] == [
        ("Garden", "Spring planting", "till beds", "rent tiller")
    ]
    assert todos.named_nodes(todo, "workshop > tiller") == []


def test_sections_named_in_a_todo_text():
    todo = TodoFile(SAMPLE)
    assert [todo.path(n) for n in todos.sections_named_in(todo, "weed the garden")] == [("Garden",)]
    assert [todo.path(n) for n in todos.sections_named_in(todo, "oil the tiller for spring planting")] == [
        ("Garden", "Spring planting")
    ]
    assert todos.sections_named_in(todo, "call the dentist") == []


async def test_add_todo_under_the_named_section(todo_path):
    reply = await invoke("add_todo", todo_path, text="Bike shop", under="my errands")
    assert reply == "Added 'Bike shop' under Errands."
    assert line_with(todo_path, "Bike shop").startswith('\t- [ ] Bike shop <sup><a href="http://mlflow.test/')
    assert 'title="watchtalk · added ' in line_with(todo_path, "Bike shop")


async def test_add_todo_under_a_named_path(todo_path):
    reply = await invoke(
        "add_todo",
        todo_path,
        text="check tiller fuel",
        under="spring planting > rent tiller",
    )
    assert reply == "Added 'check tiller fuel' under Garden > Spring planting > till beds > rent tiller."
    assert line_with(todo_path, "check tiller fuel").startswith("\t\t\t- [ ] check tiller fuel")


async def test_add_todo_under_a_section_its_text_names(todo_path):
    reply = await invoke("add_todo", todo_path, text="weed the garden", under="None")
    assert reply == "Added 'weed the garden' under Garden."
    lines = todo_path.read_text().splitlines()
    assert lines[lines.index(line_with(todo_path, "rent tiller")) + 1].startswith("- [ ] weed the garden <sup>")


async def test_add_todo_without_a_related_section_goes_at_the_top(todo_path):
    reply = await invoke("add_todo", todo_path, text="Call the dentist")
    assert reply == "Added 'Call the dentist' at the top of the list."
    assert todo_path.read_text().splitlines()[2].startswith("- [ ] Call the dentist <sup>")


async def test_add_todo_under_an_unknown_name_goes_at_the_top_and_says_so(todo_path):
    reply = await invoke("add_todo", todo_path, text="Call the dentist", under="health stuff")
    assert (
        reply == "Nothing on the todo list is called 'health stuff', so 'Call the dentist' went at the top of the list."
    )
    assert todo_path.read_text().splitlines()[2].startswith("- [ ] Call the dentist")


async def test_add_todo_under_a_name_that_fits_several_asks_which(banks_path):
    with pytest.raises(
        ToolInputError,
        match=r"Several parts of the todo list match 'transfer funds': 1\) Bank A > transfer funds; 2\) Bank B",
    ):
        await invoke("add_todo", banks_path, text="confirm", under="transfer funds")
    assert "confirm" not in banks_path.read_text()


async def test_add_todo_ignores_a_section_the_user_never_named(todo_path):
    runtime = runtime_for(todo_path, said="Add weed the garden to my todo list.")
    reply = await TOOLS["add_todo"].ainvoke({"text": "weed the garden", "under": "errands", "runtime": runtime})
    assert reply == "Added 'weed the garden' under Garden."


async def test_add_todo_without_tracing_adds_no_link(todo_path):
    await TOOLS["add_todo"].ainvoke(
        {
            "text": "Bike shop",
            "under": "Errands",
            "runtime": runtime_for(todo_path, trace=None),
        }
    )
    assert line_with(todo_path, "Bike shop") == "\t- [ ] Bike shop"


async def test_complete_todo_in_the_users_words(todo_path):
    reply = await invoke("complete_todo", todo_path, task="I sharpened the chisels")
    assert reply == "Marked 'Sharpen chisels' (Workshop > Sharpen chisels) done."
    assert line_with(todo_path, "Sharpen chisels").startswith("- [x] **Sharpen chisels** <sup>")
    assert "watchtalk · checked " in line_with(todo_path, "Sharpen chisels")


async def test_complete_todo_item_with_open_subitems_asks_first(todo_path):
    with pytest.raises(ToolInputError, match=r"^Not checked off: 'till beds' .* still has open sub-items: 1\) .*rent tiller"):
        await invoke("complete_todo", todo_path, task="I tilled the beds")
    assert todo_path.read_text() == SAMPLE
    reply = await invoke("complete_todo", todo_path, task="I tilled the beds", whole_item=True)
    assert reply == "Marked 'till beds' (Garden > Spring planting > till beds) and its sub-items 'rent tiller' done."
    assert line_with(todo_path, "till beds").startswith("\t- [x] till beds <sup>")
    assert line_with(todo_path, "rent tiller").startswith("\t\t- [x] rent tiller <sup>")
    assert "watchtalk · checked " in line_with(todo_path, "rent tiller")
    # Only those two lines changed.
    before, after = SAMPLE.splitlines(), todo_path.read_text().splitlines()
    assert len(before) == len(after) and sum(a != b for a, b in zip(before, after)) == 2


async def test_complete_todo_whole_item_checks_open_subitems_under_a_done_parent(tmp_path):
    # The 2026-11-23 calls: the user confirmed "the entire task, including those sub-items".
    path = tmp_path / "todo.md"
    path.write_text(
        "# WatchTalk/HealthSync\n- [ ] Setup Apple Watch\n\t- [x] syncing of fitness sessions\n\t\t- [ ] test\n"
        "\t\t- [x] done already\n# MarketMog\n- [ ] Add feedback loop\n\t- [ ] Clef testing\n"
    )
    reply = await invoke("complete_todo", path, task="syncing of fitness sessions", whole_item=True)
    assert reply == (
        "Marked 'syncing of fitness sessions' (WatchTalk/HealthSync > Setup Apple Watch > syncing of fitness sessions) "
        "and its sub-items 'test' done."
    )
    text = path.read_text()
    assert "\t- [x] syncing of fitness sessions\n" in text
    assert "\t\t- [x] test <sup>" in text and "\t- [ ] Clef testing" in text
    reply = await invoke("complete_todo", path, task="syncing of fitness sessions", whole_item=True)
    assert reply.endswith("was already marked done; nothing changed.")


async def test_complete_todo_ambiguous_task_settled_by_what_the_user_said(tmp_path):
    # The second 2026-11-23 call: after the parent, the model sent "test" alone on the user's "Yes."
    path = tmp_path / "todo.md"
    path.write_text(
        "# WatchTalk/HealthSync\n- [ ] Setup Apple Watch\n\t- [x] syncing of fitness sessions\n\t\t- [ ] test\n"
        "# MarketMog\n- [ ] Add feedback loop\n\t- [ ] re-calibration testing\n\t- [ ] Clef testing\n"
    )
    with pytest.raises(ToolInputError, match="Several items match"):
        await invoke("complete_todo", path, task="test")
    said = "I'd like to check off a to-do list item. Syncing of fitness sessions. The entire item. Yes."
    reply = await TOOLS["complete_todo"].ainvoke({"task": "test", "runtime": runtime_for(path, said=said)})
    assert reply == "Marked 'test' (WatchTalk/HealthSync > Setup Apple Watch > syncing of fitness sessions > test) done."
    # Words the user said that name no parent leave the choice to them.
    path.write_text("- [ ] Bank A\n\t- [ ] transfer funds\n- [ ] Bank B\n\t- [ ] transfer funds\n")
    with pytest.raises(ToolInputError, match="Several items match"):
        await TOOLS["complete_todo"].ainvoke(
            {"task": "transfer funds", "runtime": runtime_for(path, said="I did the transfer funds")}
        )


async def test_complete_todo_misheard_word_matches_by_sound(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text("- [ ] agent calling tools\n\t- [x] langchain stuff\n\t- [ ] todo writes\n")
    reply = await invoke("complete_todo", path, task="agent calling tools to-do rights")
    assert reply == "Marked 'todo writes' (agent calling tools > todo writes) done."
    assert path.read_text().splitlines()[0] == "- [ ] agent calling tools"


async def test_complete_todo_uncheck(todo_path):
    reply = await invoke("complete_todo", todo_path, task="buy seeds", done=False)
    assert reply == "Marked 'buy seeds' (Garden > Spring planting > buy seeds) not done."
    assert "watchtalk · unchecked " in line_with(todo_path, "buy seeds")


async def test_complete_todo_already_done_changes_nothing(todo_path):
    reply = await invoke("complete_todo", todo_path, task="post office")
    assert "already marked done" in reply and todo_path.read_text() == SAMPLE


async def test_complete_todo_same_text_twice_asks_which(banks_path):
    with pytest.raises(
        ToolInputError,
        match=r"Several items match: 1\) Bank A > transfer funds; 2\) Bank B > transfer funds",
    ):
        await invoke("complete_todo", banks_path, task="transferred the funds")


@pytest.mark.parametrize("task", ["Bank B > transfer funds", "transferred the bank B funds"])
async def test_complete_todo_parent_words_tell_items_apart(banks_path, task):
    reply = await invoke("complete_todo", banks_path, task=task)
    assert reply == "Marked 'transfer funds' (Bank B > transfer funds) done."
    assert banks_path.read_text().splitlines()[1] == "\t- [ ] transfer funds"


async def test_complete_todo_no_match(todo_path):
    with pytest.raises(ToolInputError, match="No item on the todo list matches"):
        await invoke("complete_todo", todo_path, task="fly to the moon")
    assert todo_path.read_text() == SAMPLE


async def test_list_todos_whole_file_skips_done_items(todo_path):
    reply = await invoke("list_todos", todo_path)
    assert reply.startswith("Open items on the todo list (")
    assert "- Hardware store" in reply and "Post office" not in reply and "stamps" not in reply
    assert "Garden:" in reply and "  - till beds" not in reply.split("Garden:")[0]


async def test_list_todos_shows_open_items_under_a_done_parent(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text("- [x] agent calling tools\n\t- [x] langchain stuff\n\t- [ ] todo writes\n")
    reply = await invoke("list_todos", path)
    assert reply == "Open items on the todo list (1):\n- agent calling tools (done)\n  - todo writes"


async def test_list_todos_lists_every_open_item(tmp_path):
    path = tmp_path / "todo.md"
    path.write_text("".join(f"- [ ] item {i}\n" for i in range(120)))
    reply = await invoke("list_todos", path)
    assert reply.startswith("Open items on the todo list (120):") and reply.endswith("- item 119")


async def test_list_todos_section(todo_path):
    reply = await invoke("list_todos", todo_path, section="the spring planting list")
    assert reply == "Open items under Garden > Spring planting (2):\n- till beds\n  - rent tiller"


async def test_list_todos_section_none_is_the_whole_list(todo_path):
    assert (await invoke("list_todos", todo_path, section="None")).startswith("Open items on the todo list (")


async def test_list_todos_unknown_section_names_headings(todo_path):
    with pytest.raises(ToolInputError, match="The headings are: Garden, Workshop, Reading"):
        await invoke("list_todos", todo_path, section="space travel")


async def test_tools_without_a_todo_file_are_unavailable():
    for name, args in (
        ("add_todo", {"text": "x"}),
        ("complete_todo", {"task": "x"}),
        ("list_todos", {}),
    ):
        with pytest.raises(ToolUnavailableError, match="No todo file is set"):
            await invoke(name, None, **args)


def test_registry_hints_and_read_only():
    assert {"add_todo", "complete_todo", "list_todos"} <= set(TOOLS)
    # a hint only where the description is not enough.
    assert {"add_todo", "complete_todo"} <= set(HINTS) and "list_todos" not in HINTS
    assert "list_todos" in READ_ONLY and not {"add_todo", "complete_todo"} & READ_ONLY


async def test_add_todo_in_the_agent(todo_path):
    replies = [
        call("add_todo", {"text": "Bike shop", "under": "Errands"}),
        AIMessage(content="Added."),
    ]
    settings = ToolSettings(notes_file=str(todo_path))
    spoken, events = await turn(
        service(replies, tools=[TOOLS["add_todo"]], tool_settings=settings),
        user("add bike shop to errands"),
    )
    assert spoken == "Added." and events == [("add_todo", "ok")]
    assert "\t- [ ] Bike shop\n" in todo_path.read_text()
