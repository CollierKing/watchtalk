import Foundation
import os

// MARK: - FailoverSocket

/// Opens each connection on two paths and keeps the first that completes
/// its upgrade (SPEC §9.3). `system` lets watchOS pick the path, which with
/// the iPhone in Bluetooth range goes through the iPhone even when the
/// iPhone has no internet. `direct` uses only the Watch's own Wi-Fi or
/// cellular. `direct` starts after `directHeadStart`, or as soon as
/// `system` fails, so a working iPhone path normally wins alone.
///
/// ```text
/// open -> [system] ----------------> first .opened wins, other cancelled
///      -> 1 s -> [direct: Wi-Fi/LTE] ^
/// ```
///
/// An HTTP status from either path ends the attempt at once: the server
/// was reached and answered. The attempt fails only when both paths fail;
/// the caller's open timeout bounds it.
final class FailoverSocket: AgentSocketing {
    var onEvent: (@MainActor (AgentSocketEvent) -> Void)?

    static let directHeadStart: Duration = .seconds(1)

    private enum Leg: String {
        case system
        case direct
    }

    private enum LegState {
        case idle
        case opening
        case failed(AgentSocketEvent)
    }

    private let system: any AgentSocketing
    private let direct: any AgentSocketing
    private let timers: any CallTimerScheduling

    private var request: URLRequest?
    private var winner: Leg?
    private var systemState = LegState.idle
    private var directState = LegState.idle
    private var headStartTimer: (any CallTimer)?
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Socket")

    init(system: any AgentSocketing, direct: any AgentSocketing, timers: any CallTimerScheduling) {
        self.system = system
        self.direct = direct
        self.timers = timers
        system.onEvent = { [weak self] event in self?.handle(event, from: .system) }
        direct.onEvent = { [weak self] event in self?.handle(event, from: .direct) }
    }

    // MARK: - AgentSocketing

    func open(_ request: URLRequest) {
        cancel()
        self.request = request
        systemState = .opening
        system.open(request)
        headStartTimer = timers.schedule(after: Self.directHeadStart) { [weak self] in
            self?.startDirect()
        }
    }

    func send(text: String) {
        winnerSocket?.send(text: text)
    }

    func send(audio: Data) {
        winnerSocket?.send(audio: audio)
    }

    func sendPing() {
        winnerSocket?.sendPing()
    }

    func close(code: Int) {
        if let winnerSocket {
            winnerSocket.close(code: code)
            reset()
        } else {
            cancel()
        }
    }

    func cancel() {
        system.cancel()
        direct.cancel()
        reset()
    }

    // MARK: - Legs

    private var winnerSocket: (any AgentSocketing)? {
        winner.map(socket(for:))
    }

    private func socket(for leg: Leg) -> any AgentSocketing {
        switch leg {
        case .system: system
        case .direct: direct
        }
    }

    private func startDirect() {
        headStartTimer?.cancel()
        headStartTimer = nil
        guard winner == nil, let request, case .idle = directState else { return }
        Self.logger.info("Opening the direct path")
        directState = .opening
        direct.open(request)
    }

    private func handle(_ event: AgentSocketEvent, from leg: Leg) {
        if let winner {
            guard leg == winner else { return }
            if Self.endsConnection(event) { reset() }
            onEvent?(event)
            return
        }
        guard request != nil else { return }
        switch event {
        case .opened:
            Self.logger.info("Connected on the \(leg.rawValue, privacy: .public) path")
            winner = leg
            headStartTimer?.cancel()
            headStartTimer = nil
            let loser: Leg = leg == .system ? .direct : .system
            socket(for: loser).cancel()
            onEvent?(.opened)
        case .failed(.some(_), _):
            // The server answered on this path; the other would get the same.
            finish(with: event)
        case .failed, .closed:
            legFailed(leg, event)
        case .text, .binary, .pong, .path:
            break
        }
    }

    private func legFailed(_ leg: Leg, _ event: AgentSocketEvent) {
        Self.logger.info("The \(leg.rawValue, privacy: .public) path failed to open")
        switch leg {
        case .system:
            systemState = .failed(event)
            if case .idle = directState {
                startDirect()
            } else if case .failed = directState {
                finish(with: event)
            }
        case .direct:
            directState = .failed(event)
            if case let .failed(systemEvent) = systemState {
                // The system path's error says more about the usual route.
                finish(with: systemEvent)
            }
        }
    }

    /// Ends an attempt that never opened and reports `event`.
    private func finish(with event: AgentSocketEvent) {
        system.cancel()
        direct.cancel()
        reset()
        onEvent?(event)
    }

    private func reset() {
        headStartTimer?.cancel()
        headStartTimer = nil
        request = nil
        winner = nil
        systemState = .idle
        directState = .idle
    }

    private static func endsConnection(_ event: AgentSocketEvent) -> Bool {
        switch event {
        case .closed, .failed: true
        default: false
        }
    }
}
