"""One WatchTalk session: one WebSocket, one Pipecat pipeline (SPEC sections 6 and 8)."""

import asyncio
import hmac
import os
import secrets
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from loguru import logger
from pipecat.frames.frames import ErrorFrame, InputAudioRawFrame, InterruptionWorkerFrame, TTSSpeakFrame
from pipecat.observers.user_bot_latency_observer import LatencyBreakdown, MeasuredFrom, UserBotLatencyObserver
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.workers.runner import WorkerRunner
from starlette.websockets import WebSocket

from watchtalk_server import codec, protocol
from watchtalk_server.acknowledgment import Acknowledgments, SpeakAcknowledgmentFrame
from watchtalk_server.check_ins import CHECK_IN_NOTE
from watchtalk_server.config import Settings
from watchtalk_server.eluvix import ELUVIX_TIERS
from watchtalk_server.frames import RouteInfoFrame
from watchtalk_server.metrics import SessionMetrics, ingress_route, summary_line
from watchtalk_server.openings import Openings, ring_key, voicemail_key
from watchtalk_server.pipelines import BuiltPipeline, Opening, build_pipeline, call_timing, opening_frames, voice_frames
from watchtalk_server.protocol import CloseCode, ProtocolError
from watchtalk_server.recordings import Recordings, SegmentRecorder
from watchtalk_server.session_runs import SessionRuns, model_tags
from watchtalk_server.tool_settings import ToolSettings, ToolSettingsStore
from watchtalk_server.tracing import Tracer
from watchtalk_server.transport import WatchTalkTransport
from watchtalk_server.turns import GapFiller, TurnTracker
from watchtalk_server.voicemail import Voicemail, Voicemails, callback_opening, ring_opening

if TYPE_CHECKING:
    from watchtalk_server.call_threads import CallLog, CallThreads
    from watchtalk_server.check_ins import CheckIns

SILENT_UPLINK_FRAME = bytes(protocol.UPLINK_FRAME_BYTES)
# How long a voice preview waits for the agent's current turn to stop.
PREVIEW_INTERRUPT_SECONDS = 1.0
DOWNLINK_SPLIT_BYTES = protocol.DOWNLINK_SAMPLE_RATE * 2 // 25  # 40 ms

# MARK: - WireSession


class WireSession:
    """Runs the wire protocol for one session, over one or more WebSockets.

    States: `awaiting_start` -> `starting` (pipeline setup) -> `ready` ->
    `ended`. Every outbound message goes through `_lock`, and the turn
    decisions (`TurnTracker`) are made while holding it, so control messages
    and audio leave in the order the rules in section 6.7 require. Only this
    class closes the socket, which keeps close codes (section 6.10) in one
    place.

    Resume (section 6.11): when the socket of a ready session drops without
    `session.end`, the session is parked instead of ended. The pipeline keeps
    its conversation, the agent's turn is interrupted, and nothing is sent.
    A new connection whose `session.start` carries this session's ID and
    resume token takes over: `websocket` is swapped and reading continues on
    the new socket. Without a resume within the window, the session ends as
    a client drop.
    """

    def __init__(
        self,
        websocket: WebSocket,
        settings: Settings,
        find_session: Callable[[str], "WireSession | None"] = lambda _: None,
        tracer: Tracer | None = None,
        tool_settings: ToolSettingsStore | None = None,
        answer_ring: Callable[[str | None], Any] = lambda _: None,
        runs: SessionRuns | None = None,
        recordings: Recordings | None = None,
        acknowledgments: Acknowledgments | None = None,
        voicemails: Voicemails | None = None,
        check_ins: "CheckIns | None" = None,
        openings: Openings | None = None,
        call_threads: "CallThreads | None" = None,
        user_id: str = "owner",
        device_id: str | None = None,
    ):
        self.websocket = websocket
        self.profile = settings.profile
        self.session_id = str(uuid.uuid4())
        self.resume_token = secrets.token_urlsafe(24)
        self.state = "awaiting_start"
        self.transcripts = False
        self.turns = TurnTracker()
        self.metrics = SessionMetrics(self.session_id, self.profile.name)
        self.metrics.route = ingress_route(websocket.headers)
        self.metrics.models = {
            key: value for key, value in model_tags(self.profile).items() if key not in ("profile", "kind")
        }
        self._lock = asyncio.Lock()
        self._closed = False
        self._client_ended = False
        self._ended = asyncio.Event()
        self._started = asyncio.Event()
        self._setup_failed = asyncio.Event()
        self._gap: GapFiller | None = None
        self._transport: WatchTalkTransport | None = None
        self._runner: WorkerRunner | None = None
        self._runner_task: asyncio.Task | None = None
        self._tasks: list[asyncio.Task] = []
        self._agent_text: list[str] = []
        self._uplink_seen = False
        self._find_session = find_session
        self._answer_ring = answer_ring
        # Section 6.13: this session answers the server's own ring, so the agent speaks first.
        self.answers_ring = False
        # the Watch played the acknowledgment it keeps as the call connected (section 6.12).
        self.watch_acknowledged = False
        self._codec_preference = settings.audio_codecs
        # Section 5.6: PCM unless the client offered a codec the server uses.
        self.codec = protocol.PCM
        self._uplink_decoder: codec.OpusDecoder | None = None
        self._downlink_encoder: codec.OpusEncoder | None = None
        self._resume_window = settings.resume_window_seconds
        self._worker: PipelineWorker | None = None
        self._parked = False
        self._park_task: asyncio.Task | None = None
        # Set, and replaced, whenever `websocket` is swapped by a resume.
        self._socket_changed = asyncio.Event()
        # Each socket a resume handed over, with an event set once the
        # session no longer uses it. Starlette sockets are not hashable.
        self._released: list[tuple[WebSocket, asyncio.Event]] = []
        # True when this connection resumed another session and ran none itself.
        self.handed_over = False
        # Section 6.5: the offered voice in use, or None for a profile without a voice list.
        self.voice: str | None = None
        # Serializes `voice.set` handling so changes apply in arrival order.
        self._voice_lock = asyncio.Lock()
        self._interruption_seen = asyncio.Event()
        # Section 8.6: MLflow traces of the agent's turns, when tracing is on.
        self._tracer = tracer
        self._tool_settings = tool_settings
        # each ended session is logged as one MLflow run, after the call.
        self._runs = runs
        # Section 8.10: the opt-in voice segment recording, when this call is one of those asked for.
        self._recordings = recordings
        self._recorder: SegmentRecorder | None = None
        # the prepared clips of the acknowledgment spoken once the call connects.
        self._acknowledgments = acknowledgments
        # Section 6.14: a ring's reason or a voicemail called back about, seeded before the greeting.
        self._voicemails = voicemails
        self._voicemail: Voicemail | None = None
        # a ring or voicemail about a scheduled check-in gives the agent `close_check_in`.
        self._check_ins = check_ins
        self.opening: Opening | None = None
        # the first line prepared for this ring or voicemail, by its key, and whether the Watch played it.
        self._openings = openings
        self._opening_key: str | None = None
        self.watch_played_opening = False
        # a Watch call's words and steps go into a chat thread.
        self._call_threads = call_threads
        self.call_log: "CallLog | None" = None
        self.tier_override: str | None = None
        self.user_id = user_id
        self.device_id = device_id

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def parked(self) -> bool:
        return self._parked

    # MARK: - Lifecycle

    async def run(self):
        """Runs the session to its end. The socket is already accepted."""
        try:
            start = await self._await_start()
            if start is None:
                return
            if start.resume and await self._hand_over(start.resume):
                return
            self.metrics.client = start.client
            self._set_codec(protocol.choose_codec(start.codecs, self._codec_preference))
            self.transcripts = start.transcripts and self.profile.allow_transcripts
            self._choose_start_voice(start.voice)
            ring = self._answer_ring(start.call_id)
            self.answers_ring = bool(ring)
            self.metrics.origin = "ring" if self.answers_ring else "watch"
            self._choose_opening(ring, start.voicemail_id, start.call_id)
            await self._open_call_log(ring)
            self.watch_acknowledged = start.acknowledged
            self.watch_played_opening = start.opening_played and self.opening is not None
            self.tier_override = start.tier if start.tier in ELUVIX_TIERS else None
            self.state = "starting"
            await self._run_pipeline()
        except Exception:
            logger.exception(f"Session {self.session_id} failed")
            await self.fail("internal_error")
        finally:
            for task in self._tasks:
                task.cancel()
            await self._stop_pipeline()
            if not self.handed_over:
                if not self.metrics.ended_by:
                    self.metrics.ended_by = "server"
                summary = self.metrics.as_dict()
                logger.info(summary_line(summary))
                if self._runs is not None:
                    self._runs.log(summary)
                await self._finish_recording(summary)
                if self.call_log is not None:
                    self.call_log.ended(self.metrics.ended_by)

    async def _await_start(self) -> protocol.StartRequest | None:
        """Waits up to 5 s for a valid `session.start` (rules 6.7.1, 6.5 start_timeout)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + protocol.START_TIMEOUT_SECONDS
        while True:
            try:
                message = await asyncio.wait_for(self.receive(), deadline - loop.time())
            except TimeoutError:
                await self.fail("start_timeout")
                return None
            if message["type"] == "websocket.disconnect":
                self._client_gone(message.get("code"))
                return None
            text = message.get("text")
            if text is None:
                continue  # Audio before session.ready is dropped silently (section 6.4).
            request = protocol.decode_object(text)
            if protocol.message_type(request) != "session.start":
                await self.fail("session_not_started")
                return None
            try:
                return protocol.parse_start(request)  # type: ignore[arg-type]
            except ProtocolError as e:
                if e.spec.fatal:
                    await self.fail(e.code)
                    return None
                await self._send([protocol.error(e.code)])

    def _choose_opening(self, ring: Any, voicemail_id: str | None, call_id: str | None = None):
        """A ring's reason, else the voicemail this call backs (section 6.14); a ring's call id wins."""
        if self.answers_ring:
            reason = getattr(ring, "reason", None)
            thread_opening = getattr(ring, "opening", None)
            if thread_opening is not None:
                # "Call me" from a chat thread, which the call goes on with.
                self.opening = Opening(list(thread_opening.messages), thread_opening.instruction)
                self._opening_key = ring_key(call_id) if call_id else None
            elif reason:
                self.opening = ring_opening(reason)
                self._opening_key = ring_key(call_id) if call_id else None
                self._attach_check_in(getattr(ring, "check_in", None))
            return
        if voicemail_id is None or self._voicemails is None:
            return
        voicemail = self._voicemails.get(voicemail_id)
        if voicemail is None:
            logger.info(f"Session {self.session_id}: unknown or expired voicemail; a normal call")
            return
        self._voicemail = voicemail
        zone = self._tool_settings.current.zone() if self._tool_settings is not None else None
        self.opening = callback_opening(voicemail, zone)
        self._opening_key = voicemail_key(voicemail.id)
        self._attach_check_in(voicemail.check_in)
        logger.info(f"Session {self.session_id}: calling back about voicemail {voicemail.id}")

    async def _open_call_log(self, ring: Any):
        """a Watch call writes to its chat thread: the one "Call me" rang from, the voicemail's it calls
        back about, or a new one. Test client and benchmark sessions write none."""
        if self._call_threads is None or self.metrics.client.get("platform") != "watchOS":
            return
        thread_id = getattr(ring, "thread_id", None)
        if thread_id is not None:
            origin = "thread"
        elif self.answers_ring:
            origin = "ring"
        elif self._voicemail is not None:
            origin = "callback"
            thread_id = await asyncio.to_thread(self._call_threads.voicemail_thread, self._voicemail)
        else:
            origin = "watch"
        self.call_log = self._call_threads.open(self.session_id, origin, thread_id, getattr(ring, "caller", None))
        if self.opening is not None:
            self.call_log.seeded_users = sum(1 for m in self.opening.messages if m.get("role") == "user")

    def _attach_check_in(self, encoded: str | None):
        if encoded is None or self._check_ins is None or self.opening is None:
            return
        self.opening.check_in = self._check_ins.call(encoded)
        if self.opening.check_in is not None:
            self.opening.messages.insert(0, {"role": "developer", "content": CHECK_IN_NOTE})
            logger.info(f"Session {self.session_id}: about check-in {encoded}")

    async def _run_pipeline(self):
        self._transport = WatchTalkTransport(self)
        traces = None
        if self._tracer is not None:
            self._tracer.connect_soon()
            traces = self._tracer.session(self.session_id, self.profile.name)
        # Section 8.7: this call keeps the settings saved before it started.
        snapshot = self._tool_settings.current if self._tool_settings is not None else None
        # A Watch that played its own copy of the clip as the call connected gets none from here (section 6.12).
        acknowledgment = None if self.watch_acknowledged else self._acknowledgment(snapshot)
        acknowledged = self.watch_acknowledged or acknowledgment is not None
        self.metrics.timing = call_timing(self.profile, snapshot or ToolSettings())
        # The acknowledgment takes the place of the profile's greeting, and of a ring's without a reason. A ring's
        # reason or a call back's voicemail is still spoken: right after the clip, which plays while the model
        # writes it (sections 6.13, 6.14).
        greet = self.opening is not None or ((self.answers_ring or self.profile.greeting) and not acknowledged)
        if acknowledged and self.opening is not None:
            self.opening.after_acknowledgment()
        # Section 6.17: a first line prepared before the call connected takes the model's place.
        prepared = self.opening is not None and (
            self.watch_played_opening or (self._openings is not None and self._openings.has(self._opening_key))
        )
        self._recorder = await self._start_recording()
        built = build_pipeline(
            self.profile, self._transport, os.environ, self.voice, traces, snapshot, greet and not prepared,
            recorder=self._recorder, opening=self.opening, cue_clip=self._cue_clip, call_log=self.call_log,
            session_id=self.session_id, tier_override=self.tier_override,
        )
        # Section 8.4: Pipecat's service metrics feed the latency
        # observer, which names each part of a reply's wait.
        latency = UserBotLatencyObserver()
        latency.event_handler("on_latency_breakdown")(self._on_latency_breakdown)
        worker = PipelineWorker(
            built.pipeline,
            params=PipelineParams(
                audio_in_sample_rate=protocol.UPLINK_SAMPLE_RATE,
                audio_out_sample_rate=protocol.DOWNLINK_SAMPLE_RATE,
                enable_metrics=True,
            ),
            observers=[latency],
            enable_rtvi=False,
            idle_timeout_secs=None,  # Section 6.9: no idle limit.
            processor_unusable_policy=ProcessorUnusablePolicy.CANCEL,
        )
        self._worker = worker
        worker.event_handler("on_pipeline_started")(self._on_pipeline_started)
        worker.event_handler("on_pipeline_error")(self._on_pipeline_error)
        self._transport.event_handler("on_client_disconnected")(self._on_client_disconnected)

        self._runner = WorkerRunner(handle_sigint=False)
        await self._runner.add_workers(worker)
        runner_task = self._runner_task = asyncio.create_task(self._runner.run())

        if not await self._wait_ready(runner_task, built):
            return
        await self._mark_ready()
        if self.watch_acknowledged:
            self.metrics.mark("acknowledgment:watch")
        if acknowledgment is not None:
            self.metrics.mark("acknowledgment")
            await worker.queue_frames([SpeakAcknowledgmentFrame(audio=acknowledgment)])
        if prepared:
            await self._open_with_prepared_line(worker, built)
        elif greet and built.greeting_frames:
            await worker.queue_frames(built.greeting_frames)

        ended = asyncio.create_task(self._ended.wait())
        await asyncio.wait({runner_task, ended}, return_when=asyncio.FIRST_COMPLETED)
        ended.cancel()
        if not self._closed:
            # The pipeline stopped on its own: a provider failed for good.
            await self.fail("provider_error")

    async def _open_with_prepared_line(self, worker: PipelineWorker, built: BuiltPipeline):
        """Plays the line prepared for this ring or call back, and puts it in the context as the agent's turn.

        Waits for one still being prepared (`openings.WAIT_SECONDS`); without one in time, the model writes the
        opening now, as older versions did. A line in another voice goes through the call's TTS. When the Watch played
        it already, only the context gets it.
        """
        assert self.opening is not None
        line = None
        if self._openings is not None and self._opening_key is not None:
            line = await self._openings.take(self._opening_key)
        if self._closed:
            return
        in_voice = line is not None and line.voice == self.profile.choose_voice(self.voice)
        if not self.watch_played_opening and (line is None or (built.context is None and not in_voice)):
            self.metrics.mark("opening:live")
            await worker.queue_frames(opening_frames(built, self.opening))
            return
        if built.context is not None:
            for message in self.opening.messages:
                built.context.add_message(message)
            if line is not None:
                built.context.add_message({"role": "assistant", "content": line.text})
                if self.call_log is not None:
                    self.call_log.said(line.text)
        if self.watch_played_opening:
            self.metrics.mark("opening:watch")
        elif in_voice:
            self.metrics.mark("opening:prepared")
            await worker.queue_frames([SpeakAcknowledgmentFrame(audio=line.pcm)])
        else:
            self.metrics.mark("opening:prepared_text")
            await worker.queue_frames([TTSSpeakFrame(line.text, append_to_context=False)])

    def _acknowledgment(self, snapshot: ToolSettings | None) -> bytes | None:
        """The clip this call plays as soon as it is ready, rings and call backs included, or None: off or not prepared yet."""
        if self._acknowledgments is None:
            return None
        return self._acknowledgments.clip(self.voice, snapshot or ToolSettings())

    def _cue_clip(self, line: str) -> bytes | None:
        """The prepared clip of a tool cue line in the call's current voice, or None."""
        if self._acknowledgments is None:
            return None
        return self._acknowledgments.cue_clip(self.voice, line)

    # MARK: - Recording

    async def _start_recording(self) -> SegmentRecorder | None:
        """A recorder when this is a Watch call on a pipeline profile and the settings ask for one more.

        Test client and benchmark sessions never use up a recording.
        """
        if self._recordings is None or self._tool_settings is None:
            return None
        if self.profile.kind != "pipeline" or self.metrics.client.get("platform") != "watchOS":
            return None
        if not await asyncio.to_thread(self._tool_settings.take_recording):
            return None
        try:
            recording = await asyncio.to_thread(self._recordings.start, self.session_id)
        except OSError as e:
            logger.warning(f"Session {self.session_id}: cannot record voice segments ({type(e).__name__})")
            return None
        logger.info(f"Session {self.session_id}: recording voice segments")
        return SegmentRecorder(recording, self.metrics.started)

    async def _finish_recording(self, summary: dict):
        if self._recorder is None:
            return
        try:
            await self._recorder.flush()
            await asyncio.to_thread(self._recorder.recording.finish, summary)
        except OSError as e:
            logger.warning(f"Session {self.session_id}: recording manifest not saved ({type(e).__name__})")

    async def _wait_ready(self, runner_task: asyncio.Task, built: BuiltPipeline) -> bool:
        """Rule 6.7.2: `session.ready` within 10 s of `session.start`, or a fatal error."""
        waiters = {
            asyncio.create_task(self._started.wait()),
            asyncio.create_task(self._setup_failed.wait()),
            asyncio.create_task(self._ended.wait()),
            runner_task,
        }
        await asyncio.wait(
            waiters, timeout=protocol.READY_TIMEOUT_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
        for waiter in waiters - {runner_task}:
            waiter.cancel()
        if self._closed:
            return False  # The client ended or left during setup.
        unusable = [p for p in built.processors if not p.is_usable]
        if not self._started.is_set() or self._setup_failed.is_set() or unusable:
            await self.fail("provider_unavailable")
            return False
        return True

    async def _mark_ready(self):
        self._gap = GapFiller(last_audio=time.monotonic())
        async with self._lock:
            if self._closed:
                return
            self.state = "ready"
            self.metrics.mark("ready")
            if self.call_log is not None:
                self.call_log.connected()
            await self._write(
                protocol.session_ready(
                    self.session_id,
                    self.transcripts,
                    self.resume_token,
                    codec=self.codec,
                    voice=self._voice_state(),
                )
            )
        self._tasks.append(asyncio.create_task(self._fill_uplink_gaps()))
        self._tasks.append(asyncio.create_task(self._limit_duration()))
        if self._voicemail is not None and self._voicemails is not None and self.state == "ready":
            # Section 6.14: the call back connected, so the voicemail is used up.
            await asyncio.to_thread(self._voicemails.store.delete, self._voicemail.id)

    async def _stop_pipeline(self):
        if self._runner:
            await self._runner.cancel(reason="session ended")
            self._runner = None
        if self._runner_task:
            try:
                await asyncio.wait_for(self._runner_task, timeout=5)
            except Exception:
                logger.warning(f"Session {self.session_id}: pipeline did not stop cleanly")
            self._runner_task = None

    async def _limit_duration(self):
        await asyncio.sleep(self.profile.max_duration_seconds)
        await self.finish("max_duration")

    # MARK: - Pipeline events

    async def _on_latency_breakdown(self, _observer, breakdown: LatencyBreakdown):
        # Replies to the user only; a greeting is timed from the connection.
        if breakdown.measured_from is MeasuredFrom.USER_SILENCE:
            self.metrics.latency_breakdown(
                breakdown.total_secs, [(c.key, c.duration_secs) for c in breakdown.contributions]
            )

    async def _on_pipeline_started(self, _worker, _frame):
        self._started.set()

    async def _on_pipeline_error(self, _worker, frame: ErrorFrame):
        # The error text can quote provider responses; Pipecat logs it already.
        logger.warning(f"Session {self.session_id}: pipeline error from {frame.processor}")
        if self.state == "starting":
            self._setup_failed.set()

    async def _on_client_disconnected(self, _transport, _websocket):
        self._client_gone(None)

    def _client_gone(self, code: int | None):
        """Section 6.10: a close or drop without `session.end` ends the session normally."""
        if not self._closed:
            self._closed = True
            self.state = "ended"
            self.metrics.ended_by = "client"
            self.metrics.close_code = code if code is not None else self.metrics.close_code
            logger.info(f"Session {self.session_id}: ended by client (close code {code})")
        self._end_connections()

    def _end_connections(self):
        self._parked = False
        if self._park_task:
            self._park_task.cancel()
            self._park_task = None
        for _, released in self._released:
            released.set()
        self._ended.set()

    # MARK: - Resume (section 6.11)

    def _resumable(self) -> bool:
        return self.state == "ready" and not self._closed and not self._client_ended

    def _park(self, code: int | None) -> bool:
        """The current socket is gone: wait for a resume instead of ending. False if not resumable."""
        if self._parked:
            return True
        if not self._resumable():
            return False
        self._parked = True
        self.metrics.close_code = code if code is not None else self.metrics.close_code
        logger.info(
            f"Session {self.session_id}: connection lost (close code {code}), "
            f"waiting up to {self._resume_window} s for a resume"
        )
        self._interrupt_agent()
        self._park_task = asyncio.create_task(self._expire_park())
        return True

    async def _expire_park(self):
        await asyncio.sleep(self._resume_window)
        if self._parked:
            logger.info(f"Session {self.session_id}: not resumed in time")
            self._park_task = None
            self._client_gone(self.metrics.close_code)

    def _interrupt_agent(self):
        """Ends the open agent turn without messages and stops the agent's output."""
        self.turns.open = False
        if self._worker:
            self._tasks.append(asyncio.create_task(self._worker.queue_frame(InterruptionWorkerFrame())))

    async def _hand_over(self, request: protocol.ResumeRequest) -> bool:
        """This connection resumes another session; returns once that session lets the socket go."""
        target = self._find_session(request.session_id)
        if target is None or target is self or not await target.resume(self.websocket, request.token):
            logger.info(f"Session {self.session_id}: resume not possible, starting a new session")
            return False
        self.handed_over = True
        self._closed = True
        return True

    async def resume(self, websocket: WebSocket, token: str) -> bool:
        """Moves this session onto `websocket`, then waits until the session stops using it."""
        async with self._lock:
            if not self._resumable() or not hmac.compare_digest(token, self.resume_token):
                return False
            old = self.websocket
            if not self._parked:
                # The old socket has not dropped yet from the server's side.
                self._interrupt_agent()
            self._parked = False
            if self._park_task:
                self._park_task.cancel()
                self._park_task = None
            for previous, event in self._released:
                if previous is old:
                    event.set()
            released = asyncio.Event()
            self._released.append((websocket, released))
            self.websocket = websocket
            self._socket_changed.set()
            self._socket_changed = asyncio.Event()
            self.resume_token = secrets.token_urlsafe(24)
            self.metrics.resumes += 1
            # The client's encoder and decoder start over on the new connection.
            self._set_codec(self.codec)
            if self._gap:
                self._gap.audio_received(time.monotonic())
            await self._write(
                protocol.session_ready(
                    self.session_id,
                    self.transcripts,
                    self.resume_token,
                    resumed=True,
                    codec=self.codec,
                    voice=self._voice_state(),
                )
            )
        logger.info(f"Session {self.session_id}: resumed ({self.metrics.resumes})")
        self._tasks.append(asyncio.create_task(self._close_quietly(old)))
        await released.wait()
        return True

    @staticmethod
    async def _close_quietly(websocket: WebSocket):
        try:
            await asyncio.wait_for(websocket.close(code=int(CloseCode.GOING_AWAY)), 1)
        except Exception:
            pass

    # MARK: - Inbound

    async def receive(self) -> dict[str, Any]:
        """Reads one message, enforcing the section 6.3 size limits (close 1009).

        A drop of a ready session parks it (section 6.11): this call then
        waits for the resumed socket and reads from it, so the pipeline never
        sees the gap.
        """
        while True:
            if self._closed:
                return {"type": "websocket.disconnect", "code": self.metrics.close_code}
            websocket, changed = self.websocket, self._socket_changed
            if self._parked:
                await _first_of(changed.wait(), self._ended.wait())
                continue
            message = await _first_of(websocket.receive(), changed.wait())
            if not isinstance(message, dict):
                continue  # A resume replaced the socket while waiting.
            if message["type"] != "websocket.disconnect":
                break
            if websocket is not self.websocket:
                continue
            if self._park(message.get("code")):
                continue
            self.metrics.close_code = message.get("code")
            return message
        data, text = message.get("bytes"), message.get("text")
        if (data is not None and len(data) > protocol.MAX_UPLINK_BINARY) or (
            text is not None and protocol.text_too_large(text)
        ):
            logger.info(f"Session {self.session_id}: message over the size limit")
            await self.finish(None, CloseCode.MESSAGE_TOO_BIG)
            return {"type": "websocket.disconnect", "code": CloseCode.MESSAGE_TOO_BIG}
        return message

    def _set_codec(self, name: str):
        self.codec = name
        self.metrics.codec = name
        if name == protocol.OPUS:
            self._uplink_decoder = codec.uplink_decoder()
            self._downlink_encoder = codec.downlink_encoder()

    def admit_uplink(self, data: bytes) -> bytes | None:
        """The PCM of an uplink audio frame that enters the pipeline, or None (sections 5.6, 6.4)."""
        if self.state != "ready" or self._client_ended or self._parked:
            return None
        if not protocol.valid_audio_frame(data, protocol.MAX_UPLINK_BINARY, self.codec):
            logger.warning(f"Session {self.session_id}: dropped uplink frame of {len(data)} bytes")
            return None
        if not self._uplink_seen:
            self._uplink_seen = True
            self.metrics.mark("first_uplink")
        if self._uplink_decoder:
            pcm = self._uplink_decoder.decode(data)
            if not pcm:
                logger.warning(f"Session {self.session_id}: dropped undecodable uplink packet of {len(data)} bytes")
                return None
            data = pcm
        if self._gap:
            self._gap.audio_received(time.monotonic())
        return data

    async def handle_text(self, text: str):
        """Handles a control message after `session.start` (sections 6.5, 6.7, 6.9)."""
        try:
            if self._closed:
                return
            message = protocol.decode_object(text)
            try:
                type_ = protocol.check_envelope(message)
            except ProtocolError as e:
                await self._send([protocol.error(e.code)])
                return
            if type_ not in protocol.CLIENT_TYPES:
                logger.info(f"Session {self.session_id}: ignored message type {type_[:64]!r}")
                return
            if type_ == "session.start" or self._client_ended:
                await self._send([protocol.error("unexpected_message")])
                return
            if type_ == "voice.set":
                await self._handle_voice_set(message)  # type: ignore[arg-type]
                return
            try:
                reason = protocol.parse_end_reason(message)  # type: ignore[arg-type]
            except ProtocolError as e:
                await self._send([protocol.error(e.code)])
                return
            self._client_ended = True
            self.metrics.ended_by = f"client:{reason}"
            self.metrics.client_stats = protocol.parse_client_stats(message)
            await self.finish("client_requested")
        except Exception:
            logger.exception(f"Session {self.session_id}: failed handling a message")
            await self.fail("internal_error")

    # MARK: - Voice (sections 6.5, 8.3)

    def _choose_start_voice(self, requested: str | None):
        self.voice = self.profile.choose_voice(requested)
        self.metrics.voice = self.voice
        if requested is not None and self.voice != requested:
            logger.info(f"Session {self.session_id}: requested voice not offered, using the default")

    def _voice_state(self) -> protocol.VoiceState | None:
        if self.voice is None:
            return None
        return protocol.VoiceState(
            voices=[(v.id, v.name) for v in self.profile.voices],
            current=self.voice,
            changes_in_call=self.profile.voice_changes_in_call,
        )

    async def _handle_voice_set(self, message: dict[str, Any]):
        """`voice.set`: switch voice for the next sentence and optionally speak a preview."""
        if self.state != "ready" or self._parked or not self.profile.voice_changes_in_call:
            await self._send([protocol.error("unexpected_message")])
            return
        try:
            voice, preview = protocol.parse_voice_set(message)
        except ProtocolError as e:
            await self._send([protocol.error(e.code)])
            return
        if not self.profile.offers_voice(voice):
            await self._send([protocol.error("invalid_message")])
            return
        self.voice = self.metrics.voice = voice
        self.metrics.voice_changes += 1
        self.metrics.mark("voice_preview" if preview else "voice_set")
        # Not awaited here: a preview waits for the agent's turn to stop,
        # and the input transport must keep reading uplink audio meanwhile.
        self._tasks.append(asyncio.create_task(self._apply_voice(voice, preview)))

    async def _apply_voice(self, voice: str, preview: bool):
        async with self._voice_lock:
            if self._closed or not self._worker:
                return
            if preview:
                # The preview is a turn of its own: stop the agent's current
                # turn first (playback.clear, stopped(interrupted), rule 4).
                self._interruption_seen.clear()
                await self._worker.queue_frame(InterruptionWorkerFrame())
                try:
                    await asyncio.wait_for(self._interruption_seen.wait(), PREVIEW_INTERRUPT_SECONDS)
                except TimeoutError:
                    logger.warning(f"Session {self.session_id}: preview did not see the interruption")
            await self._worker.queue_frames(voice_frames(voice, preview))

    async def _fill_uplink_gaps(self):
        """Feeds silence for uplink gaps over 200 ms (section 6.4)."""
        while not self._closed:
            await asyncio.sleep(protocol.UPLINK_FRAME_SECONDS)
            # While parked no silence is fed: a user turn cut off by the drop
            # continues after the resume instead of ending on silence.
            if self._client_ended or self._parked or not self._gap or not self._transport:
                continue
            for _ in range(self._gap.silence_due(time.monotonic())):
                await self._transport.input().push_audio_frame(
                    InputAudioRawFrame(
                        audio=SILENT_UPLINK_FRAME,
                        sample_rate=protocol.UPLINK_SAMPLE_RATE,
                        num_channels=1,
                    )
                )

    # MARK: - Outbound

    async def on_bot_started(self):
        async with self._lock:
            if self._parked:
                self._interrupt_agent()  # Nobody is listening (section 6.11).
            elif self.state == "ready":
                self.metrics.mark("bot_started")
                await self._write_all(self.turns.bot_started())

    async def on_bot_stopped(self):
        async with self._lock:
            if self.state == "ready":
                self.metrics.mark("bot_stopped")
                await self._write_all(self.turns.bot_stopped())
                await self._flush_agent_text()

    async def on_interruption(self):
        self._interruption_seen.set()
        async with self._lock:
            if self.state == "ready":
                self.metrics.mark("interrupted")
                await self._write_all(self.turns.interrupted())
                self.metrics.interruptions = self.turns.interruptions
                await self._flush_agent_text()

    async def send_audio(self, data: bytes):
        """Sends downlink audio only inside an open turn (rules 6.4, 6.7.3, 6.7.4)."""
        async with self._lock:
            if self._closed or self.state != "ready" or self._client_ended:
                return
            first = not self.turns.audio_sent
            if not self.turns.admit_audio():
                return
            if first:
                self.metrics.first_agent_audio()
            for start in range(0, len(data), DOWNLINK_SPLIT_BYTES):
                chunk = data[start : start + DOWNLINK_SPLIT_BYTES]
                if self._downlink_encoder:
                    for packet in self._downlink_encoder.encode(chunk):
                        await self._write(packet)
                else:
                    await self._write(chunk)

    async def on_user_transcript(self, text: str, final: bool):
        if self.transcripts and text:
            await self._send([protocol.transcript("user", text, final)])

    def on_agent_text(self, text: str):
        if self.transcripts and text:
            self._agent_text.append(text)

    async def on_agent_route(self, frame: RouteInfoFrame):
        if self.state == "ready":
            await self._send(
                [protocol.agent_route(frame.upstream, frame.model, frame.tier, frame.local, frame.cost_usd)]
            )

    async def _flush_agent_text(self):
        if self._agent_text:
            text = " ".join(self._agent_text)
            self._agent_text.clear()
            await self._write(protocol.transcript("agent", text, True))

    async def fail(self, code: str):
        """Fatal error: `error`, `session.end(error)`, close with the listed code (section 6.5)."""
        spec = protocol.ERRORS[code]
        assert spec.fatal and spec.close_code is not None
        logger.info(f"Session {self.session_id}: fatal {code}")
        await self.finish("error", spec.close_code, error_code=code)

    async def finish(
        self,
        reason: str | None,
        close_code: CloseCode = CloseCode.NORMAL,
        error_code: str | None = None,
    ):
        """Sends the closing messages and closes the socket, once (rule 6.7.6)."""
        async with self._lock:
            if self._closed:
                return
            if error_code:
                await self._write(protocol.error(error_code))
            if reason:
                await self._write(protocol.session_end(reason))
                self.metrics.end_reason = reason
            if self._closed:
                return  # The client went away while we were writing.
            self._closed = True
            self.state = "ended"
            self.metrics.close_code = int(close_code)
            if not self._parked:
                try:
                    await self.websocket.close(code=int(close_code))
                except Exception:
                    pass
        self._end_connections()

    async def _send(self, messages: list[dict[str, Any]]):
        async with self._lock:
            await self._write_all(messages)

    async def _write_all(self, messages: list[dict[str, Any]]):
        for message in messages:
            await self._write(message)

    async def _write(self, payload: dict[str, Any] | bytes):
        """Writes one message. Caller holds `_lock`. Dropped while parked."""
        if self._closed or self._parked:
            return
        try:
            if isinstance(payload, bytes):
                await self.websocket.send_bytes(payload)
            else:
                await self.websocket.send_text(protocol.encode(payload))
        except Exception:
            # The client is gone: park if the session can be resumed.
            if not self._park(None):
                self._client_gone(None)


# MARK: - Helpers


async def _first_of(*awaitables):
    """Returns the result of whichever awaitable finishes first and cancels the rest."""
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # In argument order, so a message that arrived together with a
        # socket change is not lost.
        return next(task for task in tasks if task.done()).result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
