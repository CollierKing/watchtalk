"""FastAPI app serving wire protocol v1 at `/ws`, and the uvicorn entry point."""

import asyncio
import hashlib
import json
import logging
import math
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from loguru import logger

from watchtalk_server.acknowledgment import Acknowledgments, NoAcknowledgment
from watchtalk_server.auth import FailureLimiter, authorized, client_key
from watchtalk_server.check_ins import DEFAULT_STATE as CHECK_IN_STATE
from watchtalk_server.check_ins import RULES_NAME, CheckIns, CheckInState, RulesError, RulesStore
from watchtalk_server.call_quality import RunReader
from watchtalk_server.call_threads import (
    CALL_HISTORY_CHARS,
    CALL_HISTORY_TURNS,
    THREAD_REASON,
    CallThreads,
    thread_opening,
)
from watchtalk_server.chat import CHAT_PROMPT_FILE, Chat, chat_available, profile_parts
from watchtalk_server.chat_api import add_chat
from watchtalk_server.chat_store import DEFAULT_DB as CHAT_DB
from watchtalk_server.chat_store import ChatStore
from watchtalk_server.commit import server_about, server_commit
from watchtalk_server.config import ELUVIX_AGENT_SERVICE, SERVER_ROOT, ConfigError, Settings, load_settings
from watchtalk_server.dashboard import HEADERS as DASHBOARD_HEADERS
from watchtalk_server.dashboard import WEB_ROOT, DashboardAccess, add_dashboard
from watchtalk_server.eluvix import ELUVIX_TIERS, resolve_eluvix
from watchtalk_server.openings import RING_SECONDS, Openings, ring_key, voicemail_key
from watchtalk_server.pipelines import Opening, call_timing, cue_lines
from watchtalk_server.recordings import DEFAULT_ROOT as RECORDINGS_ROOT
from watchtalk_server.recordings import Recordings
from watchtalk_server.push import DEFAULT_STORE, ENVIRONMENTS, DeviceStore, PendingRing, Ringer, valid_token
from watchtalk_server.samples import SampleUnavailable, VoiceSamples, wav
from watchtalk_server.session import WireSession
from watchtalk_server.session_runs import SessionRuns, server_tags
from watchtalk_server.tool_settings import ToolSettings, ToolSettingsStore
from watchtalk_server.tracing import Tracer
from watchtalk_server.voicemail import DEFAULT_STORE as VOICEMAIL_STORE
from watchtalk_server.voicemail import (
    VOICEMAIL_SECONDS,
    VoicemailStore,
    Voicemails,
    callback_opening,
    ring_opening,
    valid_reason,
)
from watchtalk_server.warmup import CallPrimer, prime_agent, warm_up

# MARK: - App


def create_app(
    settings: Settings, tracer: Tracer | None = None, ringer: Ringer | None = None, runs: SessionRuns | None = None,
    web_root: Path = WEB_ROOT, voicemails: Voicemails | None = None,
    about: dict[str, str] | None = None, check_ins: CheckIns | None = None, openings: Openings | None = None,
    chat: Chat | None = None,
) -> FastAPI:
    """`about`: this server's version and commit (`server_about`), looked up when not given."""
    # No redirects for a trailing slash: they would answer before any check.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    sessions: set[WireSession] = set()
    app.state.sessions = sessions
    app.state.runs = runs
    if ringer is None:
        ringer = Ringer(settings.apns, DeviceStore(settings.push_store or DEFAULT_STORE))
    app.state.ringer = ringer
    # Section 6.14: a missed ring with a reason leaves a voicemail.
    if voicemails is None:
        voicemails = Voicemails(settings.profile, VoicemailStore(settings.voicemail_store or VOICEMAIL_STORE), ringer)
    app.state.voicemails = voicemails
    # a ring's and a call back's first line, prepared before the call connects.
    if openings is None:
        openings = Openings(settings.profile)
    app.state.openings = openings
    # chat threads, which each Watch call writes to as well.
    chat_store = chat.store if chat is not None else ChatStore(settings.chat_db or CHAT_DB)
    call_threads = CallThreads(chat_store)
    app.state.call_threads = call_threads
    limiter = FailureLimiter(settings.auth_failure_limit, settings.auth_failure_window_seconds)

    def find_session(session_id: str) -> WireSession | None:
        """A running session to resume (section 6.11)."""
        return next(
            (s for s in sessions if s.session_id == session_id and not s.handed_over), None
        )

    samples = VoiceSamples(settings.profile)
    store = ToolSettingsStore(
        settings.settings_file, settings.profile_tools, call_timing(settings.profile, ToolSettings())
    )
    app.state.tool_settings = store
    # Ollama drops the cached prompt while idle; each call has it read again while the wearer speaks.
    primer = CallPrimer.for_profile(settings.profile, lambda: store.current)

    async def ring_watch(
        reason: str | None, voicemail: str | None = None, check_in: str | None = None, caller: str | None = None,
        thread_id: int | None = None, opening: Opening | None = None,
    ):
        """Rings when it can (section 6.13): the ring, or why not ("push_off", "no_device", "busy").

        `thread_id` and `opening`: "Call me" from a chat thread, whose call starts with that context.
        """
        if not ringer.configured:
            return "push_off"
        if not ringer.store.devices:
            return "no_device"
        # A parked session may still be in a call that is reconnecting.
        if any(not s.closed for s in sessions):
            return "busy"

        def prepare(call_id: str):
            if thread_id is not None:
                call_threads.ringing(call_id, thread_id)
            if opening is not None:
                openings.prepare(ring_key(call_id), opening, voicemails.last_voice, RING_SECONDS)
            elif reason:
                openings.prepare(ring_key(call_id), ring_opening(reason), voicemails.last_voice, RING_SECONDS)

        result = await ringer.ring(
            reason, voicemail, check_in, caller, before_send=prepare, thread_id=thread_id, opening=opening
        )
        if not result.delivered:
            openings.discard(ring_key(result.call_id))
            call_threads.rang(result.call_id)
        return result

    async def ring_check_in(reason: str, voicemail: str, check_in: str, caller: str) -> str:
        result = await ring_watch(reason, voicemail, check_in, caller)
        if isinstance(result, str):
            return result
        return "rang" if result.delivered else "not_delivered"

    # Section 6.16: scheduled check-in calls; the scheduler starts with the server (`WatchTalkServer`).
    if check_ins is None:
        check_ins = CheckIns(
            RulesStore(settings.settings_file.with_name(RULES_NAME)),
            CheckInState(settings.check_in_state or CHECK_IN_STATE),
            lambda: store.current,
            ring_check_in,
        )
    app.state.check_ins = check_ins

    async def missed(call_id: str, ring: PendingRing):
        openings.discard(ring_key(call_id))
        if ring.thread_id is not None:
            # a missed "Call me" leaves a note in its thread, and no voicemail.
            call_threads.rang(call_id)
            await call_threads.missed(ring.thread_id)
            return
        if (ref := check_ins.call(ring.check_in)) is not None:
            await asyncio.to_thread(check_ins.state.record, ref.ref, "voicemail")
        left = await voicemails.leave(call_id, ring)
        await call_threads.voicemail(left, ring.caller)
        opening = callback_opening(left, store.current.zone())
        openings.prepare(voicemail_key(left.id), opening, voicemails.last_voice, VOICEMAIL_SECONDS)

    ringer.on_missed = missed

    def answer_ring(call_id: str | None) -> PendingRing | None:
        ring = ringer.answer(call_id)
        if ring is not None and ring.thread_id is not None:
            call_threads.rang(call_id)
        if ring is not None and (ref := check_ins.call(ring.check_in)) is not None:
            ref.state.record(ref.ref, "answered")
        return ring

    app.state.answer_ring = answer_ring
    add_check_in_api(app, check_ins)
    reader = RunReader(settings.mlflow_tracking_uri, settings.mlflow_sessions_experiment)
    recordings = Recordings(settings.recordings_dir or RECORDINGS_ROOT)
    app.state.recordings = recordings
    # prepared once the server is listening (`WatchTalkServer.startup`), and again when the settings change.
    # with the tool cue lines, so a slow tool turn's line plays at once.
    acknowledgments = Acknowledgments(settings.profile, cue_lines=cue_lines(settings.profile))
    app.state.acknowledgments = acknowledgments
    about = about or server_about()
    # chat with the agent; the summaries wait while a call is open.
    if chat is None:
        chat = Chat(
            chat_store,
            store,
            profile_parts(settings.profile) if chat_available(settings.profile) else None,
            call_active=lambda: any(not s.closed for s in sessions),
            tracer=tracer,
            profile_name=settings.profile.name,
            prime_chat=lambda snapshot: prime_agent(settings.profile, snapshot, CHAT_PROMPT_FILE.read_text().strip()),
            prime_voice=lambda snapshot: prime_agent(settings.profile, snapshot),
        )
    chat.call_threads = call_threads.states
    app.state.chat = chat

    async def ring_thread(thread_id: int) -> str:
        """"Call me" from a chat thread: "ringing", or why not (as `ring_watch`, or "not_delivered")."""
        thread = await asyncio.to_thread(chat_store.thread, thread_id)
        if thread is None:
            return "not_found"
        if chat.running is not None or thread_id in call_threads.states():
            return "busy"
        history = await asyncio.to_thread(chat_store.history, thread_id, CALL_HISTORY_CHARS, CALL_HISTORY_TURNS)
        caller = (thread.title or thread.caller or "Chat")[:40]
        result = await ring_watch(THREAD_REASON, caller=caller, thread_id=thread_id, opening=thread_opening(history))
        if isinstance(result, str):
            return result
        return "ringing" if result.delivered else "not_delivered"

    def can_ring() -> bool:
        return ringer.configured and bool(ringer.store.devices)

    add_chat(app, chat, store, DASHBOARD_HEADERS, ring_thread, can_ring)
    add_dashboard(app, store, reader, web_root, recordings, acknowledgments, about)
    app.add_middleware(DashboardAccess)

    def denial(headers, peer: str | None, what: str = "request") -> Response | None:
        """Section 7 for HTTP requests too: 429 after repeated failures, else 401 without a valid token."""
        client = client_key(headers, peer)
        retry_after = limiter.retry_after(client)
        if retry_after is not None:
            logger.info(f"Rejected {what}: too many failed token checks")
            return Response(status_code=429, headers={"Retry-After": str(max(math.ceil(retry_after), 1))})
        if not authorized(headers.get("authorization"), settings.tokens):
            limiter.record_failure(client)
            logger.info(f"Rejected {what}: missing, malformed, or unknown bearer token")
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return None

    @app.get("/healthz")
    async def healthz():
        # The install script waits for the version and commit it installed.
        return {"status": "ok", **about}

    # MARK: Voices (section 6.12)

    @app.get("/voices")
    async def voices(request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        profile = settings.profile
        eluvix_enabled = profile.section("llm").get("service") == ELUVIX_AGENT_SERVICE
        eluvix_tier = resolve_eluvix(tool_settings=app.state.tool_settings.current).tier
        eluvix_meta = {
            "enabled": eluvix_enabled,
            "tier": eluvix_tier,
            "tiers": list(ELUVIX_TIERS),
        }
        if not profile.voices:
            return JSONResponse({"voices": [], "samples": False, "eluvix": eluvix_meta})
        return JSONResponse(
            {
                "voices": [{"id": v.id, "name": v.name} for v in profile.voices],
                "voice": profile.default_voice,
                "samples": samples.available,
                "eluvix": eluvix_meta,
            }
        )

    @app.get("/voices/{voice_id}/sample")
    async def voice_sample(voice_id: str, request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        try:
            audio = await samples.sample(voice_id)
        except SampleUnavailable:
            return Response(status_code=404)
        except Exception:
            logger.exception("Voice sample failed")
            return Response(status_code=503)
        return Response(audio, media_type="audio/wav", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/voices/{voice_id}/acknowledgment")
    async def voice_acknowledgment(voice_id: str, request: Request):
        # Section 6.12: the Watch keeps this clip and plays it itself the moment a call's audio starts.
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        try:
            clip = app.state.acknowledgments.watch_clip(voice_id, app.state.tool_settings.current)
            # the Watch's voice, for the next prepared line, until a call says otherwise.
            if voicemails.last_voice is None:
                voicemails.last_voice = voice_id
        except NoAcknowledgment:
            logger.info("Acknowledgment for the Watch: none (404)")
            return Response(status_code=404)
        if clip is None:
            logger.info("Acknowledgment for the Watch: not ready (503)")
            return Response(status_code=503, headers={"Retry-After": "30"})
        tag = f'"{hashlib.sha256(clip).hexdigest()[:32]}"'
        headers = {"ETag": tag, "Cache-Control": "no-cache"}
        if request.headers.get("if-none-match", "").removeprefix("W/") == tag:
            logger.info("Acknowledgment for the Watch: unchanged (304)")
            return Response(status_code=304, headers=headers)
        logger.info("Acknowledgment for the Watch: sent (200)")
        return Response(wav(clip), media_type="audio/wav", headers=headers)

    # MARK: Agent-initiated calls (section 6.13)

    @app.put("/push/voip")
    async def register_voip(request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        try:
            body = await request.json()
        except ValueError:
            body = None
        token = body.get("token") if isinstance(body, dict) else None
        environment = body.get("environment") if isinstance(body, dict) else None
        if not valid_token(token) or environment not in ENVIRONMENTS:
            return JSONResponse({"error": "invalid_registration"}, status_code=400)
        ringer.store.register(token, environment)
        logger.info(f"VoIP push token registered ({environment})")
        return Response(status_code=204)

    @app.put("/push/alert")
    async def register_alert(request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        try:
            body = await request.json()
        except ValueError:
            body = None
        token = body.get("token") if isinstance(body, dict) else None
        environment = body.get("environment") if isinstance(body, dict) else None
        if not valid_token(token) or environment not in ENVIRONMENTS:
            return JSONResponse({"error": "invalid_registration"}, status_code=400)
        ringer.alerts.register(token, environment)
        logger.info(f"Alert push token registered ({environment})")
        return Response(status_code=204)

    @app.post("/calls")
    async def ring(request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        # Section 6.14: an optional reason, which the agent opens with, or leaves as a voicemail.
        raw = await request.body()
        reason = None
        if raw.strip():
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if not isinstance(body, dict) or ("reason" in body and not valid_reason(body["reason"])):
                return JSONResponse({"error": "invalid_reason"}, status_code=400)
            reason = body.get("reason")
        result = await ring_watch(reason)
        if result == "push_off":
            return JSONResponse({"error": "push_not_configured"}, status_code=503)
        if isinstance(result, str):
            return JSONResponse({"error": result}, status_code=409)
        body = {"call_id": result.call_id, "delivered": result.delivered, "failures": result.failures}
        return JSONResponse(body, status_code=200 if result.delivered else 502)

    # MARK: Voicemail (section 6.14)

    @app.post("/calls/{call_id}/missed")
    async def missed(call_id: str, request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        return Response(status_code=204 if ringer.missed(call_id) else 404)

    @app.get("/voicemails")
    async def waiting_voicemails(request: Request):
        # every waiting voicemail, newest first.
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        waiting = await asyncio.to_thread(voicemails.store.all)
        return JSONResponse({"voicemails": [v.summary() for v in waiting]}, headers={"Cache-Control": "no-store"})

    @app.get("/voicemail")
    async def voicemail(request: Request):
        # The newest only, for older Watch builds.
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        newest = await asyncio.to_thread(voicemails.store.newest)
        if newest is None:
            return Response(status_code=404)
        return JSONResponse(newest.summary(), headers={"Cache-Control": "no-store"})

    @app.get("/voicemail/{voicemail_id}/audio")
    async def voicemail_audio(voicemail_id: str, request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        audio = await asyncio.to_thread(voicemails.store.audio, voicemail_id)
        if audio is None:
            return Response(status_code=404)
        return Response(audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.delete("/voicemail/{voicemail_id}")
    async def delete_voicemail(voicemail_id: str, request: Request):
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        deleted = await asyncio.to_thread(voicemails.store.delete, voicemail_id)
        if deleted:
            openings.discard(voicemail_key(voicemail_id))
            logger.info(f"Voicemail {voicemail_id}: deleted")
        return Response(status_code=204 if deleted else 404)

    # MARK: Prepared openings (section 6.17)

    @app.get("/voices/{voice_id}/opening")
    async def voice_opening(voice_id: str, request: Request):
        # the first line of a ring (`call_id`) or a call back (`voicemail_id`) in this voice, which the
        # Watch plays itself as the call's audio starts. Under /voices, which the tunnel already routes.
        if denied := denial(request.headers, request.client.host if request.client else None):
            return denied
        call_id = request.query_params.get("call_id")
        voicemail_id = request.query_params.get("voicemail_id")
        if (call_id is None) == (voicemail_id is None):
            return JSONResponse({"error": "call_id_or_voicemail_id"}, status_code=400)
        key = ring_key(call_id) if call_id is not None else voicemail_key(voicemail_id)
        if openings.preparing(key):
            logger.info("Opening for the Watch: preparing (202)")
            return Response(status_code=202, headers={"Retry-After": "1", "Cache-Control": "no-store"})
        if openings.speak_in(key, voice_id):
            logger.info("Opening for the Watch: speaking it in this voice (202)")
            return Response(status_code=202, headers={"Retry-After": "1", "Cache-Control": "no-store"})
        line = openings.ready(key)
        if line is None or line.voice != voice_id:
            logger.info("Opening for the Watch: none (404)")
            return Response(status_code=404)
        logger.info("Opening for the Watch: sent (200)")
        return Response(wav(line.pcm), media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        # Section 7: refuse a client with too many failed token checks (429),
        # then check the token before the upgrade; reject with HTTP 401.
        if denied := denial(websocket.headers, websocket.client.host if websocket.client else None, "upgrade"):
            await websocket.send_denial_response(denied)
            return
        await websocket.accept()
        primer.connected()
        session = WireSession(
            websocket, settings, find_session, tracer, store, answer_ring, runs, recordings, acknowledgments,
            voicemails, check_ins, openings, call_threads,
        )
        sessions.add(session)
        logger.info(f"Session {session.session_id}: connected (profile {settings.profile.name})")
        try:
            await session.run()
        finally:
            sessions.discard(session)
            # The next voicemail speaks in the voice of the last call.
            if session.voice is not None and not session.handed_over:
                voicemails.last_voice = session.voice

    return app


# MARK: - Check-in API (section 6.16)


def add_check_in_api(app: FastAPI, check_ins: CheckIns):
    """The settings page's check-in panel, under `/api/dashboard` (behind `DashboardAccess`).

    Registered before the dashboard, whose catch-all answers any other `/api/dashboard` path.
    """
    api = "/api/dashboard/check-ins"
    headers = {"Cache-Control": "no-store"}

    @app.get(api)
    async def get_check_ins():
        return JSONResponse(await asyncio.to_thread(check_ins.view), headers=headers)

    @app.put(api)
    async def put_check_ins(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return JSONResponse({"error": "Scheduled calls must be sent as JSON."}, status_code=415, headers=headers)
        raw = await request.body()
        if len(raw) > 64 * 1024:
            return JSONResponse({"error": "The scheduled calls are too large."}, status_code=413, headers=headers)
        try:
            await asyncio.to_thread(check_ins.save, json.loads(raw))
        except ValueError as e:
            message = str(e) if isinstance(e, RulesError) else "Scheduled calls must be sent as JSON."
            return JSONResponse({"error": message}, status_code=400, headers=headers)
        return JSONResponse(await asyncio.to_thread(check_ins.view), headers=headers)

    @app.post(api + "/{call_id}/ring")
    async def ring_check_in_now(call_id: str):
        result = await check_ins.ring_now(call_id)
        if result is None:
            return JSONResponse({"error": "No such scheduled call."}, status_code=404, headers=headers)
        return JSONResponse({"result": result, **await asyncio.to_thread(check_ins.view)}, headers=headers)


# MARK: - Server


class WatchTalkServer(uvicorn.Server):
    """Prepares the acknowledgment once listening, and ends open sessions with `session.end(server_shutdown)`."""

    def __init__(self, config: uvicorn.Config, app: FastAPI):
        super().__init__(config)
        self._app = app

    async def startup(self, sockets=None):
        await super().startup(sockets)
        # In the background: calls are taken meanwhile, and start silently until their voice is ready.
        self._app.state.acknowledgments.start(self._app.state.tool_settings.current)
        # Section 6.16: only a running server rings on its own, never an app made in a test.
        self._app.state.check_ins.start()
        # closes turns a restart cut off, and starts the chat summaries.
        self._app.state.chat.start()

    async def shutdown(self, sockets=None):
        sessions = list(self._app.state.sessions)
        if sessions:
            await asyncio.gather(*(s.finish("server_shutdown") for s in sessions))
        await self._app.state.check_ins.stop()
        await self._app.state.chat.close()
        await self._app.state.ringer.close()
        await super().shutdown(sockets)
        # The sessions' runs are sent after their summaries; let them finish.
        if self._app.state.runs is not None:
            await self._app.state.runs.drain()


class _DenialHandshakeFilter(logging.Filter):
    """Drops a spurious uvicorn error line.

    uvicorn's websockets-sansio protocol logs "ASGI callable returned without
    completing handshake" after every denial response, although the 401 was
    sent. The rejection itself is logged by the endpoint.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return "without completing handshake" not in record.getMessage()


def configure_logging(level: str):
    # Pipecat logs prompts and transcripts at DEBUG; the default stays INFO
    # (SPEC section 8.4). See README "Logging".
    logger.remove()
    # Colors only on a terminal: loguru also colors under CI, and the log is parsed
    # (`watchtalk-latency`, `watchtalk-import-sessions`, the tests).
    logger.add(sys.stderr, level=level, colorize=sys.stderr.isatty())


def main():
    load_dotenv(SERVER_ROOT / ".env", override=False)
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"watchtalk-server: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    configure_logging(settings.log_level)
    try:
        warm_up(settings.profile, ToolSettingsStore(settings.settings_file, settings.profile_tools).current)
    except ConfigError as e:
        print(f"watchtalk-server: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    # Section 8.6: off unless WATCHTALK_MLFLOW_TRACKING_URI is set. A server that
    # is down now is tried again at a later session start.
    tracer = Tracer(settings.mlflow_tracking_uri, settings.mlflow_experiment, settings.mlflow_ui_url)
    tracer.connect()
    # one MLflow run per session, on the same tracking URI.
    commit = server_commit()
    about = server_about()
    runs = SessionRuns(
        settings.mlflow_tracking_uri,
        settings.mlflow_sessions_experiment,
        server_tags(settings.profile, commit),
    )
    if runs.enabled:
        logger.info(f"Logging each session as a run in MLflow experiment {runs.experiment!r}")
    app = create_app(settings, tracer, runs=runs, about=about)
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        ws="websockets-sansio",
        ws_per_message_deflate=False,  # Section 6.1: no extensions.
        ws_max_size=64 * 1024,  # Above the protocol limits; section 6.3 is enforced per message.
        lifespan="off",
        # uvicorn's request lines include the query string, so a token
        # wrongly put in a URL would be logged; keep them below the default level.
        access_log=settings.log_level == "DEBUG",
        log_level="debug" if settings.log_level == "DEBUG" else "warning",
        timeout_graceful_shutdown=5,
    )
    logging.getLogger("uvicorn.error").addFilter(_DenialHandshakeFilter())
    logger.info(
        f"WatchTalk server {about['version']} ({about['commit']}) on {settings.host}:{settings.port},"
        f" profile {settings.profile.name}"
    )
    try:
        WatchTalkServer(config, app).run()
    except KeyboardInterrupt:
        pass  # uvicorn re-raises SIGINT after its graceful shutdown.
