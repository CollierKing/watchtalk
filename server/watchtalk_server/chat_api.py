"""The chat API of the web app, under `/api/dashboard/chat`, behind `DashboardAccess` like every page.

```text
GET  /chat                              available, the running turn, the newest thread, calls going on, the zone
GET  /chat/status                       the same, which the open page asks every few seconds
GET  /chat/threads?q=                   threads by month and week; with q, the ids whose title or summary match
GET  /chat/threads/{id}                 one thread as the list shows it
GET  /chat/threads/{id}/messages        ?before= | ?after= | ?around= <id>, &limit=   a run of its messages in order
POST /chat/threads/{id}/call            "Call me": rings the Watch, and the call goes on with this thread
POST /chat/messages                     {"text", "thread_id"?} -> server-sent events: user, step, text, done
GET  /chat/live                         the running turn's events from its start; 204 when none runs
POST /chat/stop                         stops the running turn
GET  /chat/search?q=                    matching messages in any thread, newest first
GET  /chat/calls/{session_id}           the thread a call wrote to
```
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from watchtalk_server.chat import (
    MAX_MESSAGE_CHARS,
    MAX_PAGE,
    MAX_SEARCH,
    Chat,
    ChatBusy,
    ChatUnavailable,
    ThreadNotFound,
    ThreadOnCall,
    TurnRun,
    event_text,
)
from watchtalk_server.tool_settings import ToolSettingsStore

BASE = "/api/dashboard/chat"
DEFAULT_PAGE = 50
DEFAULT_SEARCH = 30
MAX_BODY_BYTES = 64 * 1024
UNAVAILABLE = "Chat needs a profile that runs the agent (llm service \"ollama-agent\")."
BUSY = "WatchTalk is still answering the last message."
ON_CALL = "This thread's call is going on. Its words come from the call until it ends."
NO_THREAD = "There is no such thread."
# Why "Call me" did not ring, by `app.ring_thread`'s answer.
RING_ERRORS = {
    "not_found": (404, NO_THREAD),
    "busy": (409, "A call or a reply is going on. Try again once it ends."),
    "push_off": (503, "This server has no push settings, so it cannot ring the Watch."),
    "no_device": (409, "No Watch has registered for calls yet. Open WatchTalk on the Watch once."),
    "not_delivered": (502, "The ring did not reach the Watch."),
}

RingThread = Callable[[int], Awaitable[str]]


async def _no_ring(_thread_id: int) -> str:
    return "push_off"


def add_chat(
    app: FastAPI, chat: Chat, settings: ToolSettingsStore, headers: dict[str, str],
    ring_thread: RingThread = _no_ring, can_ring: Callable[[], bool] = lambda: False,
):  # fmt: skip
    """Must be added before the dashboard's catch-all route (`dashboard.add_dashboard`)."""

    def reply(content: object, status_code: int = 200) -> JSONResponse:
        return JSONResponse(content, status_code=status_code, headers=headers)

    def stream(run: TurnRun) -> StreamingResponse:
        async def events() -> AsyncIterator[str]:
            async for name, data in run.follow():
                yield event_text(name, data)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get(BASE)
    async def get_chat():
        # The page has opened: have the model ready for the first message.
        chat.warm_soon()
        return reply(await state())

    @app.get(BASE + "/status")
    async def get_status():
        return reply(await state())

    async def state() -> dict:
        run = chat.running
        return {
            "available": chat.available,
            "running": {"turn_id": run.turn_id, "thread_id": run.thread_id} if run is not None and run.turn_id else None,
            "newest": await asyncio.to_thread(chat.store.newest_thread),
            "calls": {str(thread): state for thread, state in chat.call_threads().items()},
            "can_call": can_ring(),
            "time_zone": settings.current.time_zone,
        }

    @app.get(BASE + "/threads")
    async def get_threads(request: Request):
        query = request.query_params.get("q", "").strip()
        zone = settings.current.zone()
        months = await asyncio.to_thread(chat.contents, zone)
        matching = await asyncio.to_thread(chat.store.matching_threads, query) if query else None
        return reply({"months": months, "matching": matching, "time_zone": settings.current.time_zone})

    @app.get(BASE + "/threads/{thread_id}")
    async def get_thread(thread_id: str):
        thread = await _thread(thread_id)
        if thread is None:
            return reply({"error": NO_THREAD}, 404)
        return reply(chat.entry(thread))

    @app.get(BASE + "/threads/{thread_id}/messages")
    async def get_messages(thread_id: str, request: Request):
        thread = await _thread(thread_id)
        if thread is None:
            return reply({"error": NO_THREAD}, 404)
        params = request.query_params
        cursor = {name: _id(params.get(name)) for name in ("before", "after", "around")}
        given = {name: value for name, value in cursor.items() if value is not None}
        if len(given) > 1:
            return reply({"error": "Give one of before, after or around."}, 400)
        limit = _limit(params.get("limit"), DEFAULT_PAGE, MAX_PAGE)
        return reply(await asyncio.to_thread(chat.store.page, thread.id, **given, limit=limit))

    @app.post(BASE + "/threads/{thread_id}/call")
    async def post_call(thread_id: str):
        thread_number = _id(thread_id)
        result = await ring_thread(thread_number) if thread_number is not None else "not_found"
        if result == "ringing":
            return reply({"result": result})
        status, error = RING_ERRORS.get(result, (409, "The Watch was not rung."))
        return reply({"result": result, "error": error}, status)

    @app.post(BASE + "/messages")
    async def post_message(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return reply({"error": "Send the message as JSON."}, 415)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return reply({"error": "The message is too long."}, 413)
        try:
            form = json.loads(body)
        except ValueError:
            return reply({"error": "Send the message as JSON."}, 400)
        text = form.get("text") if isinstance(form, dict) else None
        if not isinstance(text, str) or not text.strip():
            return reply({"error": "The message is empty."}, 400)
        if len(text) > MAX_MESSAGE_CHARS:
            return reply({"error": f"Messages are at most {MAX_MESSAGE_CHARS} characters."}, 413)
        thread_id = form.get("thread_id")
        if thread_id is not None and (not isinstance(thread_id, int) or isinstance(thread_id, bool)):
            return reply({"error": "thread_id is a number."}, 400)
        try:
            run = await chat.send(text.strip(), thread_id)
        except ChatUnavailable:
            return reply({"error": UNAVAILABLE}, 503)
        except ChatBusy:
            return reply({"error": BUSY}, 409)
        except ThreadOnCall:
            return reply({"error": ON_CALL}, 409)
        except ThreadNotFound:
            return reply({"error": NO_THREAD}, 404)
        return stream(run)

    @app.get(BASE + "/live")
    async def get_live():
        run = chat.running
        if run is None or not run.turn_id:
            return Response(status_code=204, headers=headers)
        return stream(run)

    @app.post(BASE + "/stop")
    async def post_stop():
        return reply({"stopped": await chat.stop()})

    @app.get(BASE + "/search")
    async def get_search(request: Request):
        query = request.query_params.get("q", "")
        limit = _limit(request.query_params.get("limit"), DEFAULT_SEARCH, MAX_SEARCH)
        return reply({"hits": await asyncio.to_thread(chat.store.search, query, limit)})

    @app.get(BASE + "/calls/{session_id}")
    async def get_call_thread(session_id: str):
        thread_id = await asyncio.to_thread(chat.store.thread_for, "session_id", session_id)
        if thread_id is None:
            return reply({"error": "This call has no thread."}, 404)
        return reply({"thread_id": thread_id})

    async def _thread(raw: str):
        thread_id = _id(raw)
        return await asyncio.to_thread(chat.store.thread, thread_id) if thread_id is not None else None


def _id(raw: str | None) -> int | None:
    return int(raw) if raw and raw.isascii() and raw.isdigit() else None


def _limit(raw: str | None, default: int, most: int) -> int:
    value = _id(raw)
    return min(max(value, 1), most) if value is not None else default
