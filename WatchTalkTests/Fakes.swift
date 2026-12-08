import Foundation
@testable import WatchTalk

// MARK: - FakeCallProvider

@MainActor
final class FakeCallProvider: CallProviding {
    weak var delegate: (any CallProviderDelegate)?

    var startRequests: [UUID] = []
    var endRequests: [UUID] = []
    var muteRequests: [Bool] = []
    var connected: [UUID] = []
    var ended: [CallEndReason] = []
    var incoming: [UUID] = []
    /// Error CallKit gives an incoming call report; `nil` rings.
    var incomingError: (any Error)?

    /// Error passed to every request's completion; `nil` succeeds.
    var requestError: (any Error)?

    func requestStart(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void) {
        startRequests.append(callID)
        completion(requestError)
    }

    func requestEnd(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void) {
        endRequests.append(callID)
        completion(requestError)
    }

    func requestSetMuted(callID: UUID, muted: Bool, completion: @escaping @MainActor ((any Error)?) -> Void) {
        muteRequests.append(muted)
        completion(requestError)
    }

    var incomingCallers: [String?] = []

    func reportIncoming(callID: UUID, caller: String?, completion: @escaping @MainActor ((any Error)?) -> Void) {
        incoming.append(callID)
        incomingCallers.append(caller)
        completion(incomingError)
    }

    func reportConnected(callID: UUID) {
        connected.append(callID)
    }

    func reportEnded(callID: UUID, reason: CallEndReason) {
        ended.append(reason)
    }

    var currentCallID: UUID { startRequests.last! }
}

// MARK: - FakeSocket

@MainActor
final class FakeSocket: AgentSocketing {
    var onEvent: (@MainActor (AgentSocketEvent) -> Void)?

    var openedRequests: [URLRequest] = []
    var sentTexts: [String] = []
    var sentAudio: [Data] = []
    var pingCount = 0
    var closeCodes: [Int] = []
    var cancelCount = 0

    func open(_ request: URLRequest) { openedRequests.append(request) }
    func send(text: String) { sentTexts.append(text) }
    func send(audio: Data) { sentAudio.append(audio) }
    func sendPing() { pingCount += 1 }
    func close(code: Int) { closeCodes.append(code) }
    func cancel() { cancelCount += 1 }

    func emit(_ event: AgentSocketEvent) {
        onEvent?(event)
    }

    /// Delivers a server control message as a text frame.
    func receive(_ json: String) {
        emit(.text(json))
    }

    var sentTypes: [String] {
        sentTexts.compactMap { text in
            let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
            return object?["type"] as? String
        }
    }

    var sentReasons: [String] {
        sentTexts.compactMap { text in
            let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
            return object?["reason"] as? String
        }
    }
}

// MARK: - FakeAudio

@MainActor
final class FakeAudio: AudioEngining {
    var onUplinkFrame: (@MainActor (Data) -> Void)?
    var onFailure: (@MainActor () -> Void)?

    struct Failure: Error {}

    var permissionGranted = true
    var configureFails = false
    var startFails = false

    var configureCount = 0
    var startCount = 0
    var stopCount = 0
    var beginTurnCount = 0
    var endTurnCount = 0
    var enqueued: [Data] = []
    var clearCount = 0

    func requestRecordPermission(completion: @escaping @MainActor (Bool) -> Void) {
        completion(permissionGranted)
    }

    func configureSession() throws {
        configureCount += 1
        if configureFails { throw Failure() }
    }

    func start() throws {
        startCount += 1
        if startFails { throw Failure() }
    }

    func stop() { stopCount += 1 }
    func beginAgentTurn() { beginTurnCount += 1 }
    func endAgentTurn() { endTurnCount += 1 }
    func enqueuePlayback(_ frame: Data) { enqueued.append(frame) }
    func clearPlayback() { clearCount += 1 }
    var acknowledgments: [Data] = []
    func playAcknowledgment(_ pcm: Data) { acknowledgments.append(pcm) }
    var stats = AudioStats()

    func capture(_ frame: Data) {
        onUplinkFrame?(frame)
    }
}

// MARK: - TestClock

/// The time a session reads, moved on by the test.
@MainActor
final class TestClock {
    var now = ContinuousClock.now

    func advance(by duration: Duration) {
        now += duration
    }
}

// MARK: - ManualTimers

/// A clock the test advances by firing every pending timer of one duration.
@MainActor
final class ManualTimers: CallTimerScheduling {
    final class Entry: CallTimer {
        let delay: Duration
        let fire: @MainActor () -> Void
        var isCancelled = false
        var hasFired = false

        init(delay: Duration, fire: @escaping @MainActor () -> Void) {
            self.delay = delay
            self.fire = fire
        }

        func cancel() { isCancelled = true }
    }

    private(set) var entries: [Entry] = []

    func schedule(after delay: Duration, _ fire: @escaping @MainActor () -> Void) -> any CallTimer {
        let entry = Entry(delay: delay, fire: fire)
        entries.append(entry)
        return entry
    }

    /// Fires every pending timer scheduled with `delay`.
    func fire(_ delay: Duration) {
        let due = entries.filter { $0.delay == delay && !$0.isCancelled && !$0.hasFired }
        for entry in due {
            entry.hasFired = true
            entry.fire()
        }
    }

    func pendingCount(_ delay: Duration) -> Int {
        entries.filter { $0.delay == delay && !$0.isCancelled && !$0.hasFired }.count
    }

    var pendingCount: Int {
        entries.filter { !$0.isCancelled && !$0.hasFired }.count
    }
}
