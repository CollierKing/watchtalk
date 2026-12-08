import Intents
import os

// MARK: - SiriAuthorizing

/// Siri authorization (`INPreferences`), behind a protocol so the prompt
/// policy is testable without the system.
@MainActor
protocol SiriAuthorizing {
    var status: INSiriAuthorizationStatus { get }
    /// Shows the system prompt (with `NSSiriUsageDescription`).
    func request()
}

extension SiriAuthorizing {
    /// Asks once, when the status is `.notDetermined` and no call is in
    /// progress, so the prompt never interrupts a conversation (SPEC §10.4).
    func requestIfNeeded(during phase: SessionController.Phase) {
        guard status == .notDetermined else { return }
        switch phase {
        case .idle, .failed: request()
        case .ringing, .starting, .connecting, .active, .ending: break
        }
    }

    /// Asks right after a call ends: the phase returns to `idle` or `failed`
    /// from `ending` or `active`. Not on app activation, where an entry
    /// point may be about to start a call (SPEC §10.4).
    func requestAfterCall(from old: SessionController.Phase, to new: SessionController.Phase) {
        switch old {
        case .ending, .active: requestIfNeeded(during: new)
        case .idle, .ringing, .starting, .connecting, .failed: break
        }
    }
}

// MARK: - SiriAuthorization

struct SiriAuthorization: SiriAuthorizing {
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Siri")

    var status: INSiriAuthorizationStatus {
        INPreferences.siriAuthorizationStatus()
    }

    func request() {
        // Not annotated Sendable in the SDK; may run off the main queue.
        INPreferences.requestSiriAuthorization { @Sendable status in
            Self.logger.info("Siri authorization status \(status.rawValue, privacy: .public)")
        }
    }
}
