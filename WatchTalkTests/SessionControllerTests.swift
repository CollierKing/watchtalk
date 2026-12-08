import Foundation
import Testing
@testable import WatchTalk

// MARK: - Harness

@MainActor
private struct Harness {
    let call = FakeCallProvider()
    let socket = FakeSocket()
    let audio = FakeAudio()
    let timers = ManualTimers()
    let session: SessionController

    static let server = ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "test-token")
    static let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")

    init(
        configuration: Result<ServerConfiguration, ServerConfiguration.LoadError> = .success(Harness.server),
        audioCodecs: [String] = [WireCodec.opus],
        voices: VoiceSettings = VoiceSettings(),
        failedCalls: FailedCallStore = FailedCallStore()
    ) {
        session = SessionController(
            call: call,
            socket: socket,
            audio: audio,
            timers: timers,
            clientInfo: Self.client,
            audioCodecs: audioCodecs,
            voices: voices,
            failedCalls: failedCalls,
            configuration: { configuration }
        )
    }

    var delegate: any CallProviderDelegate { session }

    // MARK: - Driving a call

    /// Start tapped and CallKit performed `CXStartCallAction`.
    func started() {
        session.start()
        #expect(delegate.callProviderShouldStartCall(callID: call.currentCallID))
    }

    /// CallKit activated the audio session; the socket is opening.
    func connecting() {
        started()
        delegate.callProviderDidActivateAudioSession()
    }

    /// The socket opened; `session.start` was sent.
    func opened() {
        connecting()
        socket.emit(.opened)
    }

    /// `session.ready` arrived.
    func active() {
        opened()
        socket.receive(ServerJSON.ready)
    }

    /// CallKit performs `CXEndCallAction`; returns whether it was fulfilled.
    func performEnd() -> () -> Bool {
        let fulfilled = Flag()
        delegate.callProviderPerformEndCall(callID: call.currentCallID) { fulfilled.value = true }
        return { fulfilled.value }
    }
}

@MainActor
private final class Flag {
    var value = false
}

// MARK: - Server messages

private enum ServerJSON {
    static let ready = #"{"type":"session.ready","protocol_version":1,"session_id":"4b2f8a5e","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false}"#
    /// From a server that can resume sessions (SPEC §6.11).
    static func resumableReady(token: String = "t0k", resumed: Bool = false, sessionID: String = "4b2f8a5e") -> String {
        #"{"type":"session.ready","protocol_version":1,"session_id":"\#(sessionID)","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false,"resume_token":"\#(token)","resumed":\#(resumed)}"#
    }
    static let speakingStarted = #"{"type":"agent.speaking.started","protocol_version":1}"#
    static let speakingStopped = #"{"type":"agent.speaking.stopped","protocol_version":1,"reason":"interrupted"}"#
    static let playbackClear = #"{"type":"playback.clear","protocol_version":1}"#

    static func sessionEnd(_ reason: String) -> String {
        #"{"type":"session.end","protocol_version":1,"reason":"\#(reason)"}"#
    }

    static func error(_ code: String, fatal: Bool) -> String {
        #"{"type":"error","protocol_version":1,"code":"\#(code)","message":"Something failed.","fatal":\#(fatal)}"#
    }
}

private let uplinkFrame = Data(count: 640)
private let downlinkFrame = Data(count: 960)

// MARK: - Starting

@MainActor
@Suite("Session: starting a call")
struct SessionStartTests {
    @Test func startRequestsCallButOpensNothing() {
        let h = Harness()
        h.session.start()
        #expect(h.session.phase == .starting)
        #expect(h.call.startRequests.count == 1)
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.audio.startCount == 0)
    }

    @Test func performStartConfiguresSessionCategoryOnly() {
        let h = Harness()
        h.started()
        #expect(h.audio.configureCount == 1)
        #expect(h.audio.startCount == 0)
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.session.phase == .starting)
    }

    @Test func activationStartsEngineThenOpensSocketWithBearerToken() throws {
        let h = Harness()
        h.connecting()
        #expect(h.session.phase == .connecting)
        #expect(h.audio.startCount == 1)
        let request = try #require(h.socket.openedRequests.first)
        #expect(request.url == Harness.server.url)
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
        #expect(request.url?.absoluteString.contains("test-token") == false)
        #expect(h.socket.sentTexts.isEmpty)
    }

    @Test func openSendsSessionStartFirst() {
        let h = Harness()
        h.opened()
        #expect(h.socket.sentTypes == ["session.start"])
        #expect(h.session.phase == .connecting)
    }

    @Test func readyReportsConnectedAndListens() {
        let h = Harness()
        h.active()
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.connected == [h.call.currentCallID])
    }

    @Test func readyWithOtherAudioFormatsFails() {
        let h = Harness()
        h.opened()
        h.socket.receive(ServerJSON.ready.replacingOccurrences(of: "24000", with: "48000"))
        #expect(h.session.phase == .failed(.incompatibleServer))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func missingConfigurationNeverStartsCall() {
        let h = Harness(configuration: .failure(.invalidURL))
        h.session.start()
        #expect(h.session.phase == .failed(.notConfigured))
        #expect(h.call.startRequests.isEmpty)
    }

    @Test func deniedMicrophoneNeverStartsCall() {
        let h = Harness()
        h.audio.permissionGranted = false
        h.session.start()
        #expect(h.session.phase == .failed(.microphoneDenied))
        #expect(h.call.startRequests.isEmpty)
    }

    @Test func rejectedStartTransactionFailsWithoutReport() {
        let h = Harness()
        h.call.requestError = FakeAudio.Failure()
        h.session.start()
        #expect(h.session.phase == .failed(.callFailed))
        #expect(h.call.ended.isEmpty)
    }

    @Test func audioCategoryFailureFailsTheStartAction() {
        let h = Harness()
        h.audio.configureFails = true
        h.session.start()
        #expect(!h.delegate.callProviderShouldStartCall(callID: h.call.currentCallID))
        #expect(h.session.phase == .failed(.audioUnavailable))
    }

    @Test func engineFailureFailsBeforeAnySocket() {
        let h = Harness()
        h.audio.startFails = true
        h.connecting()
        #expect(h.session.phase == .failed(.audioUnavailable))
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func activationOutsideACallIsIgnored() {
        let h = Harness()
        h.delegate.callProviderDidActivateAudioSession()
        #expect(h.session.phase == .idle)
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.audio.startCount == 0)
    }

    @Test func canStartAgainAfterFailure() {
        let h = Harness()
        h.connecting()
        h.socket.emit(.failed(upgradeStatusCode: nil))
        h.socket.emit(.failed(upgradeStatusCode: nil))
        #expect(h.session.phase == .failed(.serverUnreachable))
        h.session.start()
        #expect(h.session.phase == .starting)
        #expect(h.call.startRequests.count == 2)
    }
}

// MARK: - Timeouts

@MainActor
@Suite("Session: timeouts (SPEC 4.5)")
struct SessionTimeoutTests {
    @Test func audioActivationTimesOutAfter10Seconds() {
        let h = Harness()
        h.started()
        h.timers.fire(.seconds(10))
        #expect(h.session.phase == .failed(.audioUnavailable))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func socketOpenTimesOutAfter5Seconds() {
        let h = Harness()
        h.connecting()
        #expect(h.timers.pendingCount(.seconds(10)) == 0)
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .connecting)
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .failed(.serverUnreachable))
        #expect(h.socket.openedRequests.count == 2)
        #expect(h.socket.cancelCount == 2)
        #expect(h.socket.closeCodes.isEmpty)
        #expect(h.call.ended == [.remoteEnded])
        #expect(h.audio.stopCount == 1)
    }

    @Test func openCancelsTheOpenTimer() {
        let h = Harness()
        h.opened()
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .connecting)
    }

    @Test func sessionReadyTimesOutAfter12Seconds() {
        let h = Harness()
        h.opened()
        h.timers.fire(.seconds(12))
        #expect(h.session.phase == .failed(.agentUnavailable))
        #expect(h.socket.closeCodes == [1000])
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func readyCancelsTheReadyTimer() {
        let h = Harness()
        h.active()
        h.timers.fire(.seconds(12))
        #expect(h.session.phase == .active(.listening))
    }

    @Test func pingsEvery10SecondsAndFailsWithoutPong() {
        let h = Harness()
        h.active()
        h.timers.fire(.seconds(10))
        #expect(h.socket.pingCount == 1)
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func pongKeepsTheCallAndPingsContinue() {
        let h = Harness()
        h.active()
        h.timers.fire(.seconds(10))
        h.socket.emit(.pong)
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .active(.listening))
        h.timers.fire(.seconds(10))
        #expect(h.socket.pingCount == 2)
    }

    @Test func noTimerOutlivesACall() {
        let h = Harness()
        h.active()
        h.timers.fire(.seconds(10))
        let isFulfilled = h.performEnd()
        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        #expect(isFulfilled())
        #expect(h.timers.pendingCount == 0)
    }
}

// MARK: - Hang-up sequence

@MainActor
@Suite("Session: hang-up (SPEC 4.3)")
struct SessionHangUpTests {
    @Test func endTapRequestsEndCallAction() {
        let h = Harness()
        h.active()
        h.session.end()
        #expect(h.call.endRequests == [h.call.currentCallID])
    }

    @Test func hangUpStopsAudioThenSendsSessionEnd() {
        let h = Harness()
        h.active()
        let isFulfilled = h.performEnd()
        #expect(h.session.phase == .ending)
        #expect(h.audio.stopCount == 1)
        #expect(h.socket.sentTypes.last == "session.end")
        #expect(h.socket.sentReasons.last == "user_hangup")
        #expect(!isFulfilled())
        #expect(h.socket.closeCodes.isEmpty)
    }

    @Test func hangUpSendsTheCallsCounters() throws {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(downlinkFrame))
        h.socket.receive(ServerJSON.playbackClear)
        h.socket.emit(.binary(downlinkFrame))
        h.socket.emit(.binary(Data(count: 1)))
        h.audio.stats = AudioStats(buffersScheduled: 1, engineRunning: true, playerPlaying: true, outputRoute: "Speaker", outputVolume: 0.756, buffersPlayed: 1, outputRateAtEnd: 16_000, outputChannelsAtEnd: 1, stallRebuilds: 1, renderTicks: 5, outputStuckTicks: 5, interruptions: 1, lastRouteChangeReason: 8)
        h.session.appBecame(active: false)
        _ = h.performEnd()
        let end = try #require(h.socket.sentTexts.last.flatMap { try JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] })
        let stats = try #require(end["stats"] as? [String: Any])
        #expect(stats["downlink_packets"] as? Int == 3)
        #expect(stats["downlink_bytes"] as? Int == 1_921)
        #expect(stats["frames_enqueued"] as? Int == 1)
        #expect(stats["dropped_discarding"] as? Int == 2)
        #expect(stats["agent_turns"] as? Int == 1)
        #expect(stats["clears"] as? Int == 1)
        #expect(stats["buffers_scheduled"] as? Int == 1)
        #expect(stats["engine_running"] as? Bool == true)
        #expect(stats["output_route"] as? String == "Speaker")
        #expect(stats["output_volume"] as? Double == 0.76)
        #expect(stats["app_inactive_count"] as? Int == 1)
        #expect(stats["app_active_at_end"] as? Bool == false)
        #expect(stats["ready_ms"] is Int)
        #expect(stats["buffers_played"] as? Int == 1)
        #expect(stats["output_stuck_ticks"] as? Int == 5)
        #expect(stats["interruptions"] as? Int == 1)
        #expect(stats["last_route_change_reason"] as? Int == 8)
        #expect(stats["output_rate_at_end"] as? Int == 16_000)
        #expect(stats["first_configuration_change_ms"] == nil)
        #expect(stats["stall_rebuilds"] as? Int == 1)
    }

    @Test func eachCallStartsWithFreshCounters() throws {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(downlinkFrame))
        _ = h.performEnd()
        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        h.active()
        _ = h.performEnd()
        let end = try #require(h.socket.sentTexts.last.flatMap { try JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] })
        let stats = try #require(end["stats"] as? [String: Any])
        #expect(stats["downlink_packets"] as? Int == 0)
        #expect(stats["agent_turns"] as? Int == 0)
    }

    @Test func serverSessionEndCompletesHangUp() {
        let h = Harness()
        h.active()
        let isFulfilled = h.performEnd()
        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        #expect(isFulfilled())
        #expect(h.socket.closeCodes == [1000])
        #expect(h.session.phase == .idle)
        #expect(h.call.ended.isEmpty)
    }

    @Test func serverCloseCompletesHangUp() {
        let h = Harness()
        h.active()
        let isFulfilled = h.performEnd()
        h.socket.emit(.closed(code: 1000))
        #expect(isFulfilled())
        #expect(h.socket.closeCodes.isEmpty)
        #expect(h.socket.cancelCount == 0)
        #expect(h.session.phase == .idle)
    }

    @Test func hangUpWaitsAtMostOneSecond() {
        let h = Harness()
        h.active()
        let isFulfilled = h.performEnd()
        h.timers.fire(.seconds(1))
        #expect(isFulfilled())
        #expect(h.socket.closeCodes == [1000])
        #expect(h.session.phase == .idle)
        #expect(h.call.ended.isEmpty)
    }

    @Test func noAudioAfterSessionEnd() {
        let h = Harness()
        h.active()
        _ = h.performEnd()
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio.isEmpty)
    }

    @Test func hangUpCancelsTimers() {
        let h = Harness()
        h.opened()
        let isFulfilled = h.performEnd()
        h.timers.fire(.seconds(12))
        h.timers.fire(.seconds(10))
        #expect(h.session.phase == .ending)
        #expect(h.socket.pingCount == 0)
        h.timers.fire(.seconds(1))
        #expect(isFulfilled())
        #expect(h.session.phase == .idle)
        #expect(h.call.ended.isEmpty)
    }

    @Test func endWhileConnectingCancelsSocketAndEndsIdle() {
        let h = Harness()
        h.connecting()
        h.session.end()
        let isFulfilled = h.performEnd()
        #expect(isFulfilled())
        #expect(h.session.phase == .idle)
        #expect(h.socket.cancelCount == 1)
        #expect(h.socket.closeCodes.isEmpty)
        #expect(h.socket.sentTexts.isEmpty)
        #expect(h.call.ended.isEmpty)
        // A late open or open timeout changes nothing.
        h.socket.emit(.opened)
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .idle)
        #expect(h.socket.sentTexts.isEmpty)
    }

    @Test func endWhileStartingEndsIdle() {
        let h = Harness()
        h.started()
        let isFulfilled = h.performEnd()
        #expect(isFulfilled())
        #expect(h.session.phase == .idle)
        h.timers.fire(.seconds(10))
        h.delegate.callProviderDidActivateAudioSession()
        #expect(h.session.phase == .idle)
        #expect(h.socket.openedRequests.isEmpty)
    }

    @Test func systemEndRunsTheSameSequence() {
        let h = Harness()
        h.active()
        // No End tap: CallKit performs the action on its own.
        let isFulfilled = h.performEnd()
        #expect(h.socket.sentReasons.last == "user_hangup")
        h.timers.fire(.seconds(1))
        #expect(isFulfilled())
    }

    @Test func failedEndRequestHangsUpLocally() {
        let h = Harness()
        h.connecting()
        h.call.requestError = FakeAudio.Failure()
        h.session.end()
        #expect(h.session.phase == .idle)
        #expect(h.socket.cancelCount == 1)
    }

    @Test func endForAnotherCallIsFulfilledAtOnce() {
        let h = Harness()
        h.active()
        let fulfilled = Flag()
        h.delegate.callProviderPerformEndCall(callID: UUID()) { fulfilled.value = true }
        #expect(fulfilled.value)
        #expect(h.session.phase == .active(.listening))
    }
}

// MARK: - Failures

@MainActor
@Suite("Session: failures")
struct SessionFailureTests {
    @Test(arguments: [
        (401, CallFailure.tokenRejected),
        (403, .tokenRejected),
        (500, .serverUnreachable),
        (404, .serverUnreachable),
    ])
    func upgradeFailureReason(statusCode: Int, failure: CallFailure) {
        let h = Harness()
        h.connecting()
        h.socket.emit(.failed(upgradeStatusCode: statusCode))
        #expect(h.session.phase == .failed(failure))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func unreachableServer() {
        let h = Harness()
        h.connecting()
        h.socket.emit(.failed(upgradeStatusCode: nil))
        h.socket.emit(.failed(upgradeStatusCode: nil))
        #expect(h.session.phase == .failed(.serverUnreachable))
    }

    @Test func failureDetailNamesTheErrorCodeOrTheLimit() {
        let h = Harness()
        h.connecting()
        h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: -1004))
        h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: -1004))
        #expect(h.session.phase == .failed(.serverUnreachable))
        #expect(h.session.failureDetail == "Error -1004")

        let timedOut = Harness()
        timedOut.connecting()
        timedOut.timers.fire(SessionController.Timing.socketOpen)
        timedOut.timers.fire(SessionController.Timing.socketOpen)
        #expect(timedOut.session.failureDetail == "No answer in 5 s")

        let rejected = Harness()
        rejected.connecting()
        rejected.socket.emit(.failed(upgradeStatusCode: 403))
        #expect(rejected.session.failureDetail == "HTTP 403")
        rejected.session.start()
        #expect(rejected.session.failureDetail == nil)
    }

    // MARK: Live server check

    @Test func aLiveServerClearsAnUnreachableOrRejectedFailure() {
        let unreachable = Harness()
        unreachable.connecting()
        unreachable.socket.emit(.failed(upgradeStatusCode: 530))
        #expect(unreachable.session.phase == .failed(.serverUnreachable))
        #expect(unreachable.session.failureDetail == "HTTP 530")
        unreachable.session.serverAnsweredLive()
        #expect(unreachable.session.phase == .idle)
        #expect(unreachable.session.failureDetail == nil)

        let rejected = Harness()
        rejected.connecting()
        rejected.socket.emit(.failed(upgradeStatusCode: 401))
        #expect(rejected.session.phase == .failed(.tokenRejected))
        rejected.session.serverAnsweredLive()
        #expect(rejected.session.phase == .idle)
    }

    @Test func aLiveServerLeavesOtherFailuresAndCalls() {
        let lost = Harness()
        lost.active()
        lost.socket.emit(.failed(upgradeStatusCode: 101))
        lost.session.serverAnsweredLive()
        #expect(lost.session.phase == .failed(.connectionLost))

        let audio = Harness()
        audio.audio.configureFails = true
        audio.session.start()
        _ = audio.delegate.callProviderShouldStartCall(callID: audio.call.currentCallID)
        audio.session.serverAnsweredLive()
        #expect(audio.session.phase == .failed(.audioUnavailable))

        let calling = Harness()
        calling.active()
        let phase = calling.session.phase
        calling.session.serverAnsweredLive()
        #expect(calling.session.phase == phase)
    }

    @Test func droppedSocketIsConnectionLost() {
        let h = Harness()
        h.active()
        h.socket.emit(.failed(upgradeStatusCode: 101))
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.call.ended == [.remoteEnded])
        #expect(h.audio.stopCount == 1)
    }

    @Test func unexpectedCloseIsConnectionLost() {
        let h = Harness()
        h.active()
        h.socket.emit(.closed(code: 1011))
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test(arguments: [
        ("provider_unavailable", CallFailure.agentUnavailable),
        ("provider_error", .agentUnavailable),
        ("unsupported_audio_format", .incompatibleServer),
        ("internal_error", .serverError),
    ])
    func fatalErrorFailsTheCall(code: String, failure: CallFailure) {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.error(code, fatal: true))
        #expect(h.session.phase == .failed(failure))
        #expect(h.socket.closeCodes == [1000])
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func fatalErrorBeforeReadyFailsTheCall() {
        let h = Harness()
        h.opened()
        h.socket.receive(ServerJSON.error("provider_unavailable", fatal: true))
        #expect(h.session.phase == .failed(.agentUnavailable))
    }

    @Test func nonFatalErrorChangesNothing() {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.error("invalid_message", fatal: false))
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.ended.isEmpty)
    }

    @Test func serverSessionEndWithErrorFails() {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.sessionEnd("error"))
        #expect(h.session.phase == .failed(.serverError))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test(arguments: ["agent_ended", "max_duration", "server_shutdown", "some_future_reason"])
    func serverSessionEndIsRemoteEnded(reason: String) {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.sessionEnd(reason))
        #expect(h.session.phase == .idle)
        #expect(h.call.ended == [.remoteEnded])
        #expect(h.socket.closeCodes == [1000])
        #expect(h.audio.stopCount == 1)
    }

    @Test func deactivationDuringCallFailsWithClientError() {
        let h = Harness()
        h.active()
        h.delegate.callProviderDidDeactivateAudioSession()
        #expect(h.session.phase == .failed(.audioInterrupted))
        #expect(h.socket.sentReasons.last == "client_error")
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func engineFailureDuringCallSendsClientError() {
        let h = Harness()
        h.active()
        h.audio.onFailure?()
        #expect(h.session.phase == .failed(.audioUnavailable))
        #expect(h.socket.sentReasons.last == "client_error")
        #expect(h.socket.closeCodes == [1000])
    }

    @Test func deactivationAfterTheCallIsIgnored() {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.sessionEnd("agent_ended"))
        h.delegate.callProviderDidDeactivateAudioSession()
        #expect(h.session.phase == .idle)
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func providerResetTearsDownWithoutReport() {
        let h = Harness()
        h.active()
        h.delegate.callProviderDidReset()
        #expect(h.session.phase == .idle)
        #expect(h.call.ended.isEmpty)
        #expect(h.socket.closeCodes == [1000])
        #expect(h.audio.stopCount == 1)
        #expect(h.timers.pendingCount == 0)
    }

    @Test func oversizedDownlinkFrameClosesWith1009() {
        let h = Harness()
        h.active()
        h.socket.emit(.binary(Data(count: 4_802)))
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.socket.closeCodes == [1009])
        #expect(h.audio.enqueued.isEmpty)
    }

    @Test func oversizedTextClosesWith1009() {
        let h = Harness()
        h.active()
        let padding = String(repeating: "a", count: WireProtocol.maxTextByteCount)
        h.socket.receive(#"{"type":"transcript","protocol_version":1,"pad":"\#(padding)"}"#)
        #expect(h.socket.closeCodes == [1009])
        #expect(h.session.phase == .failed(.connectionLost))
    }
}

// MARK: - Audio flow and interruption

@MainActor
@Suite("Session: audio and interruption (SPEC 6.4, 6.8)")
struct SessionAudioTests {
    @Test func noUplinkBeforeSessionReady() {
        let h = Harness()
        h.opened()
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio.isEmpty)
        h.socket.receive(ServerJSON.ready)
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio == [uplinkFrame])
    }

    @Test func muteSendsNothing() {
        let h = Harness()
        h.active()
        h.session.toggleMute()
        #expect(h.call.muteRequests == [true])
        h.delegate.callProviderSetMuted(callID: h.call.currentCallID, muted: true)
        #expect(h.session.isMuted)
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio.isEmpty)
        #expect(h.socket.sentTypes == ["session.start"])
        h.delegate.callProviderSetMuted(callID: h.call.currentCallID, muted: false)
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio.count == 1)
    }

    @Test func systemMuteBeforeReadyHoldsOnceActive() {
        let h = Harness()
        h.connecting()
        h.delegate.callProviderSetMuted(callID: h.call.currentCallID, muted: true)
        #expect(h.session.isMuted)
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.ready)
        #expect(h.session.phase == .active(.listening))
        h.audio.capture(uplinkFrame)
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio.isEmpty)
    }

    @Test func muteFallsBackWhenCallKitRefuses() {
        let h = Harness()
        h.active()
        h.call.requestError = FakeAudio.Failure()
        h.session.toggleMute()
        #expect(h.session.isMuted)
    }

    @Test func muteResetsForTheNextCall() {
        let h = Harness()
        h.active()
        h.delegate.callProviderSetMuted(callID: h.call.currentCallID, muted: true)
        h.socket.receive(ServerJSON.sessionEnd("agent_ended"))
        #expect(!h.session.isMuted)
    }

    @Test func agentTurnPlaysAudio() {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.speakingStarted)
        #expect(h.session.phase == .active(.agentSpeaking))
        #expect(h.audio.beginTurnCount == 1)
        h.socket.emit(.binary(downlinkFrame))
        #expect(h.audio.enqueued == [downlinkFrame])
        h.socket.receive(ServerJSON.speakingStopped)
        #expect(h.session.phase == .active(.listening))
        #expect(h.audio.endTurnCount == 1)
    }

    @Test func playbackClearDropsQueuedAudioAndLateFrames() {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(downlinkFrame))
        h.socket.receive(ServerJSON.playbackClear)
        #expect(h.audio.clearCount == 1)
        // Audio of the interrupted turn still in flight is dropped.
        h.socket.emit(.binary(downlinkFrame))
        h.socket.receive(ServerJSON.speakingStopped)
        h.socket.emit(.binary(downlinkFrame))
        #expect(h.audio.enqueued.count == 1)
        // The next turn plays again.
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(downlinkFrame))
        #expect(h.audio.enqueued.count == 2)
    }

    @Test(arguments: [0, 1, 961])
    func invalidDownlinkFramesAreDropped(byteCount: Int) {
        let h = Harness()
        h.active()
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(Data(count: byteCount)))
        #expect(h.audio.enqueued.isEmpty)
        #expect(h.session.phase == .active(.agentSpeaking))
    }

    @Test func downlinkBeforeReadyIsDropped() {
        let h = Harness()
        h.opened()
        h.socket.emit(.binary(downlinkFrame))
        #expect(h.audio.enqueued.isEmpty)
    }

    @Test func unknownAndMismatchedMessagesAreIgnored() {
        let h = Harness()
        h.active()
        h.socket.receive(#"{"type":"agent.thinking","protocol_version":1}"#)
        h.socket.receive(#"{"type":"session.end","protocol_version":2,"reason":"agent_ended"}"#)
        h.socket.receive("not json")
        h.socket.receive(#"{"type":"transcript","protocol_version":1,"role":"agent","text":"hi","final":true}"#)
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.ended.isEmpty)
    }
}

// MARK: - Reconnecting

@MainActor
@Suite("Session: reconnect (SPEC 6.11)")
struct SessionReconnectTests {
    private func resumableCall() -> Harness {
        let h = Harness()
        h.opened()
        h.socket.receive(ServerJSON.resumableReady())
        return h
    }

    private func resumeField(_ text: String?) -> NSDictionary? {
        guard let text,
              let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? NSDictionary
        else { return nil }
        return object["resume"] as? NSDictionary
    }

    @Test func droppedConnectionReconnectsWithinTheCall() {
        let h = resumableCall()
        h.socket.emit(.failed(upgradeStatusCode: 101))
        #expect(h.session.phase == .active(.reconnecting))
        #expect(h.call.ended.isEmpty)
        #expect(h.audio.stopCount == 0)
        #expect(h.audio.clearCount == 1)
        h.timers.fire(.zero)
        #expect(h.socket.openedRequests.count == 2)
        h.socket.emit(.opened)
        #expect(resumeField(h.socket.sentTexts.last) == ["session_id": "4b2f8a5e", "token": "t0k"])
        h.socket.receive(ServerJSON.resumableReady(token: "next", resumed: true))
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.connected.count == 1)
        #expect(h.timers.pendingCount(SessionController.Timing.reconnectWindow) == 0)
    }

    @Test func nextReconnectUsesTheLatestToken() {
        let h = resumableCall()
        h.socket.emit(.closed(code: 1006))
        h.timers.fire(.zero)
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.resumableReady(token: "next", resumed: true))
        h.socket.emit(.closed(code: 1006))
        h.timers.fire(.zero)
        h.socket.emit(.opened)
        #expect(resumeField(h.socket.sentTexts.last)?["token"] as? String == "next")
    }

    @Test func missingPongReconnects() {
        let h = resumableCall()
        h.timers.fire(.seconds(10))
        h.timers.fire(.seconds(5))
        #expect(h.session.phase == .active(.reconnecting))
        #expect(h.socket.closeCodes == [1000])
    }

    @Test func noAudioFlowsWhileReconnecting() {
        let h = resumableCall()
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.failed(upgradeStatusCode: 101))
        h.timers.fire(.zero)
        h.socket.emit(.opened)
        h.audio.capture(uplinkFrame)
        h.socket.emit(.binary(downlinkFrame))
        h.socket.receive(ServerJSON.speakingStarted)
        #expect(h.socket.sentAudio.isEmpty)
        #expect(h.audio.enqueued.isEmpty)
        #expect(h.session.phase == .active(.reconnecting))
        h.socket.receive(ServerJSON.resumableReady(resumed: true))
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio == [uplinkFrame])
    }

    @Test func failedAttemptsBackOffThenTheCallFails() {
        let h = resumableCall()
        h.socket.emit(.failed(upgradeStatusCode: 101))
        h.timers.fire(.zero)
        h.socket.emit(.failed(upgradeStatusCode: nil))
        #expect(h.session.phase == .active(.reconnecting))
        h.timers.fire(.milliseconds(500))
        #expect(h.socket.openedRequests.count == 3)
        h.timers.fire(SessionController.Timing.socketOpen)  // The attempt hangs.
        #expect(h.socket.cancelCount == 1)
        h.timers.fire(.seconds(1))
        #expect(h.socket.openedRequests.count == 4)
        h.timers.fire(SessionController.Timing.reconnectWindow)
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.call.ended == [.remoteEnded])
        #expect(h.timers.pendingCount == 0)
    }

    @Test func rejectedTokenWhileReconnectingFailsAtOnce() {
        let h = resumableCall()
        h.socket.emit(.failed(upgradeStatusCode: 101))
        h.timers.fire(.zero)
        h.socket.emit(.failed(upgradeStatusCode: 401))
        #expect(h.session.phase == .failed(.tokenRejected))
    }

    @Test func newSessionFromTheServerContinuesTheCall() {
        let h = resumableCall()
        h.socket.emit(.closed(code: 1006))
        h.timers.fire(.zero)
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.resumableReady(token: "other", resumed: false, sessionID: "new"))
        #expect(h.session.phase == .active(.listening))
    }

    @Test func hangUpWhileReconnectingEndsCleanly() {
        let h = resumableCall()
        h.socket.emit(.failed(upgradeStatusCode: 101))
        h.timers.fire(.zero)
        let isFulfilled = h.performEnd()
        #expect(isFulfilled())
        #expect(h.session.phase == .idle)
        #expect(h.socket.cancelCount == 1)
        #expect(h.timers.pendingCount == 0)
    }

    @Test func serverWithoutResumeStillFailsTheCall() {
        let h = Harness()
        h.active()  // session.ready without resume_token.
        h.socket.emit(.failed(upgradeStatusCode: 101))
        #expect(h.session.phase == .failed(.connectionLost))
    }

    /// Not a reconnect: the first connection gets one more try.
    @Test func lossBeforeReadyStillFails() {
        let h = Harness()
        h.opened()
        h.socket.emit(.closed(code: 1006))
        #expect(h.session.phase == .connecting)
        h.socket.emit(.opened)
        h.socket.emit(.closed(code: 1006))
        #expect(h.session.phase == .failed(.connectionLost))
    }
}

// MARK: - Opus

@MainActor
@Suite("Session: Opus (SPEC 5.6)")
struct SessionOpusTests {
    static let opusReady = #"{"type":"session.ready","protocol_version":1,"session_id":"4b2f8a5e","audio":{"uplink":{"encoding":"opus","sample_rate":16000,"channels":1,"frame_duration_ms":20},"downlink":{"encoding":"opus","sample_rate":24000,"channels":1,"frame_duration_ms":20}},"transcripts":false,"resume_token":"t0k"}"#

    private func offered(_ h: Harness) -> [String]? {
        let text = h.socket.sentTexts.first { $0.contains("session.start") }
        let object = text.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
        return (object?["options"] as? [String: Any])?["audio_codecs"] as? [String]
    }

    @Test func offersOpusButStillRequestsPCM() {
        let h = Harness()
        h.opened()
        #expect(offered(h) == ["opus"])
        #expect(h.socket.sentTexts.first?.contains(#""encoding":"pcm_s16le""#) == true)
    }

    @Test func pcmOnlyWatchOffersNothing() {
        let h = Harness(audioCodecs: [])
        h.opened()
        #expect(offered(h) == nil)
    }

    @Test func opusEncodesUplinkAndDecodesDownlink() throws {
        let h = Harness()
        h.opened()
        h.socket.receive(Self.opusReady)
        #expect(h.session.phase == .active(.listening))
        h.audio.capture(Data(count: 640))
        let packet = try #require(h.socket.sentAudio.first)
        #expect(packet.count < 640)

        let encoder = try #require(OpusEncoder(sampleRate: 24_000, bitRate: 32_000))
        let downlink = try #require(encoder.encode(Data(count: 960)))
        h.socket.receive(ServerJSON.speakingStarted)
        h.socket.emit(.binary(downlink))
        #expect(h.audio.enqueued.count == 1)
        #expect(h.audio.enqueued.first.map { $0.count > 0 && $0.count <= 960 } == true)
    }

    @Test func pcmServerKeepsPCM() {
        let h = Harness()
        h.active()  // session.ready with PCM formats.
        h.audio.capture(uplinkFrame)
        #expect(h.socket.sentAudio == [uplinkFrame])
    }

    @Test func opusFromAServerItWasNotOfferedToIsIncompatible() {
        let h = Harness(audioCodecs: [])
        h.opened()
        h.socket.receive(Self.opusReady)
        #expect(h.session.phase == .failed(.incompatibleServer))
    }
}

// MARK: - Voices (SPEC 6.5, 6.12)

private enum VoiceJSON {
    static let ready = #"{"type":"session.ready","protocol_version":1,"session_id":"4b2f8a5e","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false,"voices":[{"id":"low","name":"Low"},{"id":"high","name":"High"}],"voice":"low","voice_changes_in_call":true}"#
}

private let lowHigh = [VoiceOption(id: "low", name: "Low"), VoiceOption(id: "high", name: "High")]

@MainActor
private func startOptions(_ text: String?) -> [String: Any]? {
    let object = text.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
    return object?["options"] as? [String: Any]
}

@MainActor
@Suite("Session: voices (SPEC 6.5)")
struct SessionVoiceTests {
    @Test func readyCachesTheVoicesAndTheServersVoice() {
        let h = Harness()
        h.opened()
        #expect(startOptions(h.socket.sentTexts.last)?["voice"] == nil)
        h.socket.receive(VoiceJSON.ready)
        #expect(h.session.voices.voices == lowHigh)
        #expect(h.session.voices.selectedID == "low")
    }

    @Test func theChosenVoiceGoesInSessionStart() {
        let voices = VoiceSettings()
        voices.remember(VoiceCatalog(voices: lowHigh, current: "low"))
        voices.select("high")
        let h = Harness(voices: voices)
        h.opened()
        #expect(startOptions(h.socket.sentTexts.last)?["voice"] as? String == "high")
        h.socket.receive(VoiceJSON.ready)
        // The server's `voice` does not override a choice it offers.
        #expect(voices.selectedID == "high")
        #expect(!h.socket.sentTypes.contains("voice.set"))
    }

    @Test func aServerWithoutVoicesClearsTheListButKeepsTheChoice() {
        let voices = VoiceSettings()
        voices.remember(VoiceCatalog(voices: lowHigh, current: "high"))
        let h = Harness(voices: voices)
        h.active()
        #expect(voices.voices.isEmpty && voices.selectedID == "high")
    }
}

// MARK: - Voice settings

@MainActor
@Suite("Voice settings (SPEC 6.12)")
struct VoiceSettingsTests {
    private let catalog = VoiceCatalog(voices: [VoiceOption(id: "a", name: "A"), VoiceOption(id: "b", name: "B")], current: "a")

    @Test func persistsAcrossLaunches() {
        let suite = "VoiceSettingsTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let first = VoiceSettings(defaults: defaults)
        first.remember(catalog)
        first.select("b")
        let second = VoiceSettings(defaults: defaults)
        #expect(second.voices == catalog.voices)
        #expect(second.selected == VoiceOption(id: "b", name: "B"))
    }

    @Test func aChoiceTheServerNoLongerOffersBecomesTheServersVoice() {
        let voices = VoiceSettings()
        voices.remember(catalog)
        voices.select("b")
        voices.remember(VoiceCatalog(voices: [VoiceOption(id: "a", name: "A")], current: "a"))
        #expect(voices.selectedID == "a")
    }

    @Test func unknownIDsAreIgnored() {
        let voices = VoiceSettings()
        voices.select("a")
        #expect(voices.selectedID == nil)
        voices.remember(catalog)
        voices.select("zzz")
        #expect(voices.selectedID == "a")
    }
}

// MARK: - Incoming calls (SPEC 4.7)

@MainActor
private final class Count {
    var value = 0
}

@MainActor
@Suite("Session: incoming calls from VoIP pushes")
struct SessionIncomingTests {
    private static let ringID = UUID(uuidString: "C0FFEE00-0000-4000-8000-000000000001")!

    /// A push rang; returns how often PushKit's completion ran.
    private func rang(_ h: Harness, id: UUID = ringID) -> Count {
        let done = Count()
        h.session.ring(callID: id) { done.value += 1 }
        return done
    }

    /// Rang and answered; the audio session is active and the socket opened.
    private func answeredAndOpened(_ h: Harness) {
        _ = rang(h)
        #expect(h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
        h.delegate.callProviderDidActivateAudioSession()
        h.socket.emit(.opened)
    }

    @Test func theRingShowsWhatItIsAbout() {
        let h = Harness()
        h.session.ring(callID: Self.ringID, caller: "Lunch check-in") {}
        h.session.ring(callID: UUID()) {}
        #expect(h.call.incomingCallers == ["Lunch check-in", nil])
    }

    @Test func pushIsReportedToCallKitAndRings() {
        let h = Harness()
        let done = rang(h)
        #expect(h.call.incoming == [Self.ringID])
        #expect(h.session.phase == .ringing)
        #expect(done.value == 1)
        // Nothing opens or starts before the answer.
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.audio.configureCount == 0)
        #expect(h.audio.startCount == 0)
    }

    @Test func answerRunsTheOutgoingFlowAndNamesTheCall() throws {
        let h = Harness()
        answeredAndOpened(h)
        #expect(h.audio.configureCount == 1)
        #expect(h.audio.startCount == 1)
        #expect(h.socket.openedRequests.count == 1)
        let start = try #require(h.socket.sentTexts.first)
        let object = try #require(JSONSerialization.jsonObject(with: Data(start.utf8)) as? [String: Any])
        let options = try #require(object["options"] as? [String: Any])
        #expect(options["call_id"] as? String == Self.ringID.uuidString)
        h.socket.receive(ServerJSON.ready)
        #expect(h.session.phase == .active(.listening))
        // CallKit connected the incoming call when the answer was fulfilled.
        #expect(h.call.connected.isEmpty)
    }

    @Test func socketWaitsForTheAudioSessionAfterAnswer() {
        let h = Harness()
        _ = rang(h)
        #expect(h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
        #expect(h.session.phase == .starting)
        #expect(h.socket.openedRequests.isEmpty)
    }

    @Test func outgoingCallsNameNoCall() throws {
        let h = Harness()
        h.opened()
        let start = try #require(h.socket.sentTexts.first)
        #expect(!start.contains("call_id"))
    }

    @Test func declineEndsTheRingWithoutAudioOrSocket() {
        let h = Harness()
        _ = rang(h)
        let fulfilled = Flag()
        h.delegate.callProviderPerformEndCall(callID: Self.ringID) { fulfilled.value = true }
        #expect(fulfilled.value)
        #expect(h.session.phase == .idle)
        #expect(h.socket.openedRequests.isEmpty)
        #expect(h.socket.sentTexts.isEmpty)
        #expect(h.timers.pendingCount == 0)
    }

    @Test func endTapDuringRingRequestsEndCallAction() {
        let h = Harness()
        _ = rang(h)
        h.session.end()
        #expect(h.call.endRequests == [Self.ringID])
    }

    @Test func unansweredRingEndsAfter30Seconds() {
        let h = Harness()
        _ = rang(h)
        h.timers.fire(SessionController.Timing.ring)
        #expect(h.call.ended == [.unanswered])
        #expect(h.session.phase == .idle)
        #expect(!h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
    }

    @Test func answerCancelsTheRingTimeout() {
        let h = Harness()
        _ = rang(h)
        _ = h.delegate.callProviderShouldAnswerCall(callID: Self.ringID)
        #expect(h.timers.pendingCount(SessionController.Timing.ring) == 0)
        #expect(h.timers.pendingCount(SessionController.Timing.audioActivation) == 1)
    }

    @Test func pushDuringACallIsReportedThenEnded() {
        let h = Harness()
        h.active()
        let outgoing = h.call.currentCallID
        let done = rang(h)
        #expect(h.call.incoming == [Self.ringID])
        #expect(h.call.ended == [.unanswered])
        #expect(done.value == 1)
        #expect(h.session.phase == .active(.listening))
        // The running call is untouched.
        #expect(!h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
        #expect(h.call.startRequests == [outgoing])
    }

    @Test func secondPushWhileRingingIsReportedThenEnded() {
        let h = Harness()
        _ = rang(h)
        let other = UUID()
        _ = rang(h, id: other)
        #expect(h.call.incoming == [Self.ringID, other])
        #expect(h.call.ended == [.unanswered])
        #expect(h.session.phase == .ringing)
    }

    @Test func pushWithoutAServerIsReportedThenEnded() {
        let h = Harness(configuration: .failure(.missingURL))
        let done = rang(h)
        #expect(h.call.incoming == [Self.ringID])
        #expect(h.call.ended == [.unanswered])
        #expect(done.value == 1)
        #expect(h.session.phase == .idle)
    }

    @Test func callKitRefusingTheCallReturnsToIdle() {
        let h = Harness()
        h.call.incomingError = CocoaError(.featureUnsupported)
        let done = rang(h)
        #expect(done.value == 1)
        #expect(h.session.phase == .idle)
        #expect(h.call.ended.isEmpty)
        #expect(h.timers.pendingCount == 0)
    }

    @Test func answerWithAudioCategoryFailureFails() {
        let h = Harness()
        h.audio.configureFails = true
        _ = rang(h)
        #expect(!h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
        #expect(h.session.phase == .failed(.audioUnavailable))
    }

    @Test func answerWithMicrophoneDeniedFails() {
        let h = Harness()
        h.audio.permissionGranted = false
        _ = rang(h)
        _ = h.delegate.callProviderShouldAnswerCall(callID: Self.ringID)
        #expect(h.session.phase == .failed(.microphoneDenied))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func startTapIsIgnoredWhileRinging() {
        let h = Harness()
        _ = rang(h)
        h.session.start()
        #expect(h.call.startRequests.isEmpty)
        #expect(h.session.phase == .ringing)
    }

    @Test func answeredCallHangsUpLikeAnOutgoingCall() {
        let h = Harness()
        answeredAndOpened(h)
        h.socket.receive(ServerJSON.ready)
        let fulfilled = Flag()
        h.delegate.callProviderPerformEndCall(callID: Self.ringID) { fulfilled.value = true }
        #expect(h.socket.sentReasons.last == "user_hangup")
        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        #expect(fulfilled.value)
        #expect(h.session.phase == .idle)
    }

    @Test func nextOutgoingCallNamesNoCall() throws {
        let h = Harness()
        _ = rang(h)
        h.timers.fire(SessionController.Timing.ring)
        h.opened()
        let start = try #require(h.socket.sentTexts.last)
        #expect(!start.contains("call_id"))
    }
}

// MARK: - Voicemail (SPEC 6.14)

@MainActor
@Suite("Session: missed rings and calling back a voicemail")
struct SessionVoicemailTests {
    private static let ringID = UUID(uuidString: "C0FFEE00-0000-4000-8000-000000000002")!

    @MainActor
    private final class Missed {
        var ids: [UUID] = []
        var servers: [URL] = []
    }

    private func watching(_ h: Harness) -> Missed {
        let missed = Missed()
        h.session.onMissedCall = { id, server in
            missed.ids.append(id)
            missed.servers.append(server.url)
        }
        return missed
    }

    @Test func ringOutIsReportedMissed() {
        let h = Harness()
        let missed = watching(h)
        h.session.ring(callID: Self.ringID) {}
        h.timers.fire(SessionController.Timing.ring)
        #expect(missed.ids == [Self.ringID])
        #expect(missed.servers == [Harness.server.url])
    }

    @Test func declineIsReportedMissed() {
        let h = Harness()
        let missed = watching(h)
        h.session.ring(callID: Self.ringID) {}
        h.delegate.callProviderPerformEndCall(callID: Self.ringID) {}
        #expect(missed.ids == [Self.ringID])
        #expect(h.session.phase == .idle)
    }

    @Test func callKitRefusingTheRingIsReportedMissed() {
        let h = Harness()
        let missed = watching(h)
        h.call.incomingError = CocoaError(.featureUnsupported)
        h.session.ring(callID: Self.ringID) {}
        #expect(missed.ids == [Self.ringID])
    }

    @Test func anAnsweredRingIsNotMissed() {
        let h = Harness()
        let missed = watching(h)
        h.session.ring(callID: Self.ringID) {}
        #expect(h.delegate.callProviderShouldAnswerCall(callID: Self.ringID))
        h.delegate.callProviderDidActivateAudioSession()
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.ready)
        h.delegate.callProviderPerformEndCall(callID: Self.ringID) {}
        #expect(missed.ids.isEmpty)
    }

    @Test func aPushDuringACallIsNotMissed() {
        let h = Harness()
        let missed = watching(h)
        h.active()
        h.session.ring(callID: Self.ringID) {}
        #expect(missed.ids.isEmpty)
    }

    @Test func callBackNamesTheVoicemailOnlyAfterCallKitActivatesAudio() throws {
        let h = Harness()
        h.session.callBack(voicemailID: "vm-1")
        #expect(h.call.startRequests.count == 1)
        #expect(h.delegate.callProviderShouldStartCall(callID: h.call.currentCallID))
        #expect(h.socket.openedRequests.isEmpty)
        h.delegate.callProviderDidActivateAudioSession()
        h.socket.emit(.opened)
        let options = try #require(startOptions(h.socket.sentTexts.first))
        #expect(options["voicemail_id"] as? String == "vm-1")
        #expect(options["call_id"] == nil)
        h.socket.receive(ServerJSON.ready)
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.connected.count == 1)
    }

    @Test func startNamesNoVoicemail() throws {
        let h = Harness()
        h.opened()
        let start = try #require(h.socket.sentTexts.first)
        #expect(!start.contains("voicemail_id"))
    }

    @Test func aResumedConnectionNamesNoVoicemail() throws {
        let h = Harness()
        h.session.callBack(voicemailID: "vm-1")
        _ = h.delegate.callProviderShouldStartCall(callID: h.call.currentCallID)
        h.delegate.callProviderDidActivateAudioSession()
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.resumableReady())
        h.socket.emit(.closed(code: 1006))
        h.timers.fire(.zero)
        h.socket.emit(.opened)
        let resumed = try #require(h.socket.sentTexts.last)
        #expect(resumed.contains("\"resume\""))
        #expect(!resumed.contains("voicemail_id"))
    }

    @Test func theNextCallNamesNoVoicemail() throws {
        let h = Harness()
        h.session.callBack(voicemailID: "vm-1")
        _ = h.delegate.callProviderShouldStartCall(callID: h.call.currentCallID)
        h.delegate.callProviderDidActivateAudioSession()
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.ready)
        h.delegate.callProviderPerformEndCall(callID: h.call.currentCallID) {}
        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        #expect(h.session.phase == .idle)
        h.opened()
        let start = try #require(h.socket.sentTexts.last)
        #expect(!start.contains("voicemail_id"))
    }
}

// MARK: - First connection retry

@MainActor
@Suite("Session: first connection retry")
struct SessionConnectRetryTests {
    @Test func openTimeoutRetriesOnceWithinTheCall() {
        let h = Harness()
        h.connecting()
        h.timers.fire(SessionController.Timing.socketOpen)
        #expect(h.session.phase == .connecting)
        #expect(h.socket.openedRequests.count == 2)
        #expect(h.call.ended.isEmpty)
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.ready)
        #expect(h.session.phase == .active(.listening))
        #expect(h.call.connected.count == 1)
    }

    @Test func networkFailureRetriesButHTTPStatusDoesNot() {
        let network = Harness()
        network.connecting()
        network.socket.emit(.failed(upgradeStatusCode: nil, errorCode: -1005))
        #expect(network.session.phase == .connecting)
        #expect(network.socket.openedRequests.count == 2)

        let status = Harness()
        status.connecting()
        status.socket.emit(.failed(upgradeStatusCode: 502))
        #expect(status.session.phase == .failed(.serverUnreachable))
        #expect(status.socket.openedRequests.count == 1)
    }

    @Test func serverStartTimeoutRetries() {
        let h = Harness()
        h.opened()
        h.socket.receive(ServerJSON.error("start_timeout", fatal: true))
        #expect(h.session.phase == .connecting)
        #expect(h.socket.openedRequests.count == 2)
        #expect(h.socket.closeCodes == [1000])
        h.socket.emit(.opened)
        #expect(h.socket.sentTypes == ["session.start", "session.start"])
    }

    @Test func closeBeforeReadyRetriesThenFails() {
        let h = Harness()
        h.opened()
        h.socket.emit(.closed(code: 4008))
        #expect(h.session.phase == .connecting)
        h.socket.emit(.opened)
        h.socket.emit(.closed(code: 4008))
        #expect(h.session.phase == .failed(.connectionLost))
        #expect(h.call.ended == [.remoteEnded])
    }

    @Test func otherFatalErrorsDoNotRetry() {
        let h = Harness()
        h.opened()
        h.socket.receive(ServerJSON.error("provider_unavailable", fatal: true))
        #expect(h.session.phase == .failed(.agentUnavailable))
        #expect(h.socket.openedRequests.count == 1)
    }

    @Test func offlineWaitsAndOpensAgainUntilTheWatchLetsItThrough() {
        let h = Harness()
        h.connecting()
        let offline = URLError.notConnectedToInternet.rawValue
        for attempt in 1...3 {
            h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: offline))
            #expect(h.session.phase == .connecting)
            #expect(h.socket.openedRequests.count == attempt)
            h.timers.fire(SessionController.Timing.offlineRetry)
            #expect(h.socket.openedRequests.count == attempt + 1)
        }
        h.socket.emit(.opened)
        h.socket.receive(ServerJSON.ready)
        #expect(h.session.phase == .active(.listening))
    }

    @Test func offlineFailsTheCallAfterItsLastTry() {
        let h = Harness()
        h.connecting()
        let offline = URLError.notConnectedToInternet.rawValue
        for _ in 0..<SessionController.Timing.offlineRetries {
            h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: offline))
            h.timers.fire(SessionController.Timing.offlineRetry)
        }
        #expect(h.session.phase == .connecting)
        h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: offline))
        #expect(h.session.phase == .failed(.serverUnreachable))
        #expect(h.socket.openedRequests.count == SessionController.Timing.offlineRetries + 1)
        #expect(h.timers.pendingCount(SessionController.Timing.offlineRetry) == 0)
    }

    @Test func hangingUpWhileOfflineOpensNothingMore() {
        let h = Harness()
        h.connecting()
        h.socket.emit(.failed(upgradeStatusCode: nil, errorCode: URLError.notConnectedToInternet.rawValue))
        h.session.end()
        _ = h.performEnd()
        h.timers.fire(SessionController.Timing.offlineRetry)
        #expect(h.session.phase == .idle)
        #expect(h.socket.openedRequests.count == 1)
    }

    @Test func eachCallGetsTwoAttempts() {
        let h = Harness()
        h.connecting()
        h.timers.fire(SessionController.Timing.socketOpen)
        h.timers.fire(SessionController.Timing.socketOpen)
        #expect(h.session.phase == .failed(.serverUnreachable))
        h.connecting()
        h.timers.fire(SessionController.Timing.socketOpen)
        #expect(h.session.phase == .connecting)
    }
}

// MARK: - Call trail

@MainActor
@Suite("Session: call trail")
struct SessionTrailTests {
    private func lastStats(_ h: Harness) throws -> [String: Any] {
        let end = try #require(h.socket.sentTexts.last.flatMap { try JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] })
        return try #require(end["stats"] as? [String: Any])
    }

    @Test func hangUpSendsTheCallsTrail() throws {
        let h = Harness()
        h.active()
        _ = h.performEnd()
        let stats = try lastStats(h)
        #expect(stats["trail"] as? String == "t0s0a0o0u0r0e0")
        #expect(stats["prev_failure"] == nil)
    }

    @Test func nextCallReportsTheFailedCallOnce() throws {
        let h = Harness()
        h.connecting()
        h.timers.fire(SessionController.Timing.socketOpen)
        h.timers.fire(SessionController.Timing.socketOpen)
        // What followed the failure: a stray end action and the app leaving.
        h.delegate.callProviderPerformEndCall(callID: UUID()) {}
        h.session.appBecame(active: false)
        h.session.appBecame(active: true)

        h.active()
        _ = h.performEnd()
        let stats = try lastStats(h)
        #expect(stats["prev_failure"] as? String == "serverUnreachable: No answer in 5 s")
        #expect(stats["prev_trail"] as? String == "t0s0a0o0R0o0f0")
        #expect(stats["prev_after"] as? String == "e0b0g0t0")
        #expect(stats["prev_age_s"] as? Int == 0)
        #expect(stats["prev_count"] as? Int == 1)

        h.socket.receive(ServerJSON.sessionEnd("client_requested"))
        h.active()
        _ = h.performEnd()
        #expect(try lastStats(h)["prev_failure"] == nil)
    }

    @Test func theLatestFailureIsReportedWithTheCount() throws {
        let h = Harness()
        for status in [404, 500] {
            h.connecting()
            h.socket.emit(.failed(upgradeStatusCode: status))
        }
        h.active()
        _ = h.performEnd()
        let stats = try lastStats(h)
        #expect(stats["prev_failure"] as? String == "serverUnreachable: HTTP 500")
        #expect(stats["prev_after"] as? String == "t0")
        #expect(stats["prev_count"] as? Int == 2)
    }

    @Test func aRefusedStartNamesCallKitsError() throws {
        let h = Harness()
        h.call.requestError = NSError(domain: "com.apple.CallKit.error.requesttransaction", code: 1)
        h.session.start()
        #expect(h.session.phase == .failed(.callFailed))
        h.call.requestError = nil
        h.active()
        _ = h.performEnd()
        let stats = try lastStats(h)
        #expect(stats["prev_failure"] as? String == "callFailed: com.apple.CallKit.error.requesttransaction 1")
        #expect(stats["prev_trail"] as? String == "t0S0")
    }

    @Test func failedCallSurvivesARelaunch() throws {
        let defaults = try #require(UserDefaults(suiteName: "SessionTrailTests-\(UUID())"))
        let first = Harness(failedCalls: FailedCallStore(defaults: defaults))
        first.connecting()
        first.socket.emit(.failed(upgradeStatusCode: 500))

        let relaunched = Harness(failedCalls: FailedCallStore(defaults: defaults))
        relaunched.active()
        _ = relaunched.performEnd()
        let stats = try lastStats(relaunched)
        #expect(stats["prev_failure"] as? String == "serverUnreachable: HTTP 500")
        #expect(stats["prev_after"] as? String == "L0t0")
        #expect(FailedCallStore(defaults: defaults).current == nil)
    }
}
