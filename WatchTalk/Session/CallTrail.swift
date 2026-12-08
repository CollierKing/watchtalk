import Foundation

// MARK: - CallTrail

/// A content-free timeline of one call attempt (SPEC §8.4): one
/// letter per event followed by the tenths of a second since the attempt
/// began, for example `t0s1a8o8u14r29`. Sent in `session.end` stats as
/// `trail`, and kept for a failed call until the next call reports it.
struct CallTrail: Codable, Equatable, Sendable {

    // MARK: - Events

    enum Event: String, Sendable {
        /// Start or call back tapped, or an entry point started a call.
        case tap = "t"
        /// A VoIP push was reported to CallKit as an incoming call.
        case ring = "i"
        /// `CXAnswerCallAction` performed.
        case answer = "n"
        /// `CXStartCallAction` performed.
        case startAction = "s"
        /// The start transaction failed.
        case startRefused = "S"
        /// `provider(_:didActivate:)`.
        case activated = "a"
        /// The kept acknowledgment was handed to the engine.
        case acknowledged = "h"
        /// The ring's or call back's prepared first line handed to the engine.
        case openingPlayed = "p"
        /// A socket was opened (`task.resume()`).
        case socketOpen = "o"
        /// The upgrade completed.
        case upgraded = "u"
        /// The first connection is opened again after a failed attempt.
        case retry = "R"
        /// `session.ready`.
        case ready = "r"
        /// The connection dropped during the call; reconnecting.
        case lost = "l"
        /// The socket failed (`x`) or the server closed it (`c`).
        case socketFailed = "x"
        case socketClosed = "c"
        /// The call ended as failed.
        case failed = "f"
        /// End tapped in the app; a later `e` without it was ended by the
        /// system (its call screen, a gesture, or another call).
        case endTapped = "E"
        /// `perform(CXEndCallAction)`, for this call or any other.
        case endAction = "e"
        /// `provider(_:didDeactivate:)`.
        case deactivated = "d"
        /// `providerDidReset(_:)`.
        case reset = "z"
        /// CallKit timed out performing an action.
        case timedOut = "k"
        /// The app left (`b`) or returned to (`g`) the foreground.
        case background = "b"
        case foreground = "g"
        /// The app launched (recorded only after a failed call).
        case launch = "L"
    }

    static let maxLength = 64

    let startedAt: Date
    private(set) var text = ""

    init(startedAt: Date = .now) {
        self.startedAt = startedAt
    }

    /// Appends `event` at `date`. Once full, the trail ends with `+`.
    mutating func record(_ event: Event, at date: Date = .now) {
        guard !text.hasSuffix("+") else { return }
        let tenths = max(0, Int((date.timeIntervalSince(startedAt) * 10).rounded(.down)))
        let token = "\(event.rawValue)\(tenths)"
        if text.count + token.count <= Self.maxLength - 1 {
            text += token
        } else {
            text += "+"
        }
    }
}

// MARK: - FailedCall

/// The latest call that failed since a call last reported one.
/// The server can only learn about it from a later call's `session.end`.
struct FailedCall: Codable, Equatable, Sendable {
    /// The failure and its detail, for example `serverUnreachable: No answer in 5 s`.
    var failure: String
    /// The failed call's trail.
    var trail: String
    /// What happened after the failure, in tenths of a second since it,
    /// until the next call began.
    var after: CallTrail
    /// Set once the next call began; `after` no longer changes.
    var isClosed = false
    /// Failed calls since the last report, this one included.
    var count = 1

    init(failure: String, trail: String, failedAt: Date = .now) {
        self.failure = String(failure.prefix(CallTrail.maxLength))
        self.trail = trail
        after = CallTrail(startedAt: failedAt)
    }

    /// Seconds from the failure to `date`.
    func age(at date: Date = .now) -> Int {
        max(0, Int(date.timeIntervalSince(after.startedAt)))
    }
}

// MARK: - FailedCallStore

/// Keeps the unreported failed call across launches, since a failed call
/// can be followed by the app being ended. `defaults` is `nil` in tests,
/// which keeps it in memory only.
@MainActor
final class FailedCallStore {
    private let defaults: UserDefaults?
    private static let key = "lastFailedCall"

    private(set) var current: FailedCall?

    init(defaults: UserDefaults? = nil) {
        self.defaults = defaults
        if let data = defaults?.data(forKey: Self.key) {
            current = try? JSONDecoder().decode(FailedCall.self, from: data)
        }
    }

    /// A call failed: it replaces an earlier unreported failure, whose
    /// `after` it ends, and adds to its count. A call ended by the server
    /// sends no `session.end`, so a failure before it can stay unreported.
    func add(_ failed: FailedCall) {
        var latest = failed
        latest.count = (current?.count ?? 0) + 1
        save(latest)
    }

    /// Records an event between the failure and the next call.
    func record(_ event: CallTrail.Event) {
        guard var failed = current, !failed.isClosed else { return }
        failed.after.record(event)
        save(failed)
    }

    /// The next call began: `after` ends with its tap.
    func close(with event: CallTrail.Event) {
        guard var failed = current, !failed.isClosed else { return }
        failed.after.record(event)
        failed.isClosed = true
        save(failed)
    }

    /// The failure was sent to the server.
    func clear() {
        current = nil
        defaults?.removeObject(forKey: Self.key)
    }

    private func save(_ failed: FailedCall) {
        current = failed
        if let data = try? JSONEncoder().encode(failed) {
            defaults?.set(data, forKey: Self.key)
        }
    }
}
