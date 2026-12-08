// MARK: - WireProtocol

/// Constants of the WatchTalk wire protocol (SPEC §6).
enum WireProtocol {
    /// `protocol_version` carried by every control message.
    static let version = 1
}

// MARK: - WireAudioFormat

/// PCM format of the binary audio frames on the wire (SPEC §6.4): 16-bit
/// signed little-endian integer samples, mono, no header.
struct WireAudioFormat: Equatable, Sendable {
    /// `encoding` value in `session.start` and `session.ready`.
    static let encoding = "pcm_s16le"
    static let bytesPerSample = 2

    /// Largest frame either side may send, in milliseconds of audio.
    static let maxFrameMilliseconds = 100

    let sampleRate: Int
    let channelCount: Int

    /// Watch to server: microphone audio.
    static let uplink = WireAudioFormat(sampleRate: 16_000, channelCount: 1)
    /// Server to Watch: agent audio.
    static let downlink = WireAudioFormat(sampleRate: 24_000, channelCount: 1)

    // MARK: - Frame sizing

    var bytesPerSecond: Int {
        sampleRate * channelCount * Self.bytesPerSample
    }

    /// Size of a frame holding `milliseconds` of audio.
    func byteCount(milliseconds: Int) -> Int {
        bytesPerSecond * milliseconds / 1000
    }

    /// Playback length of a frame of `byteCount` bytes.
    func duration(byteCount: Int) -> Duration {
        .microseconds(Int64(byteCount) * 1_000_000 / Int64(bytesPerSecond))
    }

    var maxFrameByteCount: Int {
        byteCount(milliseconds: Self.maxFrameMilliseconds)
    }

    /// A frame is valid when it is non-empty, holds whole samples for every
    /// channel, and is no longer than `maxFrameMilliseconds`.
    func isValidFrame(byteCount: Int) -> Bool {
        byteCount > 0
            && byteCount.isMultiple(of: Self.bytesPerSample * channelCount)
            && byteCount <= maxFrameByteCount
    }
}
