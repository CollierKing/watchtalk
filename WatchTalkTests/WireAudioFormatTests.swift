import Testing
@testable import WatchTalk

// MARK: - Wire audio format

@Suite("Wire audio format")
struct WireAudioFormatTests {
    @Test func protocolVersionIsOne() {
        #expect(WireProtocol.version == 1)
        #expect(WireAudioFormat.encoding == "pcm_s16le")
    }

    @Test func uplinkIs16kHzMono() {
        #expect(WireAudioFormat.uplink.sampleRate == 16_000)
        #expect(WireAudioFormat.uplink.channelCount == 1)
        #expect(WireAudioFormat.uplink.byteCount(milliseconds: 20) == 640)
        #expect(WireAudioFormat.uplink.maxFrameByteCount == 3_200)
    }

    @Test func downlinkIs24kHzMono() {
        #expect(WireAudioFormat.downlink.sampleRate == 24_000)
        #expect(WireAudioFormat.downlink.channelCount == 1)
        #expect(WireAudioFormat.downlink.byteCount(milliseconds: 20) == 960)
        #expect(WireAudioFormat.downlink.byteCount(milliseconds: 40) == 1_920)
        #expect(WireAudioFormat.downlink.maxFrameByteCount == 4_800)
    }

    @Test func durationMatchesByteCount() {
        #expect(WireAudioFormat.uplink.duration(byteCount: 640) == .milliseconds(20))
        #expect(WireAudioFormat.downlink.duration(byteCount: 1_920) == .milliseconds(40))
    }

    @Test(arguments: [2, 640, 3_200])
    func acceptsValidUplinkFrames(_ byteCount: Int) {
        #expect(WireAudioFormat.uplink.isValidFrame(byteCount: byteCount))
    }

    @Test(arguments: [0, 1, 641, 3_202])
    func rejectsInvalidUplinkFrames(_ byteCount: Int) {
        #expect(!WireAudioFormat.uplink.isValidFrame(byteCount: byteCount))
    }

    @Test func downlinkAcceptsUpTo100Milliseconds() {
        #expect(WireAudioFormat.downlink.isValidFrame(byteCount: 4_800))
        #expect(!WireAudioFormat.downlink.isValidFrame(byteCount: 4_802))
    }
}
