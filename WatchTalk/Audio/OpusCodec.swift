@preconcurrency import AVFoundation

// MARK: - OpusEncoder

/// Encodes 20 ms PCM16 mono frames into one Opus packet each with
/// `AVAudioConverter` (SPEC §5.6). Not thread-safe; one per call.
final class OpusEncoder {
    let sampleRate: Int
    private let pcmFormat: AVAudioFormat
    private let opusFormat: AVAudioFormat
    private let converter: AVAudioConverter

    /// PCM samples per packet: 20 ms.
    var samplesPerPacket: Int { sampleRate / 50 }

    init?(sampleRate: Int, bitRate: Int) {
        guard let pcm = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(sampleRate), channels: 1, interleaved: true),
              let opus = AVAudioFormat(settings: [
                  AVFormatIDKey: kAudioFormatOpus,
                  AVSampleRateKey: Double(sampleRate),
                  AVNumberOfChannelsKey: 1,
              ]),
              let converter = AVAudioConverter(from: pcm, to: opus)
        else { return nil }
        converter.bitRate = bitRate
        self.sampleRate = sampleRate
        pcmFormat = pcm
        opusFormat = opus
        self.converter = converter
    }

    /// One packet for exactly `samplesPerPacket` samples of PCM16, or `nil`.
    func encode(_ pcm: Data) -> Data? {
        let frames = pcm.count / 2
        guard frames == samplesPerPacket,
              let input = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: AVAudioFrameCount(frames))
        else { return nil }
        input.frameLength = AVAudioFrameCount(frames)
        pcm.withUnsafeBytes { raw in
            input.int16ChannelData![0].update(from: raw.bindMemory(to: Int16.self).baseAddress!, count: frames)
        }
        let output = AVAudioCompressedBuffer(
            format: opusFormat, packetCapacity: 1, maximumPacketSize: max(converter.maximumOutputPacketSize, 1500)
        )
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, inputStatus in
            if supplied {
                inputStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            inputStatus.pointee = .haveData
            return input
        }
        guard status != .error, output.packetCount == 1, output.byteLength > 0 else { return nil }
        return Data(bytes: output.data, count: Int(output.byteLength))
    }
}

// MARK: - OpusDecoder

/// Decodes one Opus packet into PCM16 mono at `sampleRate` (SPEC §5.6).
/// Not thread-safe; one per call. `reset()` after `playback.clear`.
final class OpusDecoder {
    let sampleRate: Int
    private let pcmFormat: AVAudioFormat
    private let opusFormat: AVAudioFormat
    private let converter: AVAudioConverter

    init?(sampleRate: Int) {
        guard let pcm = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(sampleRate), channels: 1, interleaved: true),
              let opus = AVAudioFormat(settings: [
                  AVFormatIDKey: kAudioFormatOpus,
                  AVSampleRateKey: Double(sampleRate),
                  AVNumberOfChannelsKey: 1,
              ]),
              let converter = AVAudioConverter(from: opus, to: pcm)
        else { return nil }
        self.sampleRate = sampleRate
        pcmFormat = pcm
        opusFormat = opus
        self.converter = converter
    }

    /// PCM16 for one packet, or `nil` if it does not decode.
    func decode(_ packet: Data) -> Data? {
        guard !packet.isEmpty else { return nil }
        let input = AVAudioCompressedBuffer(format: opusFormat, packetCapacity: 1, maximumPacketSize: packet.count)
        packet.withUnsafeBytes { raw in
            input.data.copyMemory(from: raw.baseAddress!, byteCount: packet.count)
        }
        input.byteLength = UInt32(packet.count)
        input.packetCount = 1
        input.packetDescriptions![0] = AudioStreamPacketDescription(
            mStartOffset: 0, mVariableFramesInPacket: 0, mDataByteSize: UInt32(packet.count)
        )
        // Opus packets hold at most 120 ms.
        guard let output = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: AVAudioFrameCount(sampleRate * 12 / 100)) else {
            return nil
        }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, inputStatus in
            if supplied {
                inputStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            inputStatus.pointee = .haveData
            return input
        }
        guard status != .error, output.frameLength > 0 else { return nil }
        return Data(bytes: output.int16ChannelData![0], count: Int(output.frameLength) * 2)
    }

    func reset() {
        converter.reset()
    }
}
