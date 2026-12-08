@preconcurrency import AVFAudio
import os

// MARK: - AudioEngine

/// `AVAudioSession` and a voice-processing `AVAudioEngine` for one call at
/// a time (SPEC §5.1, §5.2), following Apple's Speakerbox sample. CallKit
/// activates and deactivates the session; this class never calls
/// `setActive(_:)`.
final class AudioEngine: AudioEngining {
    var onUplinkFrame: (@MainActor (Data) -> Void)?
    var onFailure: (@MainActor () -> Void)?

    private var engine: AVAudioEngine?
    private var player: AVAudioPlayerNode?
    private var playback: PlaybackQueue?
    private var configurationObserver: (any NSObjectProtocol)?
    private var configurationChanges = 0
    private var startedAt: ContinuousClock.Instant?
    private var firstConfigurationChangeMs: Int?
    private var sessionObservers: [any NSObjectProtocol] = []
    private var renderTicks = 0
    private var outputStuckTicks = 0
    private var playerStuckTicks = 0
    private var lastOutputSampleTime: AVAudioFramePosition?
    private var lastPlayerSampleTime: AVAudioFramePosition?
    private var interruptions = 0
    private var routeChanges = 0
    private var lastRouteChangeReason: Int?
    private var mediaResets = 0
    private var silenceHints = 0
    private var played: PlayedCounter?
    private var watchdog: Task<Void, Never>?
    private var stallCheck = PlaybackStallCheck()
    /// Buffers scheduled before the current player was built.
    private var scheduledBase = 0
    /// Buffers earlier players of this call finished with.
    private var playedBefore = 0
    private var stallRebuilds = 0
    /// Restarts after a stall allowed per call.
    static let maxStallRebuilds = 3
    /// The acknowledgment waiting for the engine to settle.
    private var pendingAcknowledgment: Data?
    private var acknowledgmentFallback: Task<Void, Never>?
    private var acknowledgmentMs: Int?
    /// The longest an acknowledgment waits for the engine's first
    /// configuration change, which on a Watch comes 0.4 to 0.75 s after it
    /// starts and drops whatever the player has scheduled.
    static let acknowledgmentWait: Duration = .seconds(1)
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Audio")

    // MARK: - Session

    func requestRecordPermission(completion: @escaping @MainActor (Bool) -> Void) {
        AVAudioApplication.requestRecordPermission { @Sendable granted in
            // Runs on an arbitrary queue.
            Task { @MainActor in completion(granted) }
        }
    }

    func configureSession() throws {
        try AVAudioSession.sharedInstance().setCategory(.playAndRecord, mode: .voiceChat)
    }

    // MARK: - Engine

    func start() throws {
        stop()
        configurationChanges = 0
        firstConfigurationChangeMs = nil
        stallRebuilds = 0
        playedBefore = 0
        scheduledBase = 0
        renderTicks = 0
        outputStuckTicks = 0
        playerStuckTicks = 0
        lastOutputSampleTime = nil
        lastPlayerSampleTime = nil
        interruptions = 0
        routeChanges = 0
        lastRouteChangeReason = nil
        mediaResets = 0
        silenceHints = 0
        acknowledgmentMs = nil
        startedAt = .now
        let adapter = try buildEngine()
        playback = PlaybackQueue(player: adapter)
        observeSession()
        startWatchdog()
    }

    func stop() {
        watchdog?.cancel()
        watchdog = nil
        acknowledgmentFallback?.cancel()
        acknowledgmentFallback = nil
        pendingAcknowledgment = nil
        for observer in sessionObservers {
            NotificationCenter.default.removeObserver(observer)
        }
        sessionObservers = []
        tearDownEngine()
        playback = nil
    }

    /// A new voice-processing engine and player, started and playing.
    private func buildEngine() throws -> PlayerNodeAdapter {
        let engine = AVAudioEngine()
        // Echo cancellation; also enables voice processing on the output
        // node. Only changeable while the engine is stopped.
        try engine.inputNode.setVoiceProcessingEnabled(true)

        let player = AVAudioPlayerNode()
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: PlaybackQueue.playerFormat)
        try installTap(on: engine)

        engine.prepare()
        try engine.start()
        player.play()

        self.engine = engine
        self.player = player
        let adapter = PlayerNodeAdapter(player)
        played = adapter.played
        stallCheck = PlaybackStallCheck()
        configurationObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: engine,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.restartAfterConfigurationChange() }
        }
        return adapter
    }

    private func tearDownEngine() {
        if let configurationObserver {
            NotificationCenter.default.removeObserver(configurationObserver)
        }
        configurationObserver = nil
        engine?.inputNode.removeTap(onBus: 0)
        player?.stop()
        engine?.stop()
        engine = nil
        player = nil
        played = nil
    }

    /// Converts tap buffers on the audio thread and hands whole frames to
    /// the main actor in capture order.
    private func installTap(on engine: AVAudioEngine) throws {
        let inputFormat = engine.inputNode.outputFormat(forBus: 0)
        let converter = try UplinkConverter(inputFormat: inputFormat)
        let sink = UplinkSink(converter: converter) { [weak self] frame in
            self?.onUplinkFrame?(frame)
        }
        engine.inputNode.installTap(onBus: 0, bufferSize: 1_024, format: inputFormat, block: sink.tapBlock)
    }

    /// A route change (for example AirPods), or voice processing settling
    /// just after the engine starts, stops the engine and may change the
    /// input format: restart the graph.
    private func restartAfterConfigurationChange() {
        guard engine != nil else { return }
        configurationChanges += 1
        if firstConfigurationChangeMs == nil, let startedAt {
            firstConfigurationChangeMs = Int((ContinuousClock.now - startedAt) / .milliseconds(1))
        }
        Self.logger.info("Audio configuration changed; restarting engine")
        restartGraph()
        playPendingAcknowledgment()
    }

    /// Stops the player, dropping whatever it has scheduled, reconnects it,
    /// rebuilds the tap, and starts the engine and the player again. A
    /// player that stays "playing" across an engine restart can keep
    /// rendering and never take its scheduled buffers, which left whole
    /// calls silent.
    private func restartGraph() {
        guard let engine, let player else { return }
        playedBefore += played?.count ?? 0
        player.stop()
        engine.stop()
        engine.inputNode.removeTap(onBus: 0)
        engine.disconnectNodeOutput(player)
        engine.connect(player, to: engine.mainMixerNode, format: PlaybackQueue.playerFormat)
        // A fresh counter: the stop above completes the dropped buffers.
        let adapter = PlayerNodeAdapter(player)
        played = adapter.played
        playback?.replacePlayer(adapter)
        scheduledBase = playback?.scheduledCount ?? 0
        stallCheck = PlaybackStallCheck()
        do {
            try installTap(on: engine)
            engine.prepare()
            try engine.start()
            player.play()
        } catch {
            Self.logger.error("Engine restart failed: \(error.localizedDescription, privacy: .private)")
            stop()
            onFailure?()
        }
    }

    // MARK: - Watchdog

    private func startWatchdog() {
        watchdog = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                guard !Task.isCancelled, let self else { return }
                self.checkPlayback()
            }
        }
    }

    /// Counts the call's audio session notifications; content-free.
    private func observeSession() {
        let center = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        /// `handle` gets the route change reason, when the notification has one.
        func observe(_ name: Notification.Name, _ handle: @escaping @MainActor (AudioEngine, Int?) -> Void) {
            sessionObservers.append(center.addObserver(forName: name, object: session, queue: .main) { [weak self] note in
                let reason = (note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? NSNumber)?.intValue
                MainActor.assumeIsolated {
                    guard let self else { return }
                    handle(self, reason)
                }
            })
        }
        observe(AVAudioSession.interruptionNotification) { engine, _ in engine.interruptions += 1 }
        observe(AVAudioSession.routeChangeNotification) { engine, reason in
            engine.routeChanges += 1
            engine.lastRouteChangeReason = reason
        }
        observe(AVAudioSession.mediaServicesWereResetNotification) { engine, _ in engine.mediaResets += 1 }
        observe(AVAudioSession.silenceSecondaryAudioHintNotification) { engine, _ in engine.silenceHints += 1 }
    }

    /// Whether the output node and the player rendered since the last check.
    private func checkRendering() {
        renderTicks += 1
        let output = engine?.outputNode.lastRenderTime.flatMap { $0.isSampleTimeValid ? $0.sampleTime : nil }
        if output == nil || output == lastOutputSampleTime { outputStuckTicks += 1 }
        lastOutputSampleTime = output
        let rendered = player?.lastRenderTime.flatMap { $0.isSampleTimeValid ? $0.sampleTime : nil }
        if rendered == nil || rendered == lastPlayerSampleTime { playerStuckTicks += 1 }
        lastPlayerSampleTime = rendered
    }

    private func checkPlayback() {
        checkRendering()
        guard let playback, let played else { return }
        let stalled = stallCheck.isStalled(scheduled: playback.scheduledCount - scheduledBase, played: played.count)
        guard stalled, stallRebuilds < Self.maxStallRebuilds else { return }
        stallRebuilds += 1
        Self.logger.info("Playback stalled; restarting engine")
        restartGraph()
    }

    // MARK: - Playback

    func beginAgentTurn() {
        playback?.beginTurn()
    }

    func endAgentTurn() {
        playback?.endTurn()
    }

    func enqueuePlayback(_ frame: Data) {
        playback?.enqueue(frame)
    }

    func clearPlayback() {
        playback?.clear()
    }

    /// Plays the kept acknowledgment once the engine has settled: after its
    /// first configuration change, or `acknowledgmentWait` after it started.
    /// One that waited for the upgrade usually comes later than that.
    func playAcknowledgment(_ pcm: Data) {
        guard playback != nil else { return }
        pendingAcknowledgment = pcm
        let elapsed = startedAt.map { ContinuousClock.now - $0 } ?? .zero
        if configurationChanges > 0 || elapsed >= Self.acknowledgmentWait {
            playPendingAcknowledgment()
            return
        }
        acknowledgmentFallback = Task { @MainActor [weak self] in
            try? await Task.sleep(for: Self.acknowledgmentWait - elapsed)
            guard !Task.isCancelled else { return }
            self?.playPendingAcknowledgment()
        }
    }

    private func playPendingAcknowledgment() {
        acknowledgmentFallback?.cancel()
        acknowledgmentFallback = nil
        guard let pcm = pendingAcknowledgment, let playback else { return }
        pendingAcknowledgment = nil
        if let startedAt {
            acknowledgmentMs = Int((ContinuousClock.now - startedAt) / .milliseconds(1))
        }
        let size = WireAudioFormat.downlink.maxFrameByteCount
        var start = pcm.startIndex
        while start < pcm.endIndex {
            let end = min(start + size, pcm.endIndex)
            playback.enqueue(Data(pcm[start..<end]))
            start = end
        }
    }

    var stats: AudioStats {
        let session = AVAudioSession.sharedInstance()
        let outputNow = engine?.outputNode.outputFormat(forBus: 0)
        return AudioStats(
            buffersScheduled: playback?.scheduledCount ?? 0,
            convertFailures: playback?.convertFailureCount ?? 0,
            configurationChanges: configurationChanges,
            engineRunning: engine?.isRunning ?? false,
            playerPlaying: player?.isPlaying ?? false,
            outputRoute: session.currentRoute.outputs.map(\.portType.rawValue).joined(separator: ","),
            outputVolume: Double(session.outputVolume),
            buffersPlayed: playedBefore + (played?.count ?? 0),
            firstConfigurationChangeMs: firstConfigurationChangeMs,
            outputRateAtEnd: Int(outputNow?.sampleRate ?? 0),
            outputChannelsAtEnd: Int(outputNow?.channelCount ?? 0),
            stallRebuilds: stallRebuilds,
            renderTicks: renderTicks,
            outputStuckTicks: outputStuckTicks,
            playerStuckTicks: playerStuckTicks,
            interruptions: interruptions,
            routeChanges: routeChanges,
            lastRouteChangeReason: lastRouteChangeReason,
            mediaResets: mediaResets,
            silenceHints: silenceHints,
            acknowledgmentMs: acknowledgmentMs
        )
    }
}

// MARK: - UplinkSink

/// Owns the uplink converter on the audio thread. The engine calls a tap
/// block serially, so the converter is never used concurrently.
private final class UplinkSink: @unchecked Sendable {
    private let converter: UplinkConverter
    private let deliver: @MainActor (Data) -> Void

    init(converter: UplinkConverter, deliver: @escaping @MainActor (Data) -> Void) {
        self.converter = converter
        self.deliver = deliver
    }

    /// A `@Sendable` block formed outside the main actor, so the audio
    /// thread can call it without tripping an isolation check.
    var tapBlock: AVAudioNodeTapBlock {
        { @Sendable [self] buffer, _ in
            for frame in converter.frames(from: buffer) {
                DispatchQueue.main.async { [self] in
                    MainActor.assumeIsolated { deliver(frame) }
                }
            }
        }
    }
}

// MARK: - PlayedCounter

/// Counts buffers the player finished with. The player calls completion
/// handlers on its own thread.
private final class PlayedCounter: Sendable {
    private let lock = OSAllocatedUnfairLock(initialState: 0)

    var count: Int { lock.withLock { $0 } }

    /// A `@Sendable` handler formed outside the main actor.
    var handler: @Sendable (AVAudioPlayerNodeCompletionCallbackType) -> Void {
        { @Sendable [lock] _ in lock.withLock { $0 += 1 } }
    }
}

// MARK: - PlayerNodeAdapter

private final class PlayerNodeAdapter: PlayerNodeScheduling {
    private let node: AVAudioPlayerNode
    let played = PlayedCounter()

    init(_ node: AVAudioPlayerNode) {
        self.node = node
    }

    func schedule(_ buffer: AVAudioPCMBuffer) {
        node.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack, completionHandler: played.handler)
    }

    func stop() {
        node.stop()
    }

    func play() {
        node.play()
    }
}
