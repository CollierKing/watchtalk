import AVFAudio
import Foundation
import Testing
@testable import WatchTalk

// MARK: - FakePlayer

@MainActor
private final class FakePlayer: PlayerNodeScheduling {
    var scheduled: [AVAudioPCMBuffer] = []
    var stopCount = 0
    var playCount = 0

    func schedule(_ buffer: AVAudioPCMBuffer) { scheduled.append(buffer) }

    func stop() {
        stopCount += 1
        // Like AVAudioPlayerNode.stop(): every scheduled buffer is dropped.
        scheduled.removeAll()
    }

    func play() { playCount += 1 }
}

/// 20 ms of 24 kHz audio with every sample set to `value`.
private func frame(_ value: Int16 = 0, milliseconds: Int = 20) -> Data {
    let count = WireAudioFormat.downlink.byteCount(milliseconds: milliseconds) / 2
    return Array(repeating: value.littleEndian, count: count).withUnsafeBytes { Data($0) }
}

// MARK: - Playback

@MainActor
@Suite("Downlink playback (SPEC 5.4, 6.8)")
struct PlaybackQueueTests {
    @Test func convertsFramesToThePlayerFormat() throws {
        let player = FakePlayer()
        let queue = PlaybackQueue(player: player)
        queue.enqueue(frame(16_384))
        let buffer = try #require(player.scheduled.first)
        #expect(buffer.format == PlaybackQueue.playerFormat)
        #expect(buffer.format.sampleRate == 24_000)
        #expect(buffer.frameLength == 480)
        let first = try #require(buffer.floatChannelData)[0][0]
        #expect(abs(first - 0.5) < 0.001)
    }

    @Test func holdsTheStartOfATurnFor60Milliseconds() {
        let player = FakePlayer()
        let queue = PlaybackQueue(player: player)
        queue.beginTurn()
        queue.enqueue(frame())
        queue.enqueue(frame())
        #expect(player.scheduled.isEmpty)
        #expect(queue.heldBufferCount == 2)
        queue.enqueue(frame())
        #expect(player.scheduled.count == 3)
        #expect(queue.heldBufferCount == 0)
        // The rest of the turn plays as it arrives.
        queue.enqueue(frame())
        #expect(player.scheduled.count == 4)
    }

    @Test func endOfTurnReleasesHeldAudio() {
        let player = FakePlayer()
        let queue = PlaybackQueue(player: player)
        queue.beginTurn()
        queue.enqueue(frame())
        queue.endTurn()
        #expect(player.scheduled.count == 1)
        #expect(queue.heldBufferCount == 0)
    }

    @Test func clearDropsScheduledAndHeldAudioAtOnce() {
        let player = FakePlayer()
        let queue = PlaybackQueue(player: player)
        queue.beginTurn()
        for _ in 0..<4 { queue.enqueue(frame()) }
        #expect(player.scheduled.count == 4)

        queue.beginTurn()
        queue.enqueue(frame())
        #expect(queue.heldBufferCount == 1)

        queue.clear()
        #expect(player.stopCount == 1)
        #expect(player.scheduled.isEmpty)
        #expect(queue.heldBufferCount == 0)
        // The player restarts so the next turn can be scheduled.
        #expect(player.playCount == 1)

        queue.beginTurn()
        for _ in 0..<3 { queue.enqueue(frame()) }
        #expect(player.scheduled.count == 3)
    }

    @Test func aReplacedPlayerGetsTheRestOfTheTurn() {
        let old = FakePlayer()
        let queue = PlaybackQueue(player: old)
        queue.enqueue(frame())
        let new = FakePlayer()
        queue.replacePlayer(new)
        queue.enqueue(frame())
        #expect(old.scheduled.count == 1)
        #expect(new.scheduled.count == 1)
        #expect(queue.scheduledCount == 2)
    }
}

// MARK: - Stall check

/// The check's answer at each once-a-second sample of (scheduled, played).
private func stalls(_ samples: [(Int, Int)]) -> [Bool] {
    var check = PlaybackStallCheck()
    return samples.map { check.isStalled(scheduled: $0.0, played: $0.1) }
}

@Suite("Playback stall check")
struct PlaybackStallCheckTests {
    @Test func audioThatKeepsPlayingIsNotAStall() {
        #expect(stalls([(50, 10), (100, 60), (100, 100), (100, 100)]) == [false, false, false, false])
    }

    @Test func waitingAudioThatNeverPlaysIsAStall() {
        #expect(stalls([(50, 0), (100, 0)]) == [false, true])
    }

    @Test func nothingScheduledIsNotAStall() {
        #expect(stalls([(0, 0), (0, 0)]) == [false, false])
    }
}
