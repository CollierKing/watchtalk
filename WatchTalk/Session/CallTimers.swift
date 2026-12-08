// MARK: - CallTimer

/// A scheduled one-shot timer that can be cancelled before it fires.
@MainActor
protocol CallTimer: AnyObject {
    func cancel()
}

// MARK: - CallTimerScheduling

/// Schedules the SPEC §4.5 timeouts and the §6.9 keepalive. Tests replace it
/// with a manual clock.
@MainActor
protocol CallTimerScheduling: AnyObject {
    func schedule(after delay: Duration, _ fire: @escaping @MainActor () -> Void) -> any CallTimer
}

// MARK: - TaskTimerScheduler

/// Timers backed by `Task.sleep` on the main actor.
final class TaskTimerScheduler: CallTimerScheduling {
    typealias Sleep = @Sendable (Duration) async throws -> Void

    private let sleep: Sleep

    /// `sleep` is replaceable so tests can control when a deadline passes.
    init(sleep: @escaping Sleep = { try await Task.sleep(for: $0) }) {
        self.sleep = sleep
    }

    func schedule(after delay: Duration, _ fire: @escaping @MainActor () -> Void) -> any CallTimer {
        TaskTimer(task: Task { @MainActor [sleep] in
            do {
                try await sleep(delay)
            } catch {
                return
            }
            // `cancel()` may run after the sleep returned but before this
            // task resumed on the main actor.
            guard !Task.isCancelled else { return }
            fire()
        })
    }

    // MARK: - TaskTimer

    private final class TaskTimer: CallTimer {
        private let task: Task<Void, Never>

        init(task: Task<Void, Never>) {
            self.task = task
        }

        func cancel() {
            task.cancel()
        }
    }
}
