"""Chat with the agent in the web app, in threads: the store, turns, summaries, contents and the API.
No Ollama."""

import asyncio
import json
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from watchtalk_server.agent import NO_ANSWER_LINE, OPENING_HINT
from watchtalk_server.app import create_app
from watchtalk_server.chat import (
    QUIET_MS,
    RESULT_HINT,
    AgentParts,
    Chat,
    ChatBusy,
    ThreadNotFound,
    ThreadOnCall,
    contents,
    transcript,
    SUMMARY_INPUT_CHARS,
)
from watchtalk_server.chat_store import MATCH_END, MATCH_START, ChatStore, Step, fts_query
from watchtalk_server.config import load_settings
from watchtalk_server.tool_settings import ToolSettingsStore

from .test_agent import FailingModel, ScriptedModel, call
from .test_settings import BASE_ENV, BASE_URL

MINUTE = 60_000
T0 = 1_764_800_000_000  # 2025-12-03 22:13:20 UTC

# MARK: - Fixtures


@tool
async def log_meal(items: list[str]) -> str:
    """Logs a meal."""
    return f"Logged {', '.join(items)}."


@tool
async def slow_lookup() -> str:
    """Takes a while."""
    await asyncio.sleep(30)
    return "never"


class Clock:
    def __init__(self, ms: int = T0):
        self.ms = ms

    def __call__(self) -> float:
        return self.ms / 1000


def make_chat(
    tmp_path, replies, tools=(log_meal,), model_class=ScriptedModel, clock=None, call_active=lambda: False,
    call_threads=dict,
):
    model = model_class(messages=iter(replies))
    parts = AgentParts(
        model=model, tools=list(tools), hints=[], read_only=set(), tool_timeout_seconds=5, max_model_calls=4
    )
    settings = ToolSettingsStore(tmp_path / "settings.local.json", [t.name for t in tools])
    store = ChatStore(tmp_path / "chat.sqlite3")
    return Chat(
        store, settings, lambda _s: parts, call_active=call_active, call_threads=call_threads, prompt="Be brief.",
        clock=clock or Clock(),
    )  # fmt: skip


async def run_turn(chat: Chat, text: str, thread_id: int | None = None) -> list[tuple[str, dict]]:
    run = await chat.send(text, thread_id)
    return [event async for event in run.follow() if event[0] != "ping"]


def thread_with(store: ChatStore, *texts: str, at: int = T0, origin: str = "chat") -> int:
    thread = store.create_thread(origin, at)
    for i, text in enumerate(texts):
        store.add_message(thread, "user" if i % 2 == 0 else "assistant", text, at + i, source="typed")
    return thread


# MARK: - Store


def test_messages_go_into_their_thread(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    a = thread_with(store, "one", "two", at=T0)
    b = thread_with(store, "three", at=T0 + MINUTE)
    store.add_message(a, "event", "call_started", T0 + 2 * MINUTE, meta={"session_id": "s1"})
    assert [t.id for t in store.threads()] == [a, b]  # the most recently active first
    first = store.thread(a)
    assert (first.count, first.opening, first.updated_ms) == (2, "one", T0 + 2 * MINUTE)  # events do not count
    assert [m["text"] for m in store.page(b)["messages"]] == ["three"]
    assert store.page(a)["messages"][-1]["meta"] == {"session_id": "s1"}
    assert store.thread_for("session_id", "s1") == a
    assert store.newest_thread() == a
    assert store.thread(99) is None


def test_the_database_is_owner_only(tmp_path):
    path = tmp_path / "chat.sqlite3"
    path.write_bytes(b"")
    path.chmod(0o644)  # a database made before the store narrowed its mode
    store = ChatStore(path)
    thread_with(store, "one", at=T0)
    for name in (path, tmp_path / "chat.sqlite3-wal", tmp_path / "chat.sqlite3-shm"):
        assert name.stat().st_mode & 0o777 == 0o600, name


def test_a_summarized_thread_is_due_again_when_it_goes_on(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    thread = thread_with(store, "one")
    store.save_summary(thread, "Title", "Summary.")
    assert store.threads_due(T0 + QUIET_MS + 1, QUIET_MS, 3) == []
    store.add_message(thread, "user", "two", T0 + 5, source="typed")
    (due,) = store.threads_due(T0 + QUIET_MS + 10, QUIET_MS, 3)
    assert (due.id, due.title) == (thread, "Title")


def test_pages_go_back_forward_and_around(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    thread = store.create_thread("chat", T0)
    other = thread_with(store, "elsewhere")
    ids = [store.add_message(thread, "user", f"m{i}", T0 + i)["id"] for i in range(10)]
    latest = store.page(thread, limit=4)
    assert [m["id"] for m in latest["messages"]] == ids[6:]
    assert (latest["has_older"], latest["has_newer"]) == (True, False)
    older = store.page(thread, before=ids[6], limit=4)
    assert [m["id"] for m in older["messages"]] == ids[2:6]
    newer = store.page(thread, after=ids[2], limit=3)
    assert [m["id"] for m in newer["messages"]] == ids[3:6]
    around = store.page(thread, around=ids[5], limit=4)
    assert [m["id"] for m in around["messages"]] == ids[3:7]
    assert (around["has_older"], around["has_newer"]) == (True, True)
    assert store.page(thread, limit=4, before=ids[0]) == {"messages": [], "has_older": False, "has_newer": False}
    assert [m["text"] for m in store.page(other)["messages"]] == ["elsewhere"]


def test_search_matches_word_prefixes_in_every_thread_newest_first(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    a = thread_with(store, "Log my breakfast: oatmeal", "Breakfast is logged.")
    b = thread_with(store, "What's the weather?")
    store.add_message(b, "event", "breakfast", T0 + 9)  # events are not searched
    hits = store.search("break", 10)
    assert [(h["role"], h["thread_id"]) for h in hits] == [("assistant", a), ("user", a)]
    assert f"{MATCH_START}Breakfast{MATCH_END}" in hits[0]["snippet"]
    assert store.search('"weath', 10)[0]["thread_id"] == b  # FTS5 syntax in the query is not syntax
    assert store.search("AND OR NOT ( *", 10) == []
    assert store.search("", 10) == []


def test_fts_query_quotes_every_word():
    assert fts_query('meal "x" OR') == '"meal"* "x"* "OR"*'


def test_history_keeps_the_newest_turns_within_the_budget(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    thread = store.create_thread("chat", T0)
    other = thread_with(store, "another thread")
    for i in range(3):
        turn = store.start_turn(thread, T0 + i)
        store.add_message(thread, "user", f"question {i}", T0 + i, turn, "typed")
        exchange = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "log_meal", "arguments": "{}"}}
            ]},
            {"role": "tool", "content": "done", "tool_call_id": f"c{i}"},
        ] if i == 2 else []  # fmt: skip
        store.finish_turn(turn, T0 + i, "answered", {}, None, exchange, [])
        store.add_message(thread, "assistant", f"answer {i}", T0 + i, turn, "typed")
    unfinished = store.start_turn(thread, T0 + 9)
    store.add_message(thread, "user", "still running", T0 + 9, unfinished, "typed")
    messages = store.history(thread, 10_000, 40)
    assert [type(m).__name__ for m in messages] == [
        "HumanMessage", "AIMessage", "HumanMessage", "AIMessage", "HumanMessage", "AIMessage", "ToolMessage",
        "AIMessage",
    ]  # fmt: skip
    assert messages[-3].tool_calls[0]["name"] == "log_meal"
    assert [m.content for m in store.history(thread, 40, 40) if isinstance(m, HumanMessage)] == ["question 2"]
    assert len(store.history(thread, 10_000, 1)) == 4
    assert [m.content for m in store.history(other, 10_000, 40)] == ["another thread"]


def test_history_keeps_what_watchtalk_said_unasked(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    thread = store.create_thread("voicemail", T0)
    store.add_message(thread, "event", "missed_call", T0)
    store.add_message(thread, "assistant", "Lunch is at noon.", T0, source="voicemail")
    turn = store.start_turn(thread, T0 + 1)
    store.add_message(thread, "user", "Thanks", T0 + 1, turn, "spoken")
    store.finish_turn(turn, T0 + 2, "answered", {}, None, [], [])
    store.add_message(thread, "assistant", "Sure.", T0 + 2, turn, "spoken")
    assert [(type(m).__name__, m.content) for m in store.history(thread, 10_000, 40)] == [
        ("AIMessage", "Lunch is at noon."), ("HumanMessage", "Thanks"), ("AIMessage", "Sure."),
    ]  # fmt: skip


def test_turn_steps_come_back_with_the_reply(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    thread = store.create_thread("chat", T0)
    turn = store.start_turn(thread, T0)
    store.add_message(thread, "user", "log oats", T0, turn, "typed")
    steps = [
        Step(1, "model", "model", outcome="ok", ms=900, stats={"ttft_ms": 400}),
        Step(2, "tool", "log_meal", args={"items": ["oats"]}, result="Logged oats.", outcome="ok", ms=80),
    ]
    store.finish_turn(turn, T0 + 2000, "answered", {"model_calls": 2}, "http://trace", [], steps)
    store.add_message(thread, "assistant", "Logged.", T0 + 2000, turn, "typed")
    user, reply = store.page(thread)["messages"]
    assert user["turn"] is None
    assert reply["turn"]["ms"] == 2000
    assert reply["turn"]["trace"] == "http://trace"
    assert reply["turn"]["steps"][1] == {
        "seq": 2, "kind": "tool", "name": "log_meal", "args": {"items": ["oats"]}, "result": "Logged oats.",
        "outcome": "ok", "ms": 80, "stats": None,
    }  # fmt: skip


def test_a_restart_closes_unfinished_turns(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    store.start_turn(store.create_thread("chat", T0), T0)
    assert store.close_unfinished_turns(T0 + 1) == 1
    assert store.close_unfinished_turns(T0 + 2) == 0


def test_the_file_is_made_on_first_use(tmp_path):
    path = tmp_path / "state" / "chat.sqlite3"
    store = ChatStore(path)
    assert not path.exists()
    store.threads()
    assert path.exists()


def test_the_one_thread_of_version_1_becomes_a_thread_per_segment(tmp_path):
    import sqlite3

    path = tmp_path / "chat.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(V1_SCHEMA)
    db.executescript(
        "INSERT INTO segments VALUES (1, 1, 2, 1000, 2000, 2, 'Breakfast', 'Logged oats.', 'done', 0);"
        "INSERT INTO segments VALUES (2, 3, 3, 9000, 9000, 1, NULL, NULL, 'open', 0);"
        "INSERT INTO turns (id, started_ms, ended_ms, outcome, stats, exchange) VALUES (1, 1000, 2000, 'answered', '{}', '[]');"
        "INSERT INTO messages VALUES (1, 1000, 'user', 'I had oatmeal', 1, 1);"
        "INSERT INTO messages VALUES (2, 2000, 'assistant', 'Logged.', 1, 1);"
        "INSERT INTO messages VALUES (3, 9000, 'user', 'Weather?', NULL, 2);"
        "PRAGMA user_version=1;"
    )
    db.close()
    store = ChatStore(path)
    first, second = sorted(store.threads(), key=lambda t: t.id)
    assert (first.origin, first.title, first.count, second.count) == ("chat", "Breakfast", 2, 1)
    assert [m["text"] for m in store.page(first.id)["messages"]] == ["I had oatmeal", "Logged."]
    assert store.search("oat", 5)[0]["thread_id"] == first.id
    assert store.matching_threads("oats") == [first.id]
    assert [m.content for m in store.history(first.id, 10_000, 10)] == ["I had oatmeal", "Logged."]
    store.add_message(second.id, "event", "call_started", 9500)  # the new role is allowed


V1_SCHEMA = """
CREATE TABLE segments (id INTEGER PRIMARY KEY, first_id INTEGER NOT NULL, last_id INTEGER NOT NULL,
    started_ms INTEGER NOT NULL, ended_ms INTEGER NOT NULL, count INTEGER NOT NULL, title TEXT, summary TEXT,
    status TEXT NOT NULL DEFAULT 'open', attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')), text TEXT NOT NULL, turn_id INTEGER,
    segment_id INTEGER NOT NULL REFERENCES segments(id));
CREATE TABLE turns (id INTEGER PRIMARY KEY, started_ms INTEGER NOT NULL, ended_ms INTEGER, outcome TEXT,
    stats TEXT, trace TEXT, exchange TEXT);
CREATE TABLE steps (turn_id INTEGER NOT NULL REFERENCES turns(id), seq INTEGER NOT NULL, kind TEXT NOT NULL,
    name TEXT NOT NULL, args TEXT, result TEXT, outcome TEXT, ms INTEGER, stats TEXT, PRIMARY KEY (turn_id, seq));
CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE VIRTUAL TABLE segments_fts USING fts5(title, summary, content='segments', content_rowid='id',
    tokenize='porter unicode61');
"""


# MARK: - Turns


async def test_a_tool_turn_streams_its_steps_and_saves_the_reply(tmp_path):
    chat = make_chat(tmp_path, [call("log_meal", {"items": ["oats"]}), AIMessage(content="Oats are logged.")])
    events = await run_turn(chat, "I had oats")
    names = [name for name, _ in events]
    assert names[0] == "user" and names[-1] == "done"
    assert "text" in names
    steps = {}
    for name, data in events:
        if name == "step":
            steps[data["seq"]] = data
    assert [(s["kind"], s["name"], s["outcome"]) for s in steps.values()] == [
        ("model", "model", "ok"), ("tool", "log_meal", "ok"), ("model", "model", "ok"),
    ]  # fmt: skip
    tool_step = steps[2]
    assert tool_step["args"] == {"items": ["oats"]}
    assert tool_step["result"] == "Logged oats."  # as the tool gave it, without the hint
    reply = events[-1][1]["message"]
    assert reply["text"] == "Oats are logged."
    assert reply["turn"]["outcome"] == "answered"
    stats = reply["turn"]["stats"]
    assert (stats["model_calls"], stats["tool_calls"]) == (2, 1)
    assert "first_text_ms" in stats and "ms" in stats
    assert len(reply["turn"]["steps"]) == 3
    assert chat.running is None


async def test_the_next_turn_sees_the_tool_exchange_with_the_chat_hint(tmp_path):
    seen = []

    class Recording(ScriptedModel):
        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            seen.append(messages)
            yield from super()._stream(messages, stop, run_manager, **kwargs)

    chat = make_chat(
        tmp_path,
        [call("log_meal", {"items": ["oats"]}), AIMessage(content="Logged."), AIMessage(content="You had oats.")],
        model_class=Recording,
    )
    events = await run_turn(chat, "I had oats")
    await run_turn(chat, "What did I have?", events[0][1]["message"]["thread_id"])
    last = seen[-1]
    results = [m for m in last if isinstance(m, ToolMessage)]
    assert results and results[0].content.startswith("Logged oats.")
    assert RESULT_HINT in results[0].content and OPENING_HINT not in results[0].content
    assert [m.content for m in last if isinstance(m, HumanMessage)] == ["I had oats", "What did I have?"]
    assert last[0].content.startswith("Be brief.")


async def test_a_message_without_a_thread_starts_one_and_the_next_goes_on_in_it(tmp_path):
    chat = make_chat(tmp_path, [AIMessage(content="Hi."), AIMessage(content="Again.")])
    first = await run_turn(chat, "hello")
    thread = first[0][1]["message"]["thread_id"]
    await run_turn(chat, "more", thread)
    assert [m["text"] for m in chat.store.page(thread)["messages"]] == ["hello", "Hi.", "more", "Again."]
    assert len(chat.store.threads()) == 1
    with pytest.raises(ThreadNotFound):
        await chat.send("x", 99)


async def test_a_thread_on_a_call_takes_no_written_message(tmp_path):
    chat = make_chat(tmp_path, [], call_threads=lambda: {1: "live"})
    thread = thread_with(chat.store, "hi")
    with pytest.raises(ThreadOnCall):
        await chat.send("typed", thread)


async def test_one_turn_at_a_time(tmp_path):
    chat = make_chat(tmp_path, [call("slow_lookup"), AIMessage(content="Done.")], tools=(slow_lookup,))
    await chat.send("look it up")
    with pytest.raises(ChatBusy):
        await chat.send("again")
    await chat.stop()


async def test_stop_keeps_what_ran_and_marks_the_rest(tmp_path):
    chat = make_chat(tmp_path, [call("slow_lookup"), AIMessage(content="Never said.")], tools=(slow_lookup,))
    run = await chat.send("look it up")
    for _ in range(100):
        if any(name == "step" and data["kind"] == "tool" for name, data in run.events):
            break
        await asyncio.sleep(0.01)
    assert await chat.stop()
    name, data = run.events[-1]
    assert name == "done"
    turn = data["message"]["turn"]
    assert turn["outcome"] == "stopped"
    assert data["message"]["text"] == ""
    assert [s["outcome"] for s in turn["steps"]] == ["ok", "stopped"]
    assert chat.running is None
    assert not await chat.stop()


async def test_a_failed_turn_is_saved_with_the_apology(tmp_path):
    chat = make_chat(tmp_path, [], model_class=FailingModel)
    events = await run_turn(chat, "hello")
    reply = events[-1][1]["message"]
    assert reply["text"] == NO_ANSWER_LINE
    assert reply["turn"]["outcome"].startswith("error:")


async def test_a_follower_that_joins_late_gets_every_event(tmp_path):
    chat = make_chat(tmp_path, [AIMessage(content="Hi.")])
    run = await chat.send("hello")
    await run.task
    late = [name async for name, _ in run.follow()]
    assert late[0] == "user" and late[-1] == "done"


# MARK: - Summaries


def summary_call(title: str, summary: str) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": "ThreadSummary", "args": {"title": title, "summary": summary}, "id": "s1"}]
    )


async def test_quiet_threads_are_summarized(tmp_path):
    clock = Clock()
    chat = make_chat(tmp_path, [summary_call("Breakfast log", "Logged oats for breakfast.")], clock=clock)
    thread_with(chat.store, "I had oats")
    assert await chat.summarize_due() == 0  # not quiet for long enough yet
    clock.ms += QUIET_MS + 1
    assert await chat.summarize_due() == 1
    (thread,) = chat.store.threads()
    assert (thread.title, thread.summary, thread.status) == ("Breakfast log", "Logged oats for breakfast.", "done")
    assert chat.store.matching_threads("oats") == [thread.id]


async def test_summaries_wait_while_a_call_is_open(tmp_path):
    clock = Clock()
    active = [True]
    chat = make_chat(tmp_path, [summary_call("T", "S.")], clock=clock, call_active=lambda: active[0])
    thread_with(chat.store, "hi")
    clock.ms += QUIET_MS + 1
    assert await chat.summarize_due() == 0
    active[0] = False
    assert await chat.summarize_due() == 1


async def test_a_thread_whose_call_rings_is_not_summarized_yet(tmp_path):
    clock = Clock()
    calls: dict[int, str] = {}
    chat = make_chat(tmp_path, [summary_call("T", "S.")], clock=clock, call_threads=lambda: calls)
    thread = thread_with(chat.store, "hi")
    calls[thread] = "ringing"
    clock.ms += QUIET_MS + 1
    assert await chat.summarize_due() == 0
    calls.clear()
    assert await chat.summarize_due() == 1


async def test_a_failed_summary_is_tried_again_then_given_up(tmp_path):
    clock = Clock(T0 + QUIET_MS + 1)
    chat = make_chat(tmp_path, [], model_class=FailingModel, clock=clock)
    thread_with(chat.store, "hi")
    for _ in range(3):
        assert await chat.summarize_due() == 0
    assert chat.store.threads_due(clock.ms, QUIET_MS, 3) == []
    assert chat.store.threads()[0].status == "failed"


def test_a_long_transcript_keeps_its_start_and_end():
    lines = [("user", "a" * 10_000), ("assistant", "b" * 10_000)]
    text = transcript(lines)
    assert len(text) <= SUMMARY_INPUT_CHARS + 3
    assert text.startswith("User: a") and text.endswith("b")


# MARK: - Contents


def test_contents_group_by_month_and_week_of_the_last_message_in_the_owners_zone(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    zone = ZoneInfo("America/Chicago")
    # Sun 2026-11-29 20:00 local, Mon 2026-11-30 10:00 local, Tue 2026-12-01 10:00 local.
    times = [1_796_004_000_000, 1_796_054_400_000, 1_796_140_800_000]
    ids = [thread_with(store, "x", at=at) for at in times]
    store.save_summary(ids[0], "First", "One.")
    months = contents(store.threads(), zone, times[-1], {ids[1]: "live"})
    assert [m["month"] for m in months] == ["2026-12", "2026-11"]
    assert [w["week"] for w in months[0]["weeks"]] == ["2026-11-30"]
    assert [w["week"] for w in months[1]["weeks"]] == ["2026-11-30", "2026-11-23"]
    newest = months[0]["weeks"][0]["threads"][0]
    assert (newest["state"], newest["call"], newest["opening"]) == ("live", None, "x")
    assert months[1]["weeks"][0]["threads"][0]["call"] == "live"
    assert months[1]["weeks"][1]["threads"][0]["state"] == "done"
    assert contents(store.threads(), zone, times[-1] + QUIET_MS + 1, {})[0]["weeks"][0]["threads"][0]["state"] == "pending"


# MARK: - API


def make_client(tmp_path, replies, tools=(log_meal,)):
    settings = load_settings(BASE_ENV)
    settings.settings_file = tmp_path / "settings.local.json"
    chat = make_chat(tmp_path, replies, tools=tools)
    app = create_app(settings, web_root=tmp_path / "web", chat=chat)
    return TestClient(app, base_url=BASE_URL), chat


def sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n") if not line.startswith(":"))
        if lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return events


def test_a_message_streams_its_turn(tmp_path):
    client, _ = make_client(tmp_path, [AIMessage(content="Hi there.")])
    with client.stream("POST", "/api/dashboard/chat/messages", json={"text": "hello"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = sse(response.read().decode())
    assert [name for name, _ in events][0] == "user"
    assert events[-1][1]["message"]["text"] == "Hi there."
    thread = events[0][1]["message"]["thread_id"]
    page = client.get(f"/api/dashboard/chat/threads/{thread}/messages").json()
    assert [m["role"] for m in page["messages"]] == ["user", "assistant"]
    assert client.get("/api/dashboard/chat/live").status_code == 204
    state = client.get("/api/dashboard/chat").json()
    assert (state["running"], state["newest"], state["calls"], state["can_call"]) == (None, thread, {}, False)
    assert client.get(f"/api/dashboard/chat/threads/{thread}").json()["opening"] == "hello"
    assert client.get("/api/dashboard/chat/status").json() == state


def test_bad_messages_are_refused(tmp_path):
    client, _ = make_client(tmp_path, [])
    url = "/api/dashboard/chat/messages"
    assert client.post(url, content="hello").status_code == 415
    assert client.post(url, json={"text": "  "}).status_code == 400
    assert client.post(url, json={"text": "x" * 9000}).status_code == 413
    assert client.post(url, json={"text": "hi", "thread_id": "1"}).status_code == 400
    assert client.post(url, json={"text": "hi", "thread_id": 99}).status_code == 404
    assert client.get("/api/dashboard/chat/threads/99/messages").status_code == 404
    assert client.get("/api/dashboard/chat/threads/x").status_code == 404


def test_search_and_threads(tmp_path):
    client, chat = make_client(tmp_path, [])
    thread = thread_with(chat.store, "Oatmeal for breakfast")
    hits = client.get("/api/dashboard/chat/search", params={"q": "oat"}).json()["hits"]
    assert [h["thread_id"] for h in hits] == [thread]
    body = client.get("/api/dashboard/chat/threads", params={"q": "oat"}).json()
    assert body["matching"] == []
    assert body["months"][0]["weeks"][0]["threads"][0]["id"] == thread
    page = client.get(f"/api/dashboard/chat/threads/{thread}/messages", params={"around": hits[0]["id"]}).json()
    assert page["messages"][0]["id"] == hits[0]["id"]


def test_call_me_without_push_says_why(tmp_path):
    client, chat = make_client(tmp_path, [])
    thread = thread_with(chat.store, "hi")
    answer = client.post(f"/api/dashboard/chat/threads/{thread}/call")
    assert answer.status_code == 503 and answer.json()["result"] == "push_off"
    assert client.post("/api/dashboard/chat/threads/99/call").status_code in (404, 503)


def test_chat_is_unavailable_without_the_agent(tmp_path):
    settings = load_settings(BASE_ENV)
    settings.settings_file = tmp_path / "settings.local.json"
    chat = Chat(ChatStore(tmp_path / "chat.sqlite3"), ToolSettingsStore(settings.settings_file, []), None)
    client = TestClient(create_app(settings, web_root=tmp_path / "web", chat=chat), base_url=BASE_URL)
    assert client.get("/api/dashboard/chat").json()["available"] is False
    assert client.post("/api/dashboard/chat/messages", json={"text": "hi"}).status_code == 503


def test_chat_is_behind_the_web_app_check(tmp_path):
    client, _ = make_client(tmp_path, [])
    assert client.get("/chat", headers={"cf-connecting-ip": "1.2.3.4"}).status_code == 404
    assert client.get("/api/dashboard/chat", headers={"cf-connecting-ip": "1.2.3.4"}).status_code == 404
    assert client.post(
        "/api/dashboard/chat/messages", json={"text": "hi"}, headers={"sec-fetch-site": "cross-site"}
    ).status_code == 403
    # A browser without Sec-Fetch-Site still names its origin.
    assert client.post(
        "/api/dashboard/chat/messages", json={"text": "hi"}, headers={"origin": "https://evil.test"}
    ).status_code == 403
    assert client.get("/chat").status_code == 503  # the page, without a build
    assert client.get("/chat/12").status_code == 503
    assert client.get("/chat/12", headers={"cf-connecting-ip": "1.2.3.4"}).status_code == 404


# MARK: - Prompt cache


async def test_opening_the_page_primes_chat_and_quiet_primes_the_call_again(tmp_path, monkeypatch):
    import watchtalk_server.chat as chat_module

    monkeypatch.setattr(chat_module, "VOICE_REWARM_SECONDS", 0.05)
    primed: list[str] = []
    chat = make_chat(tmp_path, [AIMessage(content="Hi.")])
    chat._prime_chat = lambda _s: primed.append("chat")
    chat._prime_voice = lambda _s: primed.append("voice")
    chat.warm_soon()
    await asyncio.sleep(0.02)
    chat.warm_soon()  # chat's prompt is fresh: not again
    await run_turn(chat, "hello")
    await asyncio.sleep(0.2)
    assert primed == ["chat", "voice"]
    chat.warm_soon()  # after the call's prompt is back, chat primes its own again
    await asyncio.sleep(0.02)
    assert primed == ["chat", "voice", "chat"]
    await chat.close()


async def test_the_call_prompt_waits_while_a_call_is_open(tmp_path, monkeypatch):
    import watchtalk_server.chat as chat_module

    monkeypatch.setattr(chat_module, "VOICE_REWARM_SECONDS", 0.05)
    primed: list[str] = []
    chat = make_chat(tmp_path, [AIMessage(content="Hi.")], call_active=lambda: True)
    chat._prime_voice = lambda _s: primed.append("voice")
    chat._prime_chat = lambda _s: primed.append("chat")
    chat.warm_soon()  # a call is open: nothing
    await run_turn(chat, "hello")
    await asyncio.sleep(0.2)
    assert primed == []
