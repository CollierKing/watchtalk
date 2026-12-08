import Foundation
import Testing
@testable import WatchTalk

// MARK: - SleepGate

/// A sleep that returns only when the test opens the gate.
private final class SleepGate: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<Void, Never>?

    var isSleeping: Bool { lock.withLock { continuation != nil } }

    func sleep(_ delay: Duration) async {
        await withCheckedContinuation { continuation in
            lock.withLock { self.continuation = continuation }
        }
    }

    /// Ends the sleep. The timer task still has to resume on the main actor.
    func open() {
        let continuation = lock.withLock {
            defer { self.continuation = nil }
            return self.continuation
        }
        continuation?.resume()
    }
}

// MARK: - Task timers

@MainActor
@Suite("Task timer scheduler")
struct TaskTimerSchedulerTests {
    @MainActor
    private final class Counter {
        var value = 0
    }

    private func waitUntil(_ condition: () -> Bool) async {
        for _ in 0..<500 where !condition() {
            try? await Task.sleep(for: .milliseconds(10))
        }
    }

    @Test func firesAfterItsDelay() async {
        let fired = Counter()
        _ = TaskTimerScheduler().schedule(after: .zero) { fired.value += 1 }
        await waitUntil { fired.value > 0 }
        #expect(fired.value == 1)
    }

    @Test func cancelledInTheSameTurnNeverFires() async {
        let fired = Counter()
        let timer = TaskTimerScheduler().schedule(after: .zero) { fired.value += 1 }
        timer.cancel()
        try? await Task.sleep(for: .milliseconds(50))
        #expect(fired.value == 0)
    }

    /// The sleep has already returned when `cancel()` runs, but the timer
    /// task has not resumed on the main actor yet.
    @Test func cancelledAfterItsDeadlineNeverFires() async {
        let gate = SleepGate()
        let fired = Counter()
        let timer = TaskTimerScheduler(sleep: gate.sleep).schedule(after: .seconds(5)) { fired.value += 1 }
        await waitUntil { gate.isSleeping }
        #expect(gate.isSleeping)
        // Same main-actor turn: the deadline passes, then the timer is cancelled.
        gate.open()
        timer.cancel()
        try? await Task.sleep(for: .milliseconds(50))
        #expect(fired.value == 0)
    }

    @Test func firesWhenItsDeadlinePasses() async {
        let gate = SleepGate()
        let fired = Counter()
        _ = TaskTimerScheduler(sleep: gate.sleep).schedule(after: .seconds(5)) { fired.value += 1 }
        await waitUntil { gate.isSleeping }
        gate.open()
        await waitUntil { fired.value > 0 }
        #expect(fired.value == 1)
    }
}
