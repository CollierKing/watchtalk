@preconcurrency import AVFAudio

// MARK: - PlayerNodeScheduling

/// The parts of `AVAudioPlayerNode` playback uses, so tests can count
/// scheduled buffers.
@MainActor
protocol PlayerNodeScheduling: AnyObject {
    func schedule(_ buffer: AVAudioPCMBuffer)
    /// Stops playback and drops every scheduled buffer.
    func stop()
    func play()
}

// MARK: - PlaybackQueue

/// Downlink playback (SPEC §5.4): wraps each frame in a buffer in the
/// downlink format, converts it to the player's format, and schedules it in
/// arrival order. The first audio of a turn is held until `preroll` worth
/// has arrived, to absorb network jitter.
@MainActor
final class PlaybackQueue {
    /// Jitter buffer at the start of a turn; SPEC §5.4 allows up to 60 ms.
    static let preroll: Duration = .milliseconds(60)

    /// 24 kHz mono `pcm_s16le`, as it arrives.
    static let wireFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: Double(WireAudioFormat.downlink.sampleRate),
        channels: AVAudioChannelCount(WireAudioFormat.downlink.channelCount),
        interleaved: true
    )!

    /// The player node's format: 24 kHz mono float. The mixer resamples to
    /// the hardware rate.
    static let playerFormat = AVAudioFormat(
        standardFormatWithSampleRate: Double(WireAudioFormat.downlink.sampleRate),
        channels: AVAudioChannelCount(WireAudioFormat.downlink.channelCount)
    )!

    private var player: any PlayerNodeScheduling
    private let converter: AVAudioConverter
    private var held: [AVAudioPCMBuffer] = []
    private var heldDuration: Duration = .zero
    private var isHoldingTurnStart = false

    init(player: any PlayerNodeScheduling) {
        self.player = player
        converter = AVAudioConverter(from: Self.wireFormat, to: Self.playerFormat)!
    }

    /// Buffers held by the jitter buffer and not yet scheduled.
    var heldBufferCount: Int { held.count }
    /// Buffers handed to the player since the call started.
    private(set) var scheduledCount = 0
    /// Frames that failed conversion to the player's format.
    private(set) var convertFailureCount = 0

    /// The engine was rebuilt: schedule on `player` from now on. Audio held
    /// for the start of a turn is kept and plays there.
    func replacePlayer(_ player: any PlayerNodeScheduling) {
        self.player = player
    }

    // MARK: - Turns

    func beginTurn() {
        isHoldingTurnStart = true
    }

    func endTurn() {
        releaseHeld()
    }

    // MARK: - Frames

    /// Schedules one valid downlink frame, or holds it at the start of a turn.
    func enqueue(_ frame: Data) {
        guard let buffer = convert(frame) else {
            convertFailureCount += 1
            return
        }
        guard isHoldingTurnStart else {
            schedule(buffer)
            return
        }
        held.append(buffer)
        heldDuration += WireAudioFormat.downlink.duration(byteCount: frame.count)
        if heldDuration >= Self.preroll {
            releaseHeld()
        }
    }

    /// `playback.clear`: stop the player (dropping everything scheduled),
    /// discard held and partially converted audio, and restart the player
    /// for the next turn (SPEC §5.4).
    func clear() {
        player.stop()
        held.removeAll()
        heldDuration = .zero
        isHoldingTurnStart = false
        converter.reset()
        player.play()
    }

    // MARK: - Helpers

    private func releaseHeld() {
        isHoldingTurnStart = false
        for buffer in held {
            schedule(buffer)
        }
        held.removeAll()
        heldDuration = .zero
    }

    private func schedule(_ buffer: AVAudioPCMBuffer) {
        scheduledCount += 1
        player.schedule(buffer)
    }

    private func convert(_ frame: Data) -> AVAudioPCMBuffer? {
        let frameCount = AVAudioFrameCount(frame.count / WireAudioFormat.bytesPerSample)
        guard frameCount > 0,
              let input = AVAudioPCMBuffer(pcmFormat: Self.wireFormat, frameCapacity: frameCount),
              let output = AVAudioPCMBuffer(pcmFormat: Self.playerFormat, frameCapacity: frameCount),
              let samples = input.int16ChannelData else {
            return nil
        }
        input.frameLength = frameCount
        frame.withUnsafeBytes { bytes in
            UnsafeMutableRawPointer(samples[0]).copyMemory(from: bytes.baseAddress!, byteCount: Int(frameCount) * WireAudioFormat.bytesPerSample)
        }
        do {
            try converter.convert(to: output, from: input)
        } catch {
            return nil
        }
        return output
    }
}
