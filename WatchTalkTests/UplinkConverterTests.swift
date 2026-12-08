import AVFAudio
import Foundation
import Testing
@testable import WatchTalk

// MARK: - Helpers

/// A float sine buffer like the input node's tap delivers.
private func sineBuffer(sampleRate: Double, channels: AVAudioChannelCount = 1, frames: AVAudioFrameCount) throws -> AVAudioPCMBuffer {
    let format = try #require(AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: channels))
    let buffer = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames))
    buffer.frameLength = frames
    let data = try #require(buffer.floatChannelData)
    for channel in 0..<Int(channels) {
        for frame in 0..<Int(frames) {
            data[channel][frame] = 0.5 * Float(sin(2 * Double.pi * 440 * Double(frame) / sampleRate))
        }
    }
    return buffer
}

private func samples(_ data: Data) -> [Int16] {
    data.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }.map(Int16.init(littleEndian:))
}

// MARK: - Framing

@Suite("Uplink framing (SPEC 5.3)")
struct UplinkFramerTests {
    @Test func cutsWhole640ByteFrames() {
        var framer = UplinkFramer()
        #expect(framer.append(Data(count: 600)).isEmpty)
        let frames = framer.append(Data(count: 1_000))
        #expect(frames.map(\.count) == [640, 640])
        #expect(framer.pendingByteCount == 320)
    }

    @Test func keepsByteOrderAcrossFrames() {
        var framer = UplinkFramer()
        let bytes = Data((0..<1_280).map { UInt8(truncatingIfNeeded: $0) })
        let frames = framer.append(bytes)
        #expect(frames.count == 2)
        #expect(frames[0] + frames[1] == bytes)
    }
}

// MARK: - Conversion

@Suite("Uplink conversion (SPEC 5.3)")
struct UplinkConverterTests {
    @Test func outputFormatIs16kHzMonoInt16() {
        let format = UplinkConverter.outputFormat
        #expect(format.sampleRate == 16_000)
        #expect(format.channelCount == 1)
        #expect(format.commonFormat == .pcmFormatInt16)
    }

    @Test(arguments: [48_000.0, 44_100.0, 16_000.0])
    func resamplesToWireRate(inputRate: Double) throws {
        let converter = try UplinkConverter(inputFormat: AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: 1)!)
        // One second of input in 10 ms tap buffers.
        let chunk = AVAudioFrameCount(inputRate / 100)
        var bytes = Data()
        var frames: [Data] = []
        for _ in 0..<100 {
            let buffer = try sineBuffer(sampleRate: inputRate, frames: chunk)
            let converted = converter.convert(buffer)
            #expect(converted.count.isMultiple(of: 2))
            bytes.append(converted)
        }
        // Allow for resampler latency held inside the converter.
        #expect(abs(bytes.count - 32_000) <= 128)

        let reframer = try UplinkConverter(inputFormat: AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: 1)!)
        for _ in 0..<100 {
            frames += reframer.frames(from: try sineBuffer(sampleRate: inputRate, frames: chunk))
        }
        #expect(frames.count >= 49)
        #expect(frames.allSatisfy { $0.count == 640 })
        #expect(frames.allSatisfy { WireAudioFormat.uplink.isValidFrame(byteCount: $0.count) })
    }

    @Test func keepsTheSignal() throws {
        let converter = try UplinkConverter(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!)
        let values = samples(converter.convert(try sineBuffer(sampleRate: 48_000, frames: 4_800)))
        let peak = values.map { abs(Int($0)) }.max() ?? 0
        // 0.5 full scale is about 16 384.
        #expect(peak > 12_000 && peak < 20_000)
    }

    @Test func downmixesStereoInput() throws {
        let converter = try UplinkConverter(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!)
        var values: [Int16] = []
        for _ in 0..<5 {
            values += samples(converter.convert(try sineBuffer(sampleRate: 48_000, channels: 2, frames: 4_800)))
        }
        // 500 ms in, about 8 000 mono samples out, less resampler latency.
        #expect(abs(values.count - 8_000) <= 320)
        #expect((values.map { abs(Int($0)) }.max() ?? 0) > 8_000)
    }
}
