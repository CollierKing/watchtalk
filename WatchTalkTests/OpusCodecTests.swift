import Foundation
import Testing
@testable import WatchTalk

// MARK: - Helpers

/// A 440 Hz tone as PCM16 mono.
private func tone(sampleRate: Int, samples: Int, offset: Int = 0) -> Data {
    var data = Data(capacity: samples * 2)
    for i in 0..<samples {
        let value = Int16(8_000 * sin(2 * Double.pi * 440 * Double(i + offset) / Double(sampleRate)))
        withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
    }
    return data
}

private func rms(_ pcm: Data) -> Double {
    let samples = pcm.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
    guard !samples.isEmpty else { return 0 }
    return (samples.reduce(0.0) { $0 + Double($1) * Double($1) } / Double(samples.count)).squareRoot()
}

// MARK: - Opus

@Suite("Opus codec (SPEC 5.6)")
struct OpusCodecTests {
    @Test func encodes20MillisecondUplinkFramesSmallerThanPCM() throws {
        let encoder = try #require(OpusEncoder(sampleRate: 16_000, bitRate: 24_000))
        var sizes: [Int] = []
        for n in 0..<50 {
            let packet = try #require(encoder.encode(tone(sampleRate: 16_000, samples: 320, offset: n * 320)))
            sizes.append(packet.count)
        }
        // 640 bytes of PCM per 20 ms; 24 kbit/s Opus is about 60 bytes.
        #expect(sizes.allSatisfy { $0 > 0 && $0 < 200 })
    }

    @Test func rejectsFramesOfTheWrongLength() throws {
        let encoder = try #require(OpusEncoder(sampleRate: 16_000, bitRate: 24_000))
        #expect(encoder.encode(Data(count: 638)) == nil)
    }

    @Test func roundTripAt24kHzKeepsTheSignal() throws {
        let encoder = try #require(OpusEncoder(sampleRate: 24_000, bitRate: 32_000))
        let decoder = try #require(OpusDecoder(sampleRate: 24_000))
        var decoded = Data()
        for n in 0..<25 {
            let packet = try #require(encoder.encode(tone(sampleRate: 24_000, samples: 480, offset: n * 480)))
            decoded.append(try #require(decoder.decode(packet)))
        }
        // The decoder holds back its look-ahead (a few ms) at the start.
        #expect(decoded.count > 24 * 480 * 2 && decoded.count <= 25 * 480 * 2)
        // Past the codec's start-up delay, the tone's level survives.
        let original = rms(tone(sampleRate: 24_000, samples: 480))
        #expect(abs(rms(decoded.suffix(4_800)) - original) / original < 0.3)
    }

    @Test func garbageDoesNotDecode() throws {
        let decoder = try #require(OpusDecoder(sampleRate: 24_000))
        #expect(decoder.decode(Data()) == nil)
    }
}

// MARK: - Interoperability with the server's libopus

private final class BundleToken {}

/// Length-prefixed packets: a little-endian UInt16 size before each.
private func packets(in data: Data) -> [Data] {
    var result: [Data] = []
    var index = data.startIndex
    while index + 2 <= data.endIndex {
        let size = Int(data[index]) | Int(data[index + 1]) << 8
        index += 2
        guard index + size <= data.endIndex else { break }
        result.append(data[index..<index + size])
        index += size
    }
    return result
}

@Suite("Opus interoperability (SPEC 5.6)")
struct OpusInteropTests {
    /// One second of a 440 Hz tone at 24 kHz, encoded by the server's
    /// libopus (`server/watchtalk_server/codec.py`).
    @Test func decodesTheServersPackets() throws {
        let url = try #require(Bundle(for: BundleToken.self).url(forResource: "opus-24k-tone-libopus", withExtension: "bin"))
        let packets = packets(in: try Data(contentsOf: url))
        #expect(packets.count == 50)
        let decoder = try #require(OpusDecoder(sampleRate: 24_000))
        var decoded = Data()
        for packet in packets {
            decoded.append(try #require(decoder.decode(packet)))
        }
        #expect(decoded.count > 48_000 - 2 * 24 * 7 && decoded.count <= 48_000)
        let original = rms(tone(sampleRate: 24_000, samples: 480))
        #expect(abs(rms(decoded.suffix(9_600)) - original) / original < 0.3)
    }

    /// Writes the Watch's uplink encoding of the same kind of tone for the
    /// server's interoperability test, when `OPUS_FIXTURE_DIR` is set.
    @Test func writesTheWatchsPacketsForTheServer() throws {
        guard let directory = ProcessInfo.processInfo.environment["OPUS_FIXTURE_DIR"] else { return }
        let encoder = try #require(OpusEncoder(sampleRate: 16_000, bitRate: 24_000))
        var file = Data()
        for n in 0..<50 {
            let packet = try #require(encoder.encode(tone(sampleRate: 16_000, samples: 320, offset: n * 320)))
            file.append(contentsOf: [UInt8(packet.count & 0xFF), UInt8(packet.count >> 8)])
            file.append(packet)
        }
        try file.write(to: URL(fileURLWithPath: directory).appendingPathComponent("opus-16k-tone-apple.bin"))
    }
}
