import Foundation
import Observation
import os

// MARK: - SessionController

/// The call state machine (SPEC §4.4) tying CallKit, the socket, and the
/// audio engine together. The socket opens only after CallKit activates the
/// call's audio session and is closed or cancelled whenever the call ends
/// (SPEC §3, TN3135).
///
/// A connection lost during an active call is reopened within the same
/// CallKit call and resumes the same server session (SPEC §6.11). The call
/// fails only if no attempt succeeds within `Timing.reconnectWindow`.
@MainActor
@Observable
final class SessionController {

    // MARK: - State

    enum Phase: Equatable, Sendable {
        case idle
        /// A VoIP push was reported to CallKit; the Watch is ringing (SPEC §4.7).
        case ringing
        case starting
        case connecting
        case active(Activity)
        case ending
        case failed(CallFailure)
    }

    enum Activity: Equatable, Sendable {
        case listening
        case agentSpeaking
        /// The connection dropped; reopening it within the call (SPEC §6.11).
        case reconnecting
    }

    private(set) var phase: Phase = .idle {
        didSet {
            guard phase != oldValue else { return }
            Self.logger.info("Phase \(String(describing: oldValue), privacy: .public) -> \(String(describing: self.phase), privacy: .public)")
            onPhaseChange?(oldValue, phase)
        }
    }

    /// Called after every phase change with the old and new phase.
    @ObservationIgnored var onPhaseChange: (@MainActor (Phase, Phase) -> Void)?

    /// Called when an incoming call was declined, rang out, or was refused
    /// by CallKit, with the server that rang (SPEC §4.7, §6.14). Not called
    /// for a push the Watch could not take because it was busy.
    @ObservationIgnored var onMissedCall: (@MainActor (UUID, ServerConfiguration) -> Void)?

    /// Mute is a flag within `active`, not a state (SPEC §4.4).
    private(set) var isMuted = false

    /// A short technical detail for the last failure, shown under its
    /// reason: a network error code, an HTTP status, or which limit
    /// passed. Never the URL or token.
    private(set) var failureDetail: String?

    /// The agent's voice choice (SPEC §6.5): sent in `session.start`, and
    /// refreshed from every `session.ready`.
    let voices: VoiceSettings

    // MARK: - Timing (SPEC §4.5, §6.9)

    enum Timing {
        static let audioActivation: Duration = .seconds(10)
        static let socketOpen: Duration = .seconds(5)
        static let sessionReady: Duration = .seconds(12)
        static let pingInterval: Duration = .seconds(10)
        static let pong: Duration = .seconds(5)
        static let hangUpWait: Duration = .seconds(1)
        /// An unanswered incoming call ends after this (SPEC §4.7).
        static let ring: Duration = .seconds(30)
        /// Longest a call stays up without a connection. Shorter than the
        /// server's 30 s resume window (SPEC §6.11).
        static let reconnectWindow: Duration = .seconds(20)
        /// Wait before each reconnect attempt; the last repeats.
        static let reconnectDelays: [Duration] = [.zero, .milliseconds(500), .seconds(1), .seconds(2), .seconds(4)]
        /// Attempts at a call's first connection before it fails.
        static let connectAttempts = 2
        /// Wait before opening again when the Watch said it had no network
        /// (-1009) as the call opened, and how many times.
        static let offlineRetry: Duration = .milliseconds(750)
        static let offlineRetries = 8
        /// Longest a call waits, after its audio starts, for its prepared
        /// first line still on its way, before it plays the acknowledgment
        ///. The acknowledgment itself waits about 0.5 s for the engine.
        static let openingWait: Duration = .seconds(1)
        /// How recent a server answer lets a call play its clip as its
        /// audio starts, before the upgrade.
        static let serverAnswerFresh: Duration = .seconds(120)
    }

    // MARK: - Dependencies

    @ObservationIgnored private let call: any CallProviding
    @ObservationIgnored private let socket: any AgentSocketing
    @ObservationIgnored private let audio: any AudioEngining
    @ObservationIgnored private let timers: any CallTimerScheduling
    @ObservationIgnored private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    @ObservationIgnored private let clientInfo: ClientInfo
    /// Offered in `session.start` (SPEC §5.6); empty for PCM only.
    @ObservationIgnored private let audioCodecs: [String]
    /// The unreported failed call, reported by the next call.
    @ObservationIgnored private let failedCalls: FailedCallStore
    /// The acknowledgment a call plays as its audio starts.
    @ObservationIgnored private let acknowledgments: AcknowledgmentStore
    /// The first line the server prepared for a ring or a call back.
    @ObservationIgnored private let openings: OpeningStore
    @ObservationIgnored private let now: @MainActor () -> ContinuousClock.Instant

    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Session")

    /// The newest answer, or failed request, from the server.
    @ObservationIgnored private var lastServerAnswer: (at: ContinuousClock.Instant, answered: Bool)?

    // MARK: - Per-call state

    private enum SocketState {
        case none
        case opening
        case open
    }

    @ObservationIgnored private var callID: UUID?
    /// Set for a call that a VoIP push started (SPEC §4.7): CallKit reports
    /// it connected on answer, and `session.start` names it.
    @ObservationIgnored private var isIncoming = false
    /// The voicemail a call back continues (SPEC §6.14), sent in the first
    /// `session.start` of the call.
    @ObservationIgnored private var voicemailID: String?
    /// This call played the kept acknowledgment, so its first
    /// `session.start` says so and the server plays none (SPEC §6.12).
    @ObservationIgnored private var playedAcknowledgment = false
    /// This call played the server's prepared first line itself.
    @ObservationIgnored private var playedOpening = false
    /// The call's audio started while its first line was still being fetched.
    @ObservationIgnored private var awaitingOpening = false
    @ObservationIgnored private var openingTimer: (any CallTimer)?
    /// The server answered lately, so this call plays its clip as its audio
    /// starts; otherwise the clip waits for the upgrade.
    @ObservationIgnored private var clipLeadsUpgrade = false
    @ObservationIgnored private var server: ServerConfiguration?
    @ObservationIgnored private var socketState = SocketState.none
    /// SPEC §6.8: drop downlink audio between `playback.clear` and the next
    /// `agent.speaking.started`.
    @ObservationIgnored private var discardingAudio = false
    @ObservationIgnored private var endCompletion: (@MainActor () -> Void)?
    /// From the latest `session.ready`; `nil` if the server cannot resume.
    @ObservationIgnored private var resume: ResumeInfo?
    /// Set when `session.ready` picked Opus (SPEC §5.6); `nil` for PCM.
    @ObservationIgnored private var uplinkEncoder: OpusEncoder?
    @ObservationIgnored private var downlinkDecoder: OpusDecoder?
    @ObservationIgnored private var reconnectAttempts = 0
    /// Attempts at this call's first connection.
    @ObservationIgnored private var connectAttempts = 0
    /// Opens this call has retried after -1009.
    @ObservationIgnored private var offlineRetries = 0
    /// This call's timeline.
    @ObservationIgnored private var trail = CallTrail()
    /// Section 8.4 diagnostics for the current call.
    @ObservationIgnored private var stats = CallStats()
    @ObservationIgnored private var callStartedAt: ContinuousClock.Instant?
    @ObservationIgnored private var isAppActive = true

    @ObservationIgnored private var activationTimer: (any CallTimer)?
    @ObservationIgnored private var openTimer: (any CallTimer)?
    @ObservationIgnored private var readyTimer: (any CallTimer)?
    @ObservationIgnored private var pingTimer: (any CallTimer)?
    @ObservationIgnored private var pongTimer: (any CallTimer)?
    @ObservationIgnored private var hangUpTimer: (any CallTimer)?
    @ObservationIgnored private var ringTimer: (any CallTimer)?
    @ObservationIgnored private var reconnectWindowTimer: (any CallTimer)?
    @ObservationIgnored private var reconnectDelayTimer: (any CallTimer)?
    @ObservationIgnored private var offlineRetryTimer: (any CallTimer)?

    // MARK: - Init

    init(
        call: any CallProviding,
        socket: any AgentSocketing,
        audio: any AudioEngining,
        timers: any CallTimerScheduling,
        clientInfo: ClientInfo,
        audioCodecs: [String] = SessionController.availableCodecs,
        voices: VoiceSettings = VoiceSettings(),
        failedCalls: FailedCallStore = FailedCallStore(),
        acknowledgments: AcknowledgmentStore = AcknowledgmentStore(),
        openings: OpeningStore = OpeningStore(),
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>,
        now: @escaping @MainActor () -> ContinuousClock.Instant = { ContinuousClock.now }
    ) {
        self.audioCodecs = audioCodecs
        self.voices = voices
        self.call = call
        self.socket = socket
        self.audio = audio
        self.timers = timers
        self.clientInfo = clientInfo
        self.configuration = configuration
        self.failedCalls = failedCalls
        self.acknowledgments = acknowledgments
        self.openings = openings
        self.now = now
        failedCalls.record(.launch)
        acknowledgments.onServerAnswer = { [weak self] answered in self?.noteServer(answered: answered) }
        openings.onServerAnswer = { [weak self] answered in self?.noteServer(answered: answered) }

        call.delegate = self
        socket.onEvent = { [weak self] event in self?.handle(event) }
        audio.onUplinkFrame = { [weak self] frame in self?.sendUplink(frame) }
        audio.onFailure = { [weak self] in self?.fail(.audioUnavailable) }
    }

    // MARK: - User actions

    /// Start tapped (SPEC §4.2 step 1).
    func start() {
        begin(voicemailID: nil)
    }

    /// Call back from a voicemail (SPEC §6.14): the same outgoing call as
    /// Start, whose `session.start` names the voicemail.
    func callBack(voicemailID: String) {
        begin(voicemailID: voicemailID)
    }

    private func begin(voicemailID: String?) {
        switch phase {
        case .idle, .failed: break
        default: return
        }
        let server: ServerConfiguration
        switch configuration() {
        case let .success(value):
            server = value
        case let .failure(error):
            Self.logger.error("Server configuration invalid: \(String(describing: error), privacy: .public)")
            phase = .failed(.notConfigured)
            return
        }

        phase = .starting
        failureDetail = nil
        beginTrail(with: .tap)
        self.voicemailID = voicemailID
        if let voicemailID {
            openings.fetch(.voicemail(voicemailID), voiceID: voices.selectedID, server: server)
        }
        stats = CallStats()
        stats.appActiveAtEnd = isAppActive
        callStartedAt = .now
        audio.requestRecordPermission { [weak self] granted in
            guard let self, phase == .starting, callID == nil else { return }
            guard granted else {
                phase = .failed(.microphoneDenied)
                return
            }
            requestCall(server: server)
        }
    }

    private func requestCall(server: ServerConfiguration) {
        let id = UUID()
        callID = id
        self.server = server
        activationTimer = timers.schedule(after: Timing.audioActivation) { [weak self] in
            self?.fail(.audioUnavailable)
        }
        call.requestStart(callID: id) { [weak self] error in
            guard let self, let error, callID == id, phase == .starting else { return }
            // The transaction failed, so CallKit has no call to report on.
            Self.logger.error("Start call request failed: \(error.localizedDescription, privacy: .private)")
            record(.startRefused)
            let refusal = error as NSError
            saveFailure(.callFailed, detail: "\(refusal.domain) \(refusal.code)")
            cancelTimers()
            resetCall()
            phase = .failed(.callFailed)
        }
    }

    /// End tapped. CallKit then performs `CXEndCallAction`, which runs the
    /// hang-up sequence.
    func end() {
        guard let id = callID else { return }
        switch phase {
        case .ringing, .starting, .connecting, .active: break
        default: return
        }
        record(.endTapped)
        call.requestEnd(callID: id) { [weak self] error in
            guard let self, let error, callID == id, phase != .ending else { return }
            // CallKit no longer knows the call; hang up locally.
            Self.logger.error("End call request failed: \(error.localizedDescription, privacy: .private)")
            hangUp(completion: {})
        }
    }

    func toggleMute() {
        guard let id = callID, case .active = phase else { return }
        let muted = !isMuted
        call.requestSetMuted(callID: id, muted: muted) { [weak self] error in
            guard let self, error != nil, callID == id else { return }
            setMuted(muted)
        }
    }

    /// Applies in any phase with a live call, so a system mute before
    /// `session.ready` (which CallKit fulfills) still holds once active.
    private func setMuted(_ muted: Bool) {
        switch phase {
        case .starting, .connecting, .active: isMuted = muted
        default: break
        }
    }

    // MARK: - Hang-up sequence (SPEC §4.3)

    private func hangUp(completion: @escaping @MainActor () -> Void) {
        guard phase != .ending else {
            completion()
            return
        }
        phase = .ending
        cancelTimers()
        let stats = finalStats()
        audio.stop()
        endCompletion = completion
        if socketState == .open {
            send(.sessionEnd(reason: .userHangup, stats: stats))
            hangUpTimer = timers.schedule(after: Timing.hangUpWait) { [weak self] in
                self?.finishHangUp()
            }
        } else {
            finishHangUp()
        }
    }

    /// Steps 4 and 5: close or cancel the socket, then fulfill the action.
    private func finishHangUp() {
        guard phase == .ending, let completion = endCompletion else { return }
        endCompletion = nil
        hangUpTimer?.cancel()
        hangUpTimer = nil
        closeSocket(code: WireProtocol.CloseCode.normal)
        resetCall()
        phase = .idle
        completion()
    }

    // MARK: - Ending without the hang-up sequence

    /// Ends the call as failed (SPEC §4.3): stop audio, close the socket,
    /// report `.remoteEnded` (see `CallEndReason`), and show the short reason.
    private func fail(_ failure: CallFailure, closeCode: Int = WireProtocol.CloseCode.normal, detail: String? = nil) {
        guard let id = callID else { return }
        switch phase {
        case .starting, .connecting, .active: break
        default: return
        }
        failureDetail = detail
        Self.logger.error("Call failed: \(failure.rawValue, privacy: .public) \(detail ?? "", privacy: .public)")
        cancelTimers()
        record(.failed)
        let stats = finalStats()
        audio.stop()
        if failure.isLocal, socketState == .open {
            send(.sessionEnd(reason: .clientError, stats: stats))
        }
        closeSocket(code: closeCode)
        call.reportEnded(callID: id, reason: .remoteEnded)
        saveFailure(failure, detail: detail)
        resetCall()
        phase = .failed(failure)
    }

    /// The server ended the session with a non-error reason.
    private func endRemotely() {
        guard let id = callID else { return }
        cancelTimers()
        audio.stop()
        closeSocket(code: WireProtocol.CloseCode.normal)
        call.reportEnded(callID: id, reason: .remoteEnded)
        resetCall()
        phase = .idle
    }

    // MARK: - Socket lifecycle

    private func openSocket() {
        guard let server else { return }
        socketState = .opening
        if !isReconnecting {
            connectAttempts += 1
        }
        record(.socketOpen)
        openTimer = timers.schedule(after: Timing.socketOpen) { [weak self] in
            guard let self else { return }
            if isReconnecting {
                reconnectAttemptFailed()
            } else {
                noteServer(answered: false)
                connectAttemptFailed(.serverUnreachable, detail: "No answer in 5 s")
            }
        }
        socket.open(server.upgradeRequest())
    }

    private func closeSocket(code: Int) {
        switch socketState {
        case .open: socket.close(code: code)
        case .opening: socket.cancel()
        case .none: break
        }
        socketState = .none
    }

    private func handle(_ event: AgentSocketEvent) {
        switch event {
        case .opened:
            guard socketState == .opening, phase == .connecting || isReconnecting else { return }
            socketState = .open
            record(.upgraded)
            noteServer(answered: true)
            openTimer?.cancel()
            openTimer = nil
            // `session.start` says what played: decide now if the line is still on its way.
            playOpeningOrAcknowledgment()
            let resuming = isReconnecting ? resume : nil
            socket.send(text: ClientMessage.sessionStart(
                client: clientInfo, transcripts: false, resume: resuming, audioCodecs: audioCodecs,
                voice: voices.selectedID, callID: isIncoming ? callID?.uuidString : nil,
                voicemailID: isReconnecting ? nil : voicemailID,
                acknowledged: !isReconnecting && playedAcknowledgment,
                openingPlayed: !isReconnecting && playedOpening
            ).encoded())
            readyTimer = timers.schedule(after: Timing.sessionReady) { [weak self] in
                guard let self else { return }
                if isReconnecting {
                    reconnectAttemptFailed()
                } else {
                    fail(.agentUnavailable)
                }
            }
            schedulePing()
        case let .text(text):
            guard socketState == .open else { return }
            handle(text: text)
        case let .binary(data):
            guard socketState == .open else { return }
            handle(audio: data)
        case .pong:
            pongTimer?.cancel()
            pongTimer = nil
        case let .path(path):
            stats.record(path)
        case let .closed(code):
            Self.logger.info("Socket closed by server: \(code, privacy: .public)")
            socketEnded(upgradeStatusCode: nil, event: .socketClosed)
        case let .failed(statusCode, errorCode):
            Self.logger.error("Socket failed, upgrade status \(statusCode ?? 0, privacy: .public), error \(errorCode ?? 0, privacy: .public)")
            socketEnded(upgradeStatusCode: statusCode, errorCode: errorCode, event: .socketFailed)
        }
    }

    private func socketEnded(upgradeStatusCode: Int?, errorCode: Int? = nil, event: CallTrail.Event) {
        let previous = socketState
        guard previous != .none else { return }
        socketState = .none
        record(event)
        if phase == .ending {
            finishHangUp()
        } else if isReconnecting {
            let failure = CallFailure(upgradeStatusCode: upgradeStatusCode)
            if previous == .opening, failure == .tokenRejected {
                fail(failure)
            } else {
                reconnectAttemptFailed()
            }
        } else if previous == .opening {
            let detail = upgradeStatusCode.map { "HTTP \($0)" } ?? errorCode.map { "Error \($0)" }
            if errorCode == URLError.notConnectedToInternet.rawValue {
                offlineAttemptFailed(detail: detail)
                return
            }
            noteServer(answered: false)
            if upgradeStatusCode == nil {
                // No HTTP answer: a network failure, worth one more try.
                connectAttemptFailed(.serverUnreachable, detail: detail)
            } else {
                fail(CallFailure(upgradeStatusCode: upgradeStatusCode), detail: detail)
            }
        } else if phase == .connecting {
            connectAttemptFailed(.connectionLost, detail: nil)
        } else {
            connectionLost()
        }
    }

    // MARK: - First connection

    /// The call's first connection failed before `session.ready` without
    /// an answer that rules out another try (a rejected token, an HTTP
    /// status): open it once more within the same call, else end the call
    /// as failed. A fresh connection a few seconds later has always worked.
    private func connectAttemptFailed(_ failure: CallFailure, detail: String?) {
        guard phase == .connecting else { return }
        guard connectAttempts < Timing.connectAttempts else {
            fail(failure, detail: detail)
            return
        }
        Self.logger.info("Connect attempt \(self.connectAttempts, privacy: .public) failed; retrying")
        closeSocket(code: WireProtocol.CloseCode.normal)
        cancelConnectionTimers()
        record(.retry)
        openSocket()
    }

    /// The Watch refused the call's socket as offline (-1009) while it
    /// reached the server over HTTP: watchOS lets a call open sockets only
    /// once it counts the call as active (TN3135), and on the owner's Watch
    /// that came late on a call back made just after a voicemail played
    ///. Open again every 0.75 s, up to 8 times; the acknowledgment
    /// plays meanwhile.
    private func offlineAttemptFailed(detail: String?) {
        guard phase == .connecting else { return }
        guard offlineRetries < Timing.offlineRetries else {
            fail(.serverUnreachable, detail: detail)
            return
        }
        offlineRetries += 1
        Self.logger.info("Socket offline at attempt \(self.offlineRetries, privacy: .public); retrying")
        closeSocket(code: WireProtocol.CloseCode.normal)
        cancelConnectionTimers()
        offlineRetryTimer = timers.schedule(after: Timing.offlineRetry) { [weak self] in
            guard let self else { return }
            offlineRetryTimer = nil
            guard phase == .connecting, socketState == .none else { return }
            record(.retry)
            openSocket()
        }
    }

    // MARK: - Reconnecting (SPEC §6.11)

    private var isReconnecting: Bool {
        phase == .active(.reconnecting)
    }

    /// The connection of an active call dropped. Reconnect within the call
    /// if the server can resume the session; otherwise end it as failed.
    private func connectionLost() {
        guard case .active = phase, resume != nil else {
            fail(.connectionLost)
            return
        }
        Self.logger.info("Connection lost; reconnecting")
        record(.lost)
        closeSocket(code: WireProtocol.CloseCode.normal)
        cancelConnectionTimers()
        // Agent audio of the cut-off turn is gone; the server interrupts it.
        audio.clearPlayback()
        discardingAudio = true
        phase = .active(.reconnecting)
        reconnectAttempts = 0
        reconnectWindowTimer = timers.schedule(after: Timing.reconnectWindow) { [weak self] in
            self?.fail(.connectionLost, detail: "No reconnect in 20 s")
        }
        scheduleReconnect()
    }

    private func scheduleReconnect() {
        let delays = Timing.reconnectDelays
        let delay = delays[min(reconnectAttempts, delays.count - 1)]
        reconnectAttempts += 1
        reconnectDelayTimer = timers.schedule(after: delay) { [weak self] in
            guard let self, isReconnecting else { return }
            reconnectDelayTimer = nil
            openSocket()
        }
    }

    private func reconnectAttemptFailed() {
        guard isReconnecting else { return }
        Self.logger.info("Reconnect attempt \(self.reconnectAttempts, privacy: .public) failed")
        closeSocket(code: WireProtocol.CloseCode.normal)
        cancelConnectionTimers()
        scheduleReconnect()
    }

    /// `session.ready` on a reopened connection.
    private func reconnected(resumed: Bool) {
        reconnectWindowTimer?.cancel()
        reconnectWindowTimer = nil
        if resumed {
            Self.logger.info("Reconnected; session resumed")
        } else {
            // The server no longer had the session (for example it restarted).
            Self.logger.info("Reconnected; server started a new session")
        }
        phase = .active(.listening)
    }

    // MARK: - Keepalive (SPEC §6.9)

    private func schedulePing() {
        pingTimer = timers.schedule(after: Timing.pingInterval) { [weak self] in
            guard let self, socketState == .open else { return }
            socket.sendPing()
            pongTimer = timers.schedule(after: Timing.pong) { [weak self] in
                guard let self else { return }
                if isReconnecting {
                    reconnectAttemptFailed()
                } else {
                    connectionLost()
                }
            }
            schedulePing()
        }
    }

    // MARK: - Control messages

    private func handle(text: String) {
        let message: ServerMessage
        do {
            message = try ServerMessage.decode(text)
        } catch let .tooLarge(byteCount) {
            Self.logger.error("Text message too large: \(byteCount, privacy: .public) bytes")
            fail(.connectionLost, closeCode: WireProtocol.CloseCode.messageTooBig)
            return
        } catch {
            Self.logger.error("Ignored text message: \(String(describing: error), privacy: .public)")
            return
        }

        if isReconnecting {
            // Until the reopened connection is ready, only its answer counts.
            switch message {
            case .sessionReady, .sessionEnd, .error: break
            default: return
            }
        }

        switch message {
        case let .sessionReady(sessionID, audioFormats, _, resumeToken, resumed, catalog):
            guard phase == .connecting || isReconnecting else {
                Self.logger.error("Unexpected session.ready")
                return
            }
            guard let id = callID, useCodec(for: audioFormats) else {
                fail(.incompatibleServer)
                return
            }
            readyTimer?.cancel()
            readyTimer = nil
            record(.ready)
            resume = resumeToken.map { ResumeInfo(sessionId: sessionID, token: $0) }
            voices.remember(catalog)
            if isReconnecting {
                reconnected(resumed: resumed)
                return
            }
            if let callStartedAt {
                stats.readyMs = Int((ContinuousClock.now - callStartedAt) / .milliseconds(1))
            }
            // An answered incoming call is already connected in CallKit.
            if !isIncoming {
                call.reportConnected(callID: id)
            }
            phase = .active(.listening)
        case .agentSpeakingStarted:
            guard case .active = phase else { return }
            discardingAudio = false
            stats.agentTurns += 1
            audio.beginAgentTurn()
            phase = .active(.agentSpeaking)
        case .agentSpeakingStopped:
            guard case .active = phase else { return }
            audio.endAgentTurn()
            phase = .active(.listening)
        case .playbackClear:
            guard case .active = phase else { return }
            stats.clears += 1
            audio.clearPlayback()
            downlinkDecoder?.reset()
            discardingAudio = true
        case .transcript:
            // Transcripts are never requested in Phase 1 and are never logged.
            break
        case let .sessionEnd(reason):
            if phase == .ending {
                finishHangUp()
            } else if reason == .error {
                fail(.serverError)
            } else {
                endRemotely()
            }
        case let .error(code, errorMessage, fatal):
            Self.logger.error("Server error \(code, privacy: .public) fatal \(fatal, privacy: .public): \(errorMessage, privacy: .private)")
            if fatal, code == "start_timeout", phase == .connecting {
                // The server never got this connection's `session.start`.
                connectAttemptFailed(.serverError, detail: code)
            } else if fatal {
                fail(CallFailure(serverErrorCode: code))
            }
        case let .unknown(type):
            Self.logger.info("Ignored message type \(type, privacy: .public)")
        }
    }

    // MARK: - Codecs (SPEC §5.6)

    /// Opus when this Watch can encode and decode it; else PCM only.
    static var availableCodecs: [String] {
        OpusEncoder(sampleRate: WireAudioFormat.uplink.sampleRate, bitRate: opusUplinkBitRate) != nil
            && OpusDecoder(sampleRate: WireAudioFormat.downlink.sampleRate) != nil
            ? [WireCodec.opus] : []
    }

    static let opusUplinkBitRate = 24_000

    /// Sets up the codec `session.ready` chose; false for formats this
    /// Watch did not offer.
    private func useCodec(for formats: AudioFormats) -> Bool {
        switch formats {
        case .version1:
            uplinkEncoder = nil
            downlinkDecoder = nil
            return true
        case .opus where audioCodecs.contains(WireCodec.opus):
            uplinkEncoder = OpusEncoder(sampleRate: WireAudioFormat.uplink.sampleRate, bitRate: Self.opusUplinkBitRate)
            downlinkDecoder = OpusDecoder(sampleRate: WireAudioFormat.downlink.sampleRate)
            Self.logger.info("Audio codec: Opus")
            return uplinkEncoder != nil && downlinkDecoder != nil
        default:
            return false
        }
    }

    // MARK: - Audio

    private func handle(audio received: Data) {
        let format = WireAudioFormat.downlink
        if received.count > format.maxFrameByteCount {
            Self.logger.error("Downlink frame too large: \(received.count, privacy: .public) bytes")
            fail(.connectionLost, closeCode: WireProtocol.CloseCode.messageTooBig)
            return
        }
        stats.downlinkPackets += 1
        stats.downlinkBytes += received.count
        guard case .active = phase else {
            stats.droppedInactive += 1
            return
        }
        guard !discardingAudio else {
            stats.droppedDiscarding += 1
            return
        }
        var frame = received
        if let downlinkDecoder {
            guard let pcm = downlinkDecoder.decode(received) else {
                stats.decodeFailures += 1
                Self.logger.error("Dropped undecodable downlink packet of \(received.count, privacy: .public) bytes")
                return
            }
            frame = pcm
        }
        guard format.isValidFrame(byteCount: frame.count) else {
            stats.droppedInvalid += 1
            Self.logger.error("Dropped downlink frame of \(frame.count, privacy: .public) bytes")
            return
        }
        stats.framesEnqueued += 1
        audio.enqueuePlayback(frame)
    }

    /// Mic audio goes out only after `session.ready`, while unmuted, and
    /// never after `session.end` (SPEC §6.4).
    private func sendUplink(_ frame: Data) {
        guard case let .active(activity) = phase, activity != .reconnecting,
              !isMuted, socketState == .open else { return }
        if let uplinkEncoder {
            guard let packet = uplinkEncoder.encode(frame) else { return }
            socket.send(audio: packet)
        } else {
            socket.send(audio: frame)
        }
    }

    // MARK: - Incoming calls (SPEC §4.7)

    /// A VoIP push arrived. PushKit requires every push to be reported to
    /// CallKit at once, so this always reports a call; one the Watch cannot
    /// take (busy, or no server configured) is ended straight away.
    /// `completion` runs once CallKit has answered, for PushKit's handler.
    func ring(callID id: UUID, caller: String? = nil, completion: @escaping () -> Void) {
        let isFree: Bool = switch phase {
        case .idle, .failed: callID == nil
        default: false
        }
        guard isFree, case let .success(server) = configuration() else {
            Self.logger.info("Incoming call declined: \(String(describing: self.phase), privacy: .public)")
            call.reportIncoming(callID: id, caller: caller) { [weak self] error in
                if error == nil { self?.call.reportEnded(callID: id, reason: .unanswered) }
                completion()
            }
            return
        }
        beginTrail(with: .ring)
        callID = id
        isIncoming = true
        self.server = server
        failureDetail = nil
        stats = CallStats()
        stats.appActiveAtEnd = isAppActive
        callStartedAt = .now
        phase = .ringing
        // The server prepares the ring's first line as it rings.
        openings.fetch(.ring(id), voiceID: voices.selectedID, server: server)
        ringTimer = timers.schedule(after: Timing.ring) { [weak self] in
            guard let self, callID == id, phase == .ringing else { return }
            Self.logger.info("Incoming call not answered")
            call.reportEnded(callID: id, reason: .unanswered)
            reportMissed(id)
            cancelTimers()
            resetCall()
            phase = .idle
        }
        call.reportIncoming(callID: id, caller: caller) { [weak self] error in
            defer { completion() }
            guard let self, let error, callID == id, phase == .ringing else { return }
            // CallKit refused the call (for example Do Not Disturb); nothing rings.
            Self.logger.error("Incoming call refused: \(error.localizedDescription, privacy: .private)")
            reportMissed(id)
            cancelTimers()
            resetCall()
            phase = .idle
        }
    }

    /// The ring went unanswered; the server may leave a voicemail (SPEC §6.14).
    private func reportMissed(_ id: UUID) {
        guard let server, callID == id else { return }
        onMissedCall?(id, server)
    }

    // MARK: - Diagnostics (SPEC §8.4)

    /// A server check answered live (SPEC §6.15): Start stops showing a
    /// failure that answer disproves, so it no longer contradicts the green
    /// dot. Other failures stay until the next Start.
    func serverAnsweredLive() {
        noteServer(answered: true)
        guard case let .failed(failure) = phase, failure.isClearedByLiveServer else { return }
        failureDetail = nil
        phase = .idle
    }

    /// The server answered the Watch (`true`), or a request to it failed:
    /// a check, a refresh, a fetch, or a call's upgrade. A call plays its
    /// clip before the upgrade only after a recent answer.
    func noteServer(answered: Bool) {
        lastServerAnswer = (now(), answered)
    }

    private var serverAnsweredRecently: Bool {
        guard let lastServerAnswer, lastServerAnswer.answered else { return false }
        return now() - lastServerAnswer.at <= Timing.serverAnswerFresh
    }

    /// The app moved into or out of the foreground.
    func appBecame(active: Bool) {
        if callID != nil, isAppActive, !active {
            stats.appInactiveCount += 1
        }
        if active != isAppActive {
            record(active ? .foreground : .background)
        }
        isAppActive = active
    }

    /// This call's counters with the engine's state, before it stops.
    private func finalStats() -> CallStats {
        var final = stats
        final.record(audio.stats)
        final.appActiveAtEnd = isAppActive
        final.trail = trail.text
        if let failed = failedCalls.current, failed.isClosed {
            final.record(failed)
        }
        return final
    }

    /// Sends `message`; a `session.end` carrying an earlier failed call
    /// reports it, so it is not sent again.
    private func send(_ message: ClientMessage) {
        socket.send(text: message.encoded())
        if case let .sessionEnd(_, stats) = message, stats?.prevFailure != nil {
            failedCalls.clear()
        }
    }

    // MARK: - Prepared openings

    /// What this call's prepared first line is about: the ring it answers,
    /// or the voicemail it calls back about.
    private var openingSource: OpeningSource? {
        if isIncoming, let callID { return .ring(callID) }
        return voicemailID.map { .voicemail($0) }
    }

    /// The app listed the waiting voicemails: fetch the first line of each
    /// call back ahead, and drop those no longer waiting.
    func prefetchOpenings(voicemailIDs: [String]) {
        openings.keepVoicemails(Set(voicemailIDs))
        guard case let .success(server) = configuration() else { return }
        for id in voicemailIDs {
            openings.fetch(.voicemail(id), voiceID: voices.selectedID, server: server)
        }
    }

    // MARK: - Trail

    /// A new call began: it gets a fresh trail, and the failed call before
    /// it stops recording what followed it.
    private func beginTrail(with event: CallTrail.Event) {
        failedCalls.close(with: event)
        trail = CallTrail()
        trail.record(event)
        connectAttempts = 0
        offlineRetries = 0
    }

    /// Records `event` in this call's trail, or, between calls, after the
    /// last failed call.
    private func record(_ event: CallTrail.Event) {
        if callID != nil {
            trail.record(event)
        } else {
            failedCalls.record(event)
        }
    }

    private func saveFailure(_ failure: CallFailure, detail: String? = nil) {
        let reason = detail.map { "\(failure.rawValue): \($0)" } ?? failure.rawValue
        failedCalls.add(FailedCall(failure: reason, trail: trail.text))
    }

    // MARK: - Helpers

    private func cancelTimers() {
        cancelConnectionTimers()
        for timer in [activationTimer, hangUpTimer, ringTimer, reconnectWindowTimer, reconnectDelayTimer, offlineRetryTimer] {
            timer?.cancel()
        }
        activationTimer = nil
        hangUpTimer = nil
        ringTimer = nil
        reconnectWindowTimer = nil
        reconnectDelayTimer = nil
        offlineRetryTimer = nil
    }

    /// The timers of one connection: opening, `session.ready`, keepalive.
    private func cancelConnectionTimers() {
        for timer in [openTimer, readyTimer, pingTimer, pongTimer] {
            timer?.cancel()
        }
        openTimer = nil
        readyTimer = nil
        pingTimer = nil
        pongTimer = nil
    }

    private func resetCall() {
        if let source = openingSource {
            openings.forget(source)
        }
        awaitingOpening = false
        clipLeadsUpgrade = false
        openingTimer?.cancel()
        openingTimer = nil
        openings.onFetched = nil
        callID = nil
        isIncoming = false
        voicemailID = nil
        playedAcknowledgment = false
        playedOpening = false
        server = nil
        socketState = .none
        discardingAudio = false
        isMuted = false
        resume = nil
        reconnectAttempts = 0
        uplinkEncoder = nil
        downlinkDecoder = nil
    }
}

// MARK: - CallProviderDelegate

extension SessionController: CallProviderDelegate {
    func callProviderShouldStartCall(callID: UUID) -> Bool {
        guard callID == self.callID, phase == .starting else { return false }
        record(.startAction)
        do {
            try audio.configureSession()
            return true
        } catch {
            // Failing the action ends the call in CallKit; nothing to report.
            Self.logger.error("Audio session category failed: \(error.localizedDescription, privacy: .private)")
            record(.failed)
            saveFailure(.audioUnavailable)
            cancelTimers()
            resetCall()
            phase = .failed(.audioUnavailable)
            return false
        }
    }

    /// SPEC §4.7: answered. From here the call runs as an outgoing call does
    /// from §4.2 step 2.
    func callProviderShouldAnswerCall(callID: UUID) -> Bool {
        guard callID == self.callID, phase == .ringing else { return false }
        record(.answer)
        ringTimer?.cancel()
        ringTimer = nil
        do {
            try audio.configureSession()
        } catch {
            Self.logger.error("Audio session category failed: \(error.localizedDescription, privacy: .private)")
            record(.failed)
            saveFailure(.audioUnavailable)
            cancelTimers()
            resetCall()
            phase = .failed(.audioUnavailable)
            return false
        }
        phase = .starting
        callStartedAt = .now
        activationTimer = timers.schedule(after: Timing.audioActivation) { [weak self] in
            self?.fail(.audioUnavailable)
        }
        audio.requestRecordPermission { [weak self] granted in
            guard let self, !granted, self.callID == callID else { return }
            fail(.microphoneDenied)
        }
        return true
    }

    /// SPEC §4.2 step 3: only now start the engine and open the socket.
    func callProviderDidActivateAudioSession() {
        guard phase == .starting, callID != nil else { return }
        record(.activated)
        activationTimer?.cancel()
        activationTimer = nil
        phase = .connecting
        do {
            try audio.start()
        } catch {
            Self.logger.error("Audio engine failed to start: \(error.localizedDescription, privacy: .private)")
            fail(.audioUnavailable)
            return
        }
        // The wearer hears the agent at once, while the connection opens: the
        // ring's or call back's own first line if the server prepared it in
        // time, else the acknowledgment. A line still on its way
        // (a call back started from the notification) gets a moment. Without
        // a recent answer from the server, either waits for the upgrade, so a
        // call that cannot connect plays nothing.
        clipLeadsUpgrade = serverAnsweredRecently
        if let source = openingSource, openings.pcm(for: source) == nil, openings.isFetching(source) {
            awaitingOpening = true
            openingTimer = timers.schedule(after: Timing.openingWait) { [weak self] in self?.playOpeningOrAcknowledgment() }
            openings.onFetched = { [weak self] fetched in
                guard let self, fetched == openingSource else { return }
                playOpeningOrAcknowledgment()
            }
        } else {
            awaitingOpening = true
            playOpeningOrAcknowledgment()
        }
        openSocket()
    }

    /// Plays the call's prepared first line if it is here, else the kept
    /// acknowledgment; once per call, and always before `session.start`
    /// says which. Before the upgrade only after a recent server
    /// answer.
    private func playOpeningOrAcknowledgment() {
        guard awaitingOpening, clipLeadsUpgrade || socketState == .open else { return }
        awaitingOpening = false
        openingTimer?.cancel()
        openingTimer = nil
        openings.onFetched = nil
        if let source = openingSource, let pcm = openings.pcm(for: source) {
            audio.playAcknowledgment(pcm)
            playedOpening = true
            playedAcknowledgment = true
            record(.openingPlayed)
        } else if let pcm = acknowledgments.pcm(for: voices.selectedID) {
            audio.playAcknowledgment(pcm)
            playedAcknowledgment = true
            record(.acknowledged)
        }
    }

    func callProviderDidDeactivateAudioSession() {
        record(.deactivated)
        switch phase {
        case .connecting, .active: fail(.audioInterrupted)
        default: break
        }
    }

    func callProviderPerformEndCall(callID: UUID, completion: @escaping @MainActor () -> Void) {
        record(.endAction)
        guard callID == self.callID else {
            completion()
            return
        }
        // Declined while ringing (SPEC §4.7).
        if phase == .ringing {
            reportMissed(callID)
        }
        hangUp(completion: completion)
    }

    func callProviderSetMuted(callID: UUID, muted: Bool) {
        guard callID == self.callID else { return }
        setMuted(muted)
    }

    func callProviderDidReset() {
        Self.logger.info("Provider reset")
        record(.reset)
        cancelTimers()
        audio.stop()
        closeSocket(code: WireProtocol.CloseCode.normal)
        endCompletion = nil
        resetCall()
        phase = .idle
    }

    func callProviderTimedOut() {
        record(.timedOut)
    }
}
