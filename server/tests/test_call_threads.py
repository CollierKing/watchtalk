"""Watch calls as chat threads: turns, openings, voicemails, missed and answered "Call me" rings. No Ollama."""

import json

from langchain_core.messages import AIMessage, HumanMessage
from pipecat.frames.frames import InterruptionFrame, LLMContextFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.tests.utils import SleepFrame, run_test

from watchtalk_server.agent import BARGE_IN, new_user_text
from watchtalk_server.call_threads import (
    CALL_ENDED,
    CALL_STARTED,
    MISSED,
    THREAD_GREETING,
    THREAD_NOTE,
    CallThreads,
    thread_opening,
)
from watchtalk_server.chat_store import ChatStore
from watchtalk_server.voicemail import Voicemail

from .test_agent import call, lookup, service, slow, turn, user
from .test_settings import BASE_URL

T0 = 1_796_000_000_000


class Clock:
    def __init__(self, ms: int = T0):
        self.ms = ms

    def __call__(self) -> float:
        return self.ms / 1000


def calls_in(tmp_path) -> tuple[ChatStore, CallThreads, Clock]:
    store = ChatStore(tmp_path / "chat.sqlite3")
    clock = Clock()
    return store, CallThreads(store, clock), clock


def said(store: ChatStore, thread_id: int) -> list[tuple[str, str]]:
    return [(m["role"], m["text"]) for m in store.page(thread_id)["messages"]]


# MARK: - Turns


async def test_a_calls_turns_go_into_a_new_thread(tmp_path):
    store, calls, clock = calls_in(tmp_path)
    log = calls.open("s1", "watch")
    assert calls.states() == {}  # no thread until something is said
    svc = service([call("lookup"), AIMessage(content="It is forty-two.")], tools=[lookup], call_log=log)
    log.connected()
    spoken, _ = await turn(svc, user("What is it?"))
    assert spoken == "It is forty-two."
    await log.drain()
    (thread,) = store.threads()
    assert calls.states() == {thread.id: "live"}
    clock.ms += 65_000
    log.ended("client:hangup")
    await log.drain()
    assert calls.states() == {}
    assert thread.origin == "watch"
    assert said(store, thread.id) == [
        ("event", CALL_STARTED), ("user", "What is it?"), ("assistant", "It is forty-two."), ("event", CALL_ENDED),
    ]  # fmt: skip
    started, asked, reply, ended = store.page(thread.id)["messages"]
    assert started["meta"] == {"session_id": "s1", "origin": "watch", "caller": None}
    assert ended["meta"] == {"session_id": "s1", "duration_s": 65, "ended_by": "client:hangup"}
    assert asked["source"] == reply["source"] == "spoken"
    assert reply["turn"]["outcome"] == "answered"
    assert [(s["kind"], s["name"], s["outcome"]) for s in reply["turn"]["steps"]] == [
        ("model", "model", "ok"), ("tool", "lookup", "ok"), ("model", "model", "ok"),
    ]  # fmt: skip
    assert reply["turn"]["steps"][1]["result"] == "forty-two"
    assert reply["turn"]["stats"]["tool_calls"] == 1
    assert store.thread_for("session_id", "s1") == thread.id
    # Written follow-ups see the call: its words and its tool exchange.
    history = store.history(thread.id, 10_000, 10)
    assert [type(m).__name__ for m in history] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]


async def test_a_call_where_nothing_was_said_leaves_no_thread(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    log = calls.open("s1", "watch")
    log.connected()
    log.ended("client:hangup")
    await log.drain()
    assert store.threads() == []


async def test_a_turn_spoken_over_keeps_what_ran_and_what_was_said(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    log = calls.open("s1", "watch")
    context = user("Log it")
    svc = service([call("lookup", id="a"), call("slow", id="b"), AIMessage(content="late")], tools=[lookup, slow],
                  call_log=log)  # fmt: skip
    await run_test(svc, frames_to_send=[LLMContextFrame(context), SleepFrame(0.3), InterruptionFrame()],
                   expected_down_frames=None)  # fmt: skip
    await log.drain()
    (thread,) = store.threads()
    reply = store.page(thread.id)["messages"][-1]
    assert reply["turn"]["outcome"] == BARGE_IN
    assert [(s["name"], s["outcome"]) for s in reply["turn"]["steps"]] == [
        ("model", "ok"), ("lookup", "ok"), ("model", "ok"), ("slow", "stopped"),
    ]  # fmt: skip
    # The tool that ran stays with the turn, so a written follow-up does not run it again.
    assert [type(m).__name__ for m in store.history(thread.id, 10_000, 10)] == [
        "HumanMessage", "AIMessage", "ToolMessage",
    ]  # fmt: skip


async def test_the_agents_opening_line_is_its_own_turn(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    log = calls.open("s1", "ring", caller="Lunch check-in")
    svc = service([AIMessage(content="Time for lunch?")], call_log=log)
    context = LLMContext([{"role": "developer", "content": "You are calling about lunch."}])
    await turn(svc, context)
    await log.drain()
    (thread,) = store.threads()
    assert (thread.origin, thread.caller) == ("ring", "Lunch check-in")
    assert said(store, thread.id) == [("event", CALL_STARTED), ("assistant", "Time for lunch?")]


async def test_a_prepared_opening_is_said_in_the_thread(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    log = calls.open("s1", "ring")
    log.said("I'm calling about lunch.")
    await log.drain()
    (thread,) = store.threads()
    assert said(store, thread.id)[-1] == ("assistant", "I'm calling about lunch.")


def test_each_user_message_is_said_once():
    messages = [HumanMessage("one"), AIMessage("a"), HumanMessage("two"), HumanMessage("three")]
    assert new_user_text(messages, 0) == ("one two three", 3)
    assert new_user_text(messages, 1) == ("two three", 3)
    assert new_user_text(messages, 3) == (None, 3)


async def test_a_call_from_a_thread_does_not_say_the_threads_words_again(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    thread = store.create_thread("chat", T0)
    store.add_message(thread, "user", "Plan dinner", T0, source="typed")
    opening = thread_opening(store.history(thread, 10_000, 10))
    log = calls.open("s1", "thread", thread)
    log.seeded_users = sum(1 for m in opening.messages if m.get("role") == "user")
    assert calls.states() == {thread: "live"}
    svc = service([AIMessage(content="Pasta?")], call_log=log)
    context = LLMContext([*opening.messages, {"role": "user", "content": "Something quick"}])
    await turn(svc, context)
    await log.drain()
    assert said(store, thread) == [
        ("user", "Plan dinner"), ("event", CALL_STARTED), ("user", "Something quick"), ("assistant", "Pasta?"),
    ]  # fmt: skip


def test_a_thread_opening_has_the_threads_turns_then_the_note(tmp_path):
    opening = thread_opening([HumanMessage("Plan dinner"), AIMessage("Pasta or soup?")])
    assert [m["role"] for m in opening.messages] == ["user", "assistant", "developer"]
    assert opening.messages[-1]["content"] == THREAD_NOTE
    assert opening.instruction == THREAD_GREETING


# MARK: - Rings and voicemails


async def test_a_voicemail_gets_a_thread_its_call_back_goes_on_in(tmp_path):
    store, calls, _ = calls_in(tmp_path)
    voicemail = Voicemail(id="V1", call_id="C1", reason="lunch", transcript="Lunch is at noon.", created_at=T0 / 1000)
    thread = await calls.voicemail(voicemail, "Lunch check-in")
    assert calls.voicemail_thread(voicemail) == thread  # the call back finds it
    assert said(store, thread) == [("event", MISSED), ("assistant", "Lunch is at noon.")]
    assert store.thread(thread).origin == "voicemail"
    assert store.page(thread)["messages"][1]["source"] == "voicemail"
    older = Voicemail(id="V0", call_id="C0", reason="x", transcript="Older.", created_at=T0 / 1000)
    assert calls.voicemail_thread(older) != thread  # left before made when called back


async def test_ringing_threads_and_a_missed_call_me(tmp_path):
    store, calls, clock = calls_in(tmp_path)
    thread = store.create_thread("chat", T0)
    store.add_message(thread, "user", "hi", T0, source="typed")
    calls.ringing("C1", thread)
    assert calls.states() == {thread: "ringing"}
    calls.rang("C1")
    await calls.missed(thread)
    assert calls.states() == {}
    assert said(store, thread)[-1] == ("event", MISSED)
    calls.ringing("C2", thread)
    clock.ms += 91_000
    assert calls.states() == {}  # a ring nobody reported is forgotten


# MARK: - The app


def call_me_app(apns, tmp_path):
    """The voicemail harness's app with a chat whose store is the test's."""
    from watchtalk_server.app import create_app
    from watchtalk_server.chat import Chat
    from watchtalk_server.tool_settings import ToolSettingsStore

    from .test_push import make_settings
    from .test_voicemail import Harness

    h = Harness(apns, tmp_path)
    store = ChatStore(tmp_path / "threads.sqlite3")
    chat = Chat(store, ToolSettingsStore(tmp_path / "settings.local.json", []), None)
    h.app = create_app(make_settings(apns), ringer=h.ringer, voicemails=h.voicemails, chat=chat)
    return h, store


def test_call_me_rings_with_the_threads_title_and_a_missed_one_leaves_a_note(apns, tmp_path):
    from fastapi.testclient import TestClient

    from .test_voicemail import alerts_sent

    h, store = call_me_app(apns, tmp_path)
    thread = store.create_thread("chat", T0)
    store.add_message(thread, "user", "Plan dinner", T0, source="typed")
    store.save_summary(thread, "Dinner plans", "Picked pasta.")
    with TestClient(h.app, base_url=BASE_URL) as client:
        assert client.get("/api/dashboard/chat").json()["can_call"] is True
        answer = client.post(f"/api/dashboard/chat/threads/{thread}/call")
        assert answer.json() == {"result": "ringing"}
        push = json.loads(h.fake.requests[-1].content)
        assert push["caller"] == "Dinner plans"
        assert client.get("/api/dashboard/chat").json()["calls"] == {str(thread): "ringing"}
        assert client.post("/api/dashboard/chat/messages", json={"text": "x", "thread_id": thread}).status_code in (
            409, 503,
        )  # fmt: skip
        assert h.miss(client, push["call_id"]) == 204
        assert client.get("/api/dashboard/chat").json()["calls"] == {}
    assert said(store, thread)[-1] == ("event", MISSED)
    assert h.voicemails.store.newest() is None and alerts_sent(h.fake) == []


def test_an_answered_call_me_starts_with_the_thread(apns, tmp_path):
    from fastapi.testclient import TestClient

    h, store = call_me_app(apns, tmp_path)
    thread = store.create_thread("chat", T0)
    store.add_message(thread, "user", "Plan dinner", T0, source="typed")
    with TestClient(h.app, base_url=BASE_URL) as client:
        client.post(f"/api/dashboard/chat/threads/{thread}/call")
        call_id = json.loads(h.fake.requests[-1].content)["call_id"]
        ring = h.app.state.answer_ring(call_id)
        assert ring.thread_id == thread
        assert [m["role"] for m in ring.opening.messages] == ["user", "developer"]
        assert client.get("/api/dashboard/chat").json()["calls"] == {}


async def test_a_missed_ring_with_a_reason_leaves_a_voicemail_thread(apns, tmp_path):
    h, store = call_me_app(apns, tmp_path)
    ring = await h.ringer.ring("Lunch time", caller="Lunch check-in")
    assert h.ringer.missed(ring.call_id)
    await h.ringer.drain()
    (thread,) = store.threads()
    assert (thread.origin, thread.caller) == ("voicemail", "Lunch check-in")
    voicemail = h.voicemails.store.newest()
    assert said(store, thread.id) == [("event", MISSED), ("assistant", voicemail.transcript)]
    await h.ringer.close()


async def test_a_session_that_answers_call_me_writes_to_its_thread(apns, tmp_path):
    import asyncio

    from websockets.asyncio.client import connect

    from watchtalk_server.call_threads import THREAD_REASON

    from .conftest import recv_json, start_message
    from .test_push import BEARER, ThreadedServer

    h, store = call_me_app(apns, tmp_path)
    thread = store.create_thread("chat", T0)
    store.add_message(thread, "user", "Plan dinner", T0, source="typed")
    opening = thread_opening(store.history(thread, 10_000, 10))
    calls = h.app.state.call_threads
    with ThreadedServer(h.app) as server:
        ring = await h.ringer.ring(THREAD_REASON, caller="Dinner", thread_id=thread, opening=opening)
        headers = {"Authorization": f"Bearer {BEARER}"}
        async with connect(f"ws://127.0.0.1:{server.port}/ws", additional_headers=headers, compression=None) as ws:
            await ws.send(json.dumps(start_message(options={"transcripts": False, "call_id": ring.call_id})))
            assert (await recv_json(ws, timeout=12))["type"] == "session.ready"
            assert calls.states() == {thread: "live"}
            (session,) = list(h.app.state.sessions)
            assert session.opening.messages == opening.messages
            assert session.call_log.thread_id == thread and session.call_log.seeded_users == 1
            await ws.send(json.dumps({"type": "session.end", "protocol_version": 1, "reason": "user_hangup"}))
        for _ in range(100):
            if not calls.states():
                break
            await asyncio.sleep(0.05)
        assert calls.states() == {}
    await h.ringer.close()
