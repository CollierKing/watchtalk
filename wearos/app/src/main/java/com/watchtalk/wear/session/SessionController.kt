package com.watchtalk.wear.session

import com.watchtalk.wear.audio.AudioEngining
import com.watchtalk.wear.audio.WavPlayer
import com.watchtalk.wear.audio.WireOpusDecoder
import com.watchtalk.wear.audio.WireOpusEncoder
import com.watchtalk.wear.network.AgentSocketing
import com.watchtalk.wear.network.ApiRequestException
import com.watchtalk.wear.network.OpeningDownload
import com.watchtalk.wear.network.OpeningSource
import com.watchtalk.wear.network.SocketEvent
import com.watchtalk.wear.network.Voicemail
import com.watchtalk.wear.network.WatchTalkApiClient
import com.watchtalk.wear.protocol.CallStats
import com.watchtalk.wear.protocol.ClientInfo
import com.watchtalk.wear.protocol.ClientMessage
import com.watchtalk.wear.protocol.ResumeInfo
import com.watchtalk.wear.protocol.ServerMessage
import com.watchtalk.wear.protocol.WireAudioFormat
import com.watchtalk.wear.protocol.WireCodec
import com.watchtalk.wear.protocol.WireProtocol
import com.watchtalk.wear.settings.ServerConfigResult
import com.watchtalk.wear.settings.ServerConfiguration
import com.watchtalk.wear.settings.VoiceSettings
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * WatchTalk call state machine (SPEC §4.3–4.5, §5, §6).
 */
class SessionController(
    private val scope: CoroutineScope,
    private val socket: AgentSocketing,
    private val audio: AudioEngining,
    private val api: WatchTalkApiClient,
    private val clientInfo: ClientInfo,
    val voices: VoiceSettings,
    private val acknowledgments: AcknowledgmentStore = AcknowledgmentStore(),
    private val audioCodecs: List<String> = listOf(WireCodec.OPUS),
    private val configurationProvider: () -> ServerConfigResult,
    private val hasMicPermission: () -> Boolean = { true },
    private val onCallServiceState: ((Phase, Boolean) -> Unit)? = null,
    private val clockMs: () -> Long = { System.currentTimeMillis() },
) {
    enum class Activity {
        LISTENING,
        AGENT_SPEAKING,
        RECONNECTING,
    }

    sealed interface Phase {
        data object Idle : Phase
        data object Starting : Phase
        data object Connecting : Phase
        data class Active(val activity: Activity) : Phase
        data object Ending : Phase
        data class Failed(val failure: CallFailure, val detail: String? = null) : Phase
    }

    private val _phase = MutableStateFlow<Phase>(Phase.Idle)
    val phase: StateFlow<Phase> = _phase.asStateFlow()

    private val _isMuted = MutableStateFlow(false)
    val isMuted: StateFlow<Boolean> = _isMuted.asStateFlow()

    private val _transcript = MutableStateFlow<String?>(null)
    val transcript: StateFlow<String?> = _transcript.asStateFlow()

    private val _routeInfo = MutableStateFlow<ServerMessage.AgentRoute?>(null)
    val routeInfo: StateFlow<ServerMessage.AgentRoute?> = _routeInfo.asStateFlow()

    private var activeServer: ServerConfiguration? = null
    private var voicemailId: String? = null
    private var resumeInfo: ResumeInfo? = null
    private var playedAcknowledgment = false
    private var playedOpening = false
    private var discardingAudio = false
    private var uplinkEncoder: WireOpusEncoder? = null
    private var downlinkDecoder: WireOpusDecoder? = null
    private var connectAttempts = 0
    private var reconnectAttempts = 0

    private var callStartedAtMs: Long = 0L
    private var readyMs: Int? = null
    private var acknowledgmentMs: Int? = null
    private var downlinkPackets = 0
    private var downlinkBytes = 0
    private var decodeFailures = 0
    private var droppedInactive = 0
    private var droppedDiscarding = 0
    private var droppedInvalid = 0
    private var framesEnqueued = 0
    private var agentTurns = 0
    private var clears = 0
    private var netDirect = false

    private var openTimeoutJob: Job? = null
    private var readyTimeoutJob: Job? = null
    private var reconnectWindowJob: Job? = null
    private var reconnectDelayJob: Job? = null
    private var hangupTimeoutJob: Job? = null

    init {
        socket.onEvent = { event ->
            scope.launch { handleSocketEvent(event) }
        }
        audio.onUplinkFrame = { frame ->
            handleUplinkPcm(frame)
        }
        audio.onFailure = {
            scope.launch { fail(CallFailure.AUDIO_UNAVAILABLE) }
        }
    }

    fun start() {
        begin(callbackVoicemailId = null)
    }

    fun callBack(voicemailId: String) {
        begin(callbackVoicemailId = voicemailId)
    }

    fun reportMissingMicPermission() {
        updatePhase(Phase.Failed(CallFailure.MIC_PERMISSION_REQUIRED))
    }

    fun clearTransientServerFailure() {
        val current = _phase.value
        if (current is Phase.Failed &&
            (current.failure == CallFailure.SERVER_UNREACHABLE || current.failure == CallFailure.TOKEN_REJECTED)
        ) {
            updatePhase(Phase.Idle)
        }
    }

    fun toggleMute() {
        if (_phase.value !is Phase.Active) return
        val next = !_isMuted.value
        _isMuted.value = next
        audio.isMuted = next
        onCallServiceState?.invoke(_phase.value, next)
    }

    fun end() {
        when (_phase.value) {
            Phase.Idle, is Phase.Failed, Phase.Ending -> return
            else -> Unit
        }
        cancelAllTimers()
        updatePhase(Phase.Ending)
        audio.stop()

        val sentEnd = socket.send(
            ClientMessage.SessionEnd(
                reason = ClientMessage.EndReason.USER_HANGUP,
                stats = snapshotStats(),
            )
        )
        if (!sentEnd) {
            socket.cancel()
            finishToIdle()
            return
        }
        hangupTimeoutJob = scope.launch {
            delay(HANGUP_WAIT_MS)
            socket.close(WireProtocol.CloseCode.NORMAL)
            finishToIdle()
        }
    }

    private fun begin(callbackVoicemailId: String?) {
        when (_phase.value) {
            Phase.Idle, is Phase.Failed -> Unit
            else -> return
        }
        if (!hasMicPermission()) {
            updatePhase(Phase.Failed(CallFailure.MIC_PERMISSION_REQUIRED))
            return
        }
        val server = when (val cfg = configurationProvider()) {
            is ServerConfigResult.Success -> cfg.config
            is ServerConfigResult.Failure -> {
                updatePhase(Phase.Failed(CallFailure.NOT_CONFIGURED))
                return
            }
        }

        resetPerCallCounters()
        activeServer = server
        voicemailId = callbackVoicemailId
        callStartedAtMs = clockMs()
        _isMuted.value = false
        _transcript.value = null
        audio.isMuted = false

        updatePhase(Phase.Starting)

        if (!audio.start()) {
            fail(CallFailure.AUDIO_UNAVAILABLE)
            return
        }

        scope.launch {
            playOpeningOrAcknowledgment(server, callbackVoicemailId)
            if (_phase.value != Phase.Starting) return@launch
            updatePhase(Phase.Connecting)
            openSocketAttempt()
        }
    }

    private suspend fun playOpeningOrAcknowledgment(
        server: ServerConfiguration,
        callbackVoicemailId: String?,
    ) {
        val voiceId = voices.effectiveVoiceId()
        if (callbackVoicemailId != null && !voiceId.isNullOrBlank()) {
            try {
                when (val opening = api.opening(OpeningSource.VoicemailCallback(callbackVoicemailId), voiceId, server)) {
                    is OpeningDownload.Clip -> {
                        if (audio.enqueueWavClip(opening.wav)) {
                            playedOpening = true
                            return
                        }
                    }
                    OpeningDownload.Preparing -> Unit
                }
            } catch (_: Exception) {}
        }

        val ackWav = acknowledgments.cachedWav(server, voiceId)
        if (ackWav != null && audio.enqueueWavClip(ackWav)) {
            playedAcknowledgment = true
            acknowledgmentMs = (clockMs() - callStartedAtMs).toInt().coerceAtLeast(0)
        }
    }

    private fun openSocketAttempt() {
        val server = activeServer ?: return
        connectAttempts += 1
        openTimeoutJob?.cancel()
        openTimeoutJob = scope.launch {
            delay(SOCKET_OPEN_TIMEOUT_MS)
            handleConnectionDrop(httpStatus = null, detail = "Open timeout")
        }
        socket.open(server)
    }

    private fun handleSocketEvent(event: SocketEvent) {
        when (event) {
            is SocketEvent.Opened -> {
                if (_phase.value == Phase.Ending || _phase.value == Phase.Idle || _phase.value is Phase.Failed) {
                    socket.cancel()
                    return
                }
                openTimeoutJob?.cancel()
                netDirect = event.isDirectNetwork

                val isResuming = resumeInfo != null
                val startMsg = ClientMessage.SessionStart(
                    client = clientInfo,
                    transcripts = true,
                    resume = resumeInfo,
                    audioCodecs = audioCodecs,
                    voice = voices.selectedVoiceId.value,
                    voicemailId = if (isResuming) null else voicemailId,
                    acknowledged = !isResuming && playedAcknowledgment,
                    openingPlayed = !isResuming && playedOpening,
                    tier = voices.selectedTier.value,
                )
                socket.send(startMsg)
                readyTimeoutJob?.cancel()
                readyTimeoutJob = scope.launch {
                    delay(SESSION_READY_TIMEOUT_MS)
                    if (_phase.value is Phase.Active) {
                        handleConnectionDrop(httpStatus = null, detail = "Resume timeout")
                    } else {
                        fail(CallFailure.AGENT_UNAVAILABLE, "Ready timeout")
                    }
                }
            }

            is SocketEvent.Control -> handleServerControl(event.message)

            is SocketEvent.Audio -> handleDownlinkFrame(event.bytes)

            is SocketEvent.Closed -> {
                if (_phase.value == Phase.Ending) {
                    hangupTimeoutJob?.cancel()
                    finishToIdle()
                    return
                }
                handleConnectionDrop(httpStatus = null, detail = "Closed (${event.code})")
            }

            is SocketEvent.Failed -> {
                if (_phase.value == Phase.Ending) {
                    hangupTimeoutJob?.cancel()
                    finishToIdle()
                    return
                }
                handleConnectionDrop(
                    httpStatus = event.httpStatus,
                    detail = event.httpStatus?.let { "HTTP $it" } ?: event.errorName,
                )
            }
        }
    }

    private fun handleServerControl(msg: ServerMessage) {
        when (msg) {
            is ServerMessage.SessionReady -> {
                readyTimeoutJob?.cancel()
                reconnectWindowJob?.cancel()
                reconnectDelayJob?.cancel()
                reconnectAttempts = 0

                if (readyMs == null) {
                    readyMs = (clockMs() - callStartedAtMs).toInt().coerceAtLeast(0)
                }

                resumeInfo = msg.resumeToken?.let { token ->
                    ResumeInfo(sessionId = msg.sessionId, token = token)
                }

                if (msg.voices != null) {
                    voices.updateCatalog(msg.voices)
                }

                uplinkEncoder = if (msg.audio.uplink.encoding == WireCodec.OPUS) {
                    WireOpusEncoder(msg.audio.uplink.sampleRate)
                } else {
                    null
                }
                downlinkDecoder = if (msg.audio.downlink.encoding == WireCodec.OPUS) {
                    WireOpusDecoder(msg.audio.downlink.sampleRate)
                } else {
                    null
                }

                discardingAudio = false
                updatePhase(Phase.Active(Activity.LISTENING))
            }

            ServerMessage.AgentSpeakingStarted -> {
                if (_phase.value is Phase.Active) {
                    discardingAudio = false
                    agentTurns += 1
                    updatePhase(Phase.Active(Activity.AGENT_SPEAKING))
                }
            }

            is ServerMessage.AgentSpeakingStopped -> {
                if (_phase.value is Phase.Active) {
                    updatePhase(Phase.Active(Activity.LISTENING))
                }
            }

            ServerMessage.PlaybackClear -> {
                clears += 1
                discardingAudio = true
                audio.clearPlayback()
                if (_phase.value == Phase.Active(Activity.AGENT_SPEAKING)) {
                    updatePhase(Phase.Active(Activity.LISTENING))
                }
            }

            is ServerMessage.Transcript -> {
                if (msg.text.isNotBlank()) {
                    _transcript.value = msg.text.trim()
                }
            }

            is ServerMessage.AgentRoute -> {
                _routeInfo.value = msg
            }

            is ServerMessage.SessionEnd -> {
                if (_phase.value == Phase.Ending) {
                    hangupTimeoutJob?.cancel()
                    socket.close(WireProtocol.CloseCode.NORMAL)
                    finishToIdle()
                } else if (msg.reason == ServerMessage.EndReason.Error) {
                    fail(CallFailure.AGENT_UNAVAILABLE, "Server error")
                } else {
                    cancelAllTimers()
                    audio.stop()
                    socket.close(WireProtocol.CloseCode.NORMAL)
                    finishToIdle()
                }
            }

            is ServerMessage.ErrorMessage -> {
                if (msg.fatal) {
                    val failure = when (msg.code) {
                        "unauthorized", "forbidden" -> CallFailure.TOKEN_REJECTED
                        else -> CallFailure.AGENT_UNAVAILABLE
                    }
                    fail(failure, msg.code)
                }
            }

            is ServerMessage.Unknown -> Unit
        }
    }

    private fun handleUplinkPcm(pcm16kMono: ByteArray) {
        val currentPhase = _phase.value
        if (currentPhase !is Phase.Active || currentPhase.activity == Activity.RECONNECTING || _isMuted.value) {
            return
        }
        val encoder = uplinkEncoder
        if (encoder != null) {
            for (packet in encoder.encode(pcm16kMono)) {
                socket.sendAudio(packet)
            }
        } else if (WireAudioFormat.UPLINK.isValidFrame(pcm16kMono.size)) {
            socket.sendAudio(pcm16kMono)
        }
    }

    private fun handleDownlinkFrame(bytes: ByteArray) {
        downlinkPackets += 1
        downlinkBytes += bytes.size

        val currentPhase = _phase.value
        if (currentPhase !is Phase.Active || currentPhase.activity == Activity.RECONNECTING) {
            droppedInactive += 1
            return
        }
        if (discardingAudio) {
            droppedDiscarding += 1
            return
        }

        val decoder = downlinkDecoder
        val pcm = if (decoder != null) {
            val decoded = decoder.decode(bytes)
            if (decoded == null) {
                decodeFailures += 1
                return
            }
            decoded
        } else {
            if (!WireAudioFormat.DOWNLINK.isValidFrame(bytes.size)) {
                droppedInvalid += 1
                return
            }
            bytes
        }

        framesEnqueued += 1
        audio.enqueueDownlinkPcm(pcm)
    }

    private fun handleConnectionDrop(httpStatus: Int?, detail: String?) {
        openTimeoutJob?.cancel()
        readyTimeoutJob?.cancel()
        socket.cancel()

        if (httpStatus == 401 || httpStatus == 403 || httpStatus == 429) {
            fail(CallFailure.TOKEN_REJECTED, "HTTP $httpStatus")
            return
        }

        val currentPhase = _phase.value
        if (currentPhase is Phase.Active) {
            if (resumeInfo == null) {
                fail(CallFailure.CONNECTION_LOST, detail)
                return
            }
            if (currentPhase.activity != Activity.RECONNECTING) {
                audio.clearPlayback()
                updatePhase(Phase.Active(Activity.RECONNECTING))
                reconnectAttempts = 0
                reconnectWindowJob?.cancel()
                reconnectWindowJob = scope.launch {
                    delay(RECONNECT_WINDOW_MS)
                    fail(CallFailure.CONNECTION_LOST, "Reconnect window expired")
                }
            }
            val delayMs = RECONNECT_DELAYS_MS[minOf(reconnectAttempts, RECONNECT_DELAYS_MS.lastIndex)]
            reconnectAttempts += 1
            reconnectDelayJob?.cancel()
            reconnectDelayJob = scope.launch {
                if (delayMs > 0) delay(delayMs)
                val server = activeServer ?: return@launch
                openTimeoutJob?.cancel()
                openTimeoutJob = scope.launch {
                    delay(SOCKET_OPEN_TIMEOUT_MS)
                    handleConnectionDrop(httpStatus = null, detail = "Reconnect open timeout")
                }
                socket.open(server)
            }
            return
        }

        if (connectAttempts < MAX_INITIAL_CONNECT_ATTEMPTS && httpStatus == null) {
            openSocketAttempt()
            return
        }

        fail(CallFailure.SERVER_UNREACHABLE, detail)
    }

    private fun fail(failure: CallFailure, detail: String? = null) {
        cancelAllTimers()
        audio.stop()
        socket.cancel()
        val server = activeServer
        activeServer = null
        updatePhase(Phase.Failed(failure, detail))
        refreshAcknowledgmentAfterCall(server)
    }

    private fun finishToIdle() {
        cancelAllTimers()
        val server = activeServer
        activeServer = null
        _isMuted.value = false
        _transcript.value = null
        _routeInfo.value = null
        updatePhase(Phase.Idle)
        refreshAcknowledgmentAfterCall(server)
    }

    private fun refreshAcknowledgmentAfterCall(server: ServerConfiguration?) {
        if (server == null) return
        val voiceId = voices.effectiveVoiceId() ?: return
        scope.launch {
            acknowledgments.refresh(api, server, voiceId)
        }
    }

    private fun updatePhase(newPhase: Phase) {
        if (_phase.value == newPhase) return
        _phase.value = newPhase
        onCallServiceState?.invoke(newPhase, _isMuted.value)
    }

    private fun snapshotStats(): CallStats = CallStats(
        readyMs = readyMs,
        downlinkPackets = downlinkPackets,
        downlinkBytes = downlinkBytes,
        decodeFailures = decodeFailures,
        droppedInactive = droppedInactive,
        droppedDiscarding = droppedDiscarding,
        droppedInvalid = droppedInvalid,
        framesEnqueued = framesEnqueued,
        agentTurns = agentTurns,
        clears = clears,
        acknowledgmentMs = acknowledgmentMs,
        netDirect = netDirect,
    )

    private fun resetPerCallCounters() {
        _routeInfo.value = null
        resumeInfo = null
        playedAcknowledgment = false
        playedOpening = false
        discardingAudio = false
        uplinkEncoder = null
        downlinkDecoder = null
        connectAttempts = 0
        reconnectAttempts = 0
        readyMs = null
        acknowledgmentMs = null
        downlinkPackets = 0
        downlinkBytes = 0
        decodeFailures = 0
        droppedInactive = 0
        droppedDiscarding = 0
        droppedInvalid = 0
        framesEnqueued = 0
        agentTurns = 0
        clears = 0
        netDirect = false
    }

    private fun cancelAllTimers() {
        openTimeoutJob?.cancel()
        readyTimeoutJob?.cancel()
        reconnectWindowJob?.cancel()
        reconnectDelayJob?.cancel()
        hangupTimeoutJob?.cancel()
        openTimeoutJob = null
        readyTimeoutJob = null
        reconnectWindowJob = null
        reconnectDelayJob = null
        hangupTimeoutJob = null
    }

    companion object {
        const val SOCKET_OPEN_TIMEOUT_MS = 5_000L
        const val SESSION_READY_TIMEOUT_MS = 12_000L
        const val HANGUP_WAIT_MS = 1_000L
        const val RECONNECT_WINDOW_MS = 20_000L
        val RECONNECT_DELAYS_MS = longArrayOf(0L, 500L, 1_000L, 2_000L, 4_000L)
        const val MAX_INITIAL_CONNECT_ATTEMPTS = 2
    }
}

/**
 * Monitors the active route's server status for the Start screen dot (SPEC §6.15),
 * and refreshes waiting voicemails & cached voice acknowledgment clips when live.
 */
class ServerStatusController(
    private val scope: CoroutineScope,
    private val api: WatchTalkApiClient,
    private val voices: VoiceSettings,
    private val acknowledgments: AcknowledgmentStore,
    private val configurationProvider: () -> ServerConfigResult,
    private val onServerLive: (() -> Unit)? = null,
) {
    sealed interface Status {
        data object Unknown : Status
        data object NotConfigured : Status
        data object Live : Status
        data class Down(val reason: String) : Status
    }

    private val _status = MutableStateFlow<Status>(Status.Unknown)
    val status: StateFlow<Status> = _status.asStateFlow()

    private var monitorJob: Job? = null

    suspend fun checkOnce() {
        val server = when (val cfg = configurationProvider()) {
            is ServerConfigResult.Success -> cfg.config
            is ServerConfigResult.Failure -> {
                _status.value = Status.NotConfigured
                return
            }
        }
        try {
            val list = api.voices(server)
            list.catalog?.let { voices.updateCatalog(it) }
            voices.updateEluvix(list.eluvix)
            _status.value = Status.Live
            onServerLive?.invoke()
            acknowledgments.refresh(api, server, voices.effectiveVoiceId())
        } catch (e: ApiRequestException) {
            _status.value = Status.Down(e.userMessage(loadingList = true))
        } catch (_: Exception) {
            _status.value = Status.Down("Server unreachable")
        }
    }

    fun startMonitoring(intervalMs: Long = 60_000L) {
        monitorJob?.cancel()
        monitorJob = scope.launch {
            while (isActive) {
                checkOnce()
                delay(intervalMs)
            }
        }
    }

    fun stopMonitoring() {
        monitorJob?.cancel()
        monitorJob = null
    }
}

/**
 * Waiting voicemails list, audio playback, deletion, and callback coordination (SPEC §6.14).
 */
class VoicemailController(
    private val scope: CoroutineScope,
    private val api: WatchTalkApiClient,
    private val configurationProvider: () -> ServerConfigResult,
    val player: WavPlayer = WavPlayer(),
) {
    private val _voicemails = MutableStateFlow<List<Voicemail>>(emptyList())
    val voicemails: StateFlow<List<Voicemail>> = _voicemails.asStateFlow()

    private val _selectedId = MutableStateFlow<String?>(null)
    val selectedId: StateFlow<String?> = _selectedId.asStateFlow()

    private val _isLoadingAudio = MutableStateFlow(false)
    val isLoadingAudio: StateFlow<Boolean> = _isLoadingAudio.asStateFlow()

    private val _errorMessage = MutableStateFlow<String?>(null)
    val errorMessage: StateFlow<String?> = _errorMessage.asStateFlow()

    fun currentVoicemail(): Voicemail? {
        val list = _voicemails.value
        val id = _selectedId.value
        return if (id != null) list.firstOrNull { it.id == id } else list.firstOrNull()
    }

    fun refresh() {
        val server = (configurationProvider() as? ServerConfigResult.Success)?.config ?: run {
            _voicemails.value = emptyList()
            return
        }
        scope.launch {
            try {
                _voicemails.value = api.waitingVoicemails(server)
            } catch (_: Exception) {
                // Keep existing list on transient background check failures.
            }
        }
    }

    fun selectAndPlay(id: String) {
        _selectedId.value = id
        _errorMessage.value = null
        player.stop()
        val vm = _voicemails.value.firstOrNull { it.id == id } ?: return
        if (!vm.hasAudio) return
        val server = (configurationProvider() as? ServerConfigResult.Success)?.config ?: return

        _isLoadingAudio.value = true
        scope.launch {
            try {
                val wav = api.voicemailAudio(id, server)
                player.play(wav)
            } catch (e: ApiRequestException) {
                _errorMessage.value = e.userMessage(loadingList = false)
            } catch (_: Exception) {
                _errorMessage.value = "Could not load audio"
            } finally {
                _isLoadingAudio.value = false
            }
        }
    }

    fun stopPlayback() {
        player.stop()
    }

    fun deleteCurrent(onDone: () -> Unit) {
        val vm = currentVoicemail() ?: run {
            onDone()
            return
        }
        val server = (configurationProvider() as? ServerConfigResult.Success)?.config ?: return
        player.stop()
        scope.launch {
            try {
                api.deleteVoicemail(vm.id, server)
                _voicemails.value = _voicemails.value.filterNot { it.id == vm.id }
                _selectedId.value = _voicemails.value.firstOrNull()?.id
                onDone()
            } catch (e: ApiRequestException) {
                _errorMessage.value = e.userMessage(loadingList = false)
            }
        }
    }
}
