package com.watchtalk.wear

import com.watchtalk.wear.audio.AudioEngining
import com.watchtalk.wear.network.AcknowledgmentDownload
import com.watchtalk.wear.network.AgentSocketing
import com.watchtalk.wear.network.OpeningDownload
import com.watchtalk.wear.network.OpeningSource
import com.watchtalk.wear.network.PairingRedeemResponse
import com.watchtalk.wear.network.SocketEvent
import com.watchtalk.wear.network.VoiceList
import com.watchtalk.wear.network.Voicemail
import com.watchtalk.wear.network.WatchTalkApiClient
import com.watchtalk.wear.protocol.AudioFormats
import com.watchtalk.wear.protocol.ClientInfo
import com.watchtalk.wear.protocol.ClientMessage
import com.watchtalk.wear.protocol.ServerMessage
import com.watchtalk.wear.session.CallFailure
import com.watchtalk.wear.session.SessionController
import com.watchtalk.wear.settings.BuildPrefillValues
import com.watchtalk.wear.settings.InMemoryPreferencesStore
import com.watchtalk.wear.settings.InMemorySecretStore
import com.watchtalk.wear.settings.ServerConfigResult
import com.watchtalk.wear.settings.ServerConfiguration
import com.watchtalk.wear.settings.ServerRoute
import com.watchtalk.wear.settings.ServerSettings
import com.watchtalk.wear.settings.VoiceSettings
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class SettingsAndSessionTest {

    @Test
    fun serverConfigurationEnforcesWssExceptLoopbackAndRedactsSecrets() {
        assertTrue(ServerConfiguration.load("wss://agent.example.com/ws", "tok") is ServerConfigResult.Success)
        assertTrue(ServerConfiguration.load("ws://localhost:8000/ws", "tok") is ServerConfigResult.Success)
        assertTrue(ServerConfiguration.load("ws://10.0.2.2:8000/ws", "tok") is ServerConfigResult.Success)

        val remoteInsecure = ServerConfiguration.load("ws://agent.example.com/ws", "tok")
        assertEquals(
            ServerConfiguration.LoadError.INVALID_URL,
            (remoteInsecure as ServerConfigResult.Failure).error
        )

        val partialAccess = ServerConfiguration.load("wss://agent.example.com/ws", "tok", "id-only", "")
        assertEquals(
            ServerConfiguration.LoadError.INCOMPLETE_ACCESS_TOKEN,
            (partialAccess as ServerConfigResult.Failure).error
        )

        val full = (ServerConfiguration.load(
            "wss://agent.example.com/ws",
            "super-secret-token",
            "cf-id",
            "cf-secret"
        ) as ServerConfigResult.Success).config
        assertFalse(full.toString().contains("super-secret-token"))
        assertFalse(full.toString().contains("cf-secret"))
        val req = full.upgradeRequest()
        assertEquals("Bearer super-secret-token", req.header("Authorization"))
        assertEquals("cf-id", req.header("CF-Access-Client-Id"))
        assertEquals("cf-secret", req.header("CF-Access-Client-Secret"))
    }

    @Test
    fun buildPrefillImportsOncePerFingerprint() {
        val settings = ServerSettings(InMemoryPreferencesStore(), InMemorySecretStore())
        settings.importBuildValuesIfNeeded(
            BuildPrefillValues(
                serverUrl = "wss://tail.example.ts.net/ws",
                serverToken = "tok1",
                tunnelUrl = "wss://tunnel.example.com/ws",
                accessClientId = "cid",
                accessClientSecret = "csec",
            )
        )
        assertTrue(settings.isConfigured(ServerRoute.TAILNET))
        assertTrue(settings.isConfigured(ServerRoute.TUNNEL))

        // Clearing on watch must not be overwritten by the same build fingerprint.
        settings.save(com.watchtalk.wear.settings.RouteDetails(), ServerRoute.TAILNET)
        settings.importBuildValuesIfNeeded(
            BuildPrefillValues(
                serverUrl = "wss://tail.example.ts.net/ws",
                serverToken = "tok1",
            )
        )
        assertFalse(settings.isConfigured(ServerRoute.TAILNET))
    }

    @Test
    fun sessionLifecycleBargeInAndReconnect() = runTest {
        val dispatcher = StandardTestDispatcher(testScheduler)
        val scope = TestScope(dispatcher)
        val fakeSocket = FakeSocket()
        val fakeAudio = FakeAudioEngine()
        val prefs = InMemoryPreferencesStore()
        val settings = ServerSettings(prefs, InMemorySecretStore())
        settings.save(
            com.watchtalk.wear.settings.RouteDetails(
                url = "wss://agent.example.com/ws",
                token = "secret",
            ),
            ServerRoute.TAILNET,
        )

        val controller = SessionController(
            scope = scope,
            socket = fakeSocket,
            audio = fakeAudio,
            api = FakeApi(),
            clientInfo = ClientInfo("WatchTalk", "0.1.0", "wearOS", "14", "Watch"),
            voices = VoiceSettings(prefs),
            audioCodecs = emptyList(), // test PCM path cleanly
            configurationProvider = { settings.configuration() },
        )

        controller.start()
        runCurrent()
        assertEquals(SessionController.Phase.Connecting, controller.phase.value)
        assertTrue(fakeAudio.isRunning)

        fakeSocket.emit(SocketEvent.Opened(isDirectNetwork = true))
        runCurrent()
        assertEquals(1, fakeSocket.sentMessages.size)
        assertTrue(fakeSocket.sentMessages.first() is ClientMessage.SessionStart)

        fakeSocket.emit(
            SocketEvent.Control(
                ServerMessage.SessionReady(
                    sessionId = "s-1",
                    audio = AudioFormats.VERSION_1,
                    transcripts = true,
                    resumeToken = "res-1",
                )
            )
        )
        runCurrent()
        assertEquals(
            SessionController.Phase.Active(SessionController.Activity.LISTENING),
            controller.phase.value
        )

        // Agent speaks, sends PCM frame, then playback.clear arrives on barge-in.
        fakeSocket.emit(SocketEvent.Control(ServerMessage.AgentSpeakingStarted))
        runCurrent()
        assertEquals(
            SessionController.Phase.Active(SessionController.Activity.AGENT_SPEAKING),
            controller.phase.value
        )

        val pcm24kFrame = ByteArray(960) // 20 ms @ 24 kHz
        fakeSocket.emit(SocketEvent.Audio(pcm24kFrame))
        runCurrent()
        assertEquals(1, fakeAudio.enqueuedFrames)

        fakeSocket.emit(SocketEvent.Control(ServerMessage.PlaybackClear))
        runCurrent()
        assertEquals(1, fakeAudio.clearCount)
        assertEquals(
            SessionController.Phase.Active(SessionController.Activity.LISTENING),
            controller.phase.value
        )

        // Frames arriving between playback.clear and next agent.speaking.started are discarded (SPEC §6.8).
        fakeSocket.emit(SocketEvent.Audio(pcm24kFrame))
        runCurrent()
        assertEquals(1, fakeAudio.enqueuedFrames)

        // Simulate unexpected socket drop during active call -> auto-reconnects with ResumeInfo!
        fakeSocket.emit(SocketEvent.Failed(httpStatus = null, errorName = "EOFException"))
        runCurrent()
        assertEquals(
            SessionController.Phase.Active(SessionController.Activity.RECONNECTING),
            controller.phase.value
        )
        assertEquals(2, fakeSocket.openCount)

        fakeSocket.emit(SocketEvent.Opened(isDirectNetwork = false))
        runCurrent()
        val resumeStart = fakeSocket.sentMessages.last() as ClientMessage.SessionStart
        assertEquals("s-1", resumeStart.resume?.sessionId)
        assertEquals("res-1", resumeStart.resume?.token)

        fakeSocket.emit(
            SocketEvent.Control(
                ServerMessage.SessionReady(
                    sessionId = "s-1",
                    audio = AudioFormats.VERSION_1,
                    resumeToken = "res-2",
                    resumed = true,
                )
            )
        )
        runCurrent()
        assertEquals(
            SessionController.Phase.Active(SessionController.Activity.LISTENING),
            controller.phase.value
        )

        // User taps End
        controller.end()
        runCurrent()
        assertTrue(fakeSocket.sentMessages.last() is ClientMessage.SessionEnd)
        advanceTimeBy(SessionController.HANGUP_WAIT_MS + 50)
        runCurrent()
        assertEquals(SessionController.Phase.Idle, controller.phase.value)
        assertFalse(fakeAudio.isRunning)
    }

    @Test
    fun http401FailsImmediatelyWithTokenRejected() = runTest {
        val dispatcher = StandardTestDispatcher(testScheduler)
        val scope = TestScope(dispatcher)
        val fakeSocket = FakeSocket()
        val fakeAudio = FakeAudioEngine()
        val prefs = InMemoryPreferencesStore()
        val settings = ServerSettings(prefs, InMemorySecretStore())
        settings.save(
            com.watchtalk.wear.settings.RouteDetails(
                url = "wss://agent.example.com/ws",
                token = "bad",
            ),
            ServerRoute.TAILNET,
        )

        val controller = SessionController(
            scope = scope,
            socket = fakeSocket,
            audio = fakeAudio,
            api = FakeApi(),
            clientInfo = ClientInfo("WatchTalk", "0.1.0", "wearOS", "14", "Watch"),
            voices = VoiceSettings(prefs),
            configurationProvider = { settings.configuration() },
        )

        controller.start()
        runCurrent()
        fakeSocket.emit(SocketEvent.Failed(httpStatus = 401, errorName = "ProtocolException"))
        runCurrent()

        assertEquals(
            SessionController.Phase.Failed(CallFailure.TOKEN_REJECTED, "HTTP 401"),
            controller.phase.value
        )
    }

    @Test
    fun eluvixTierPersistsAndAgentRouteUpdatesCallState() = runTest {
        val dispatcher = StandardTestDispatcher(testScheduler)
        val scope = TestScope(dispatcher)
        val fakeSocket = FakeSocket()
        val fakeAudio = FakeAudioEngine()
        val prefs = InMemoryPreferencesStore()
        val settings = ServerSettings(prefs, InMemorySecretStore())
        settings.save(
            com.watchtalk.wear.settings.RouteDetails(
                url = "wss://agent.example.com/ws",
                token = "secret",
            ),
            ServerRoute.TAILNET,
        )

        val voices = VoiceSettings(prefs)
        voices.selectTier("eluvix/heavy-reasoning")
        assertEquals("eluvix/heavy-reasoning", VoiceSettings(prefs).selectedTier.value)

        val controller = SessionController(
            scope = scope,
            socket = fakeSocket,
            audio = fakeAudio,
            api = FakeApi(),
            clientInfo = ClientInfo("WatchTalk", "0.1.0", "wearOS", "14", "Watch"),
            voices = voices,
            audioCodecs = emptyList(),
            configurationProvider = { settings.configuration() },
        )

        controller.start()
        runCurrent()
        fakeSocket.emit(SocketEvent.Opened(isDirectNetwork = true))
        runCurrent()

        val startMsg = fakeSocket.sentMessages.first() as ClientMessage.SessionStart
        assertEquals("eluvix/heavy-reasoning", startMsg.tier)

        val route = ServerMessage.AgentRoute(
            upstream = "anthropic",
            model = "claude-sonnet",
            tier = "eluvix/heavy-reasoning",
            local = false,
            costUsd = 0.012,
        )
        fakeSocket.emit(SocketEvent.Control(route))
        runCurrent()
        assertEquals(route, controller.routeInfo.value)

        controller.end()
        runCurrent()
        advanceTimeBy(SessionController.HANGUP_WAIT_MS + 50)
        runCurrent()
        assertNull(controller.routeInfo.value)
    }

    @Test
    fun buildPairingUrlMeshDetectionAndApplyPairing() {
        assertEquals(
            "https://watch.example.com/pair",
            ServerConfiguration.buildPairingUrl("watch.example.com")
        )
        assertEquals(
            "https://watch.example.com:8443/pair",
            ServerConfiguration.buildPairingUrl("wss://watch.example.com:8443/ws")
        )
        assertEquals(
            "http://127.0.0.1:8765/pair",
            ServerConfiguration.buildPairingUrl("127.0.0.1:8765")
        )
        assertNull(ServerConfiguration.buildPairingUrl("http://remote.example.com"))

        val tailnet = (ServerConfiguration.load("wss://axonwall.tail123.ts.net/ws", "tok") as ServerConfigResult.Success).config
        val meshIp = (ServerConfiguration.load("wss://100.64.0.12:8443/ws", "tok") as ServerConfigResult.Success).config
        val wan = (ServerConfiguration.load("wss://watch.example.com/ws", "tok") as ServerConfigResult.Success).config
        assertTrue(tailnet.isMeshTarget)
        assertTrue(meshIp.isMeshTarget)
        assertFalse(wan.isMeshTarget)

        val prefs = InMemoryPreferencesStore()
        val settings = ServerSettings(prefs, InMemorySecretStore())
        val err = settings.applyPairing(
            PairingRedeemResponse(
                userId = "alice",
                displayName = "Alice",
                deviceId = "dev_1",
                token = "watch-bearer-token-value-1234567890",
                tailnetUrl = "wss://watch.mesh.axonwall.local/ws",
                tunnelUrl = "wss://watch.axonwall.com/ws",
                accessClientId = "cf-id",
                accessClientSecret = "cf-sec",
            ),
            rawHost = "watch.axonwall.com",
        )
        assertNull(err)
        assertEquals(ServerRoute.TAILNET, settings.activeRoute.value)
        assertEquals("alice", settings.pairedUser.value)
        assertEquals("watch.axonwall.com", settings.gatewayHost.value)
        assertEquals("wss://watch.mesh.axonwall.local/ws", settings.details(ServerRoute.TAILNET).url)
        assertEquals("cf-id", settings.details(ServerRoute.TUNNEL).accessClientId)
        assertEquals("cf-sec", settings.details(ServerRoute.TUNNEL).accessClientSecret)
    }
}

private class FakeSocket : AgentSocketing {
    override var onEvent: ((SocketEvent) -> Unit)? = null
    var openCount = 0
    val sentMessages = mutableListOf<ClientMessage>()
    val sentAudio = mutableListOf<ByteArray>()

    override fun open(server: ServerConfiguration) {
        openCount += 1
    }

    override fun send(message: ClientMessage): Boolean {
        sentMessages += message
        return true
    }

    override fun sendAudio(frame: ByteArray): Boolean {
        sentAudio += frame
        return true
    }

    override fun close(code: Int) {}
    override fun cancel() {}

    fun emit(event: SocketEvent) {
        onEvent?.invoke(event)
    }
}

private class FakeAudioEngine : AudioEngining {
    override var onUplinkFrame: ((ByteArray) -> Unit)? = null
    override var onFailure: (() -> Unit)? = null
    override var isRunning: Boolean = false
    override var isMuted: Boolean = false
    var enqueuedFrames = 0
    var clearCount = 0

    override fun start(): Boolean {
        isRunning = true
        return true
    }

    override fun stop() {
        isRunning = false
    }

    override fun enqueueDownlinkPcm(pcm24kMono: ByteArray) {
        enqueuedFrames += 1
    }

    override fun enqueueWavClip(wavBytes: ByteArray): Boolean = true

    override fun clearPlayback() {
        clearCount += 1
    }
}

private class FakeApi : WatchTalkApiClient {
    override suspend fun voices(server: ServerConfiguration): VoiceList =
        VoiceList(emptyList(), null, false)

    override suspend fun voiceSample(voiceId: String, server: ServerConfiguration): ByteArray =
        ByteArray(0)

    override suspend fun acknowledgment(
        voiceId: String,
        etag: String?,
        server: ServerConfiguration
    ): AcknowledgmentDownload = AcknowledgmentDownload.Unchanged

    override suspend fun opening(
        source: OpeningSource,
        voiceId: String,
        server: ServerConfiguration
    ): OpeningDownload = OpeningDownload.Preparing

    override suspend fun waitingVoicemails(server: ServerConfiguration): List<Voicemail> =
        emptyList()

    override suspend fun voicemailAudio(voicemailId: String, server: ServerConfiguration): ByteArray =
        ByteArray(0)

    override suspend fun deleteVoicemail(voicemailId: String, server: ServerConfiguration) {}
    override suspend fun reportMissedCall(callId: String, server: ServerConfiguration) {}
    override suspend fun redeemPairing(
        gatewayHostOrUrl: String,
        code: String,
        deviceModel: String,
    ): PairingRedeemResponse = PairingRedeemResponse(
        userId = "tester",
        token = "test-token",
        tailnetUrl = "wss://agent.example.com/ws",
    )
}
