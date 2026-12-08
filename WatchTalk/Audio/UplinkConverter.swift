@preconcurrency import AVFAudio

// MARK: - UplinkFramer

/// Accumulates uplink PCM bytes and cuts them into whole 20 ms frames
/// (SPEC §5.3). A partial frame stays buffered until more audio arrives and
/// is discarded with the framer.
struct UplinkFramer {
    static let frameByteCount = WireAudioFormat.uplink.byteCount(milliseconds: 20)

    private var pending = Data()

    /// Appends `bytes` and returns every complete frame, oldest first.
    mutating func append(_ bytes: Data) -> [Data] {
        pending.append(bytes)
        var frames: [Data] = []
        while pending.count >= Self.frameByteCount {
            frames.append(Data(pending.prefix(Self.frameByteCount)))
            pending.removeFirst(Self.frameByteCount)
        }
        return frames
    }

    var pendingByteCount: Int { pending.count }
}

// MARK: - UplinkConverter

/// Converts microphone tap buffers to the uplink wire format (16 kHz mono
/// `pcm_s16le`) with `AVAudioConverter`, and frames the result.
final class UplinkConverter {
    static let outputFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: Double(WireAudioFormat.uplink.sampleRate),
        channels: AVAudioChannelCount(WireAudioFormat.uplink.channelCount),
        interleaved: true
    )!

    enum ConverterError: Error {
        case unsupportedInputFormat
    }

    private let inputFormat: AVAudioFormat
    private let converter: AVAudioConverter
    private var framer = UplinkFramer()

    init(inputFormat: AVAudioFormat) throws(ConverterError) {
        guard let converter = AVAudioConverter(from: inputFormat, to: Self.outputFormat) else {
            throw .unsupportedInputFormat
        }
        converter.downmix = true
        self.inputFormat = inputFormat
        self.converter = converter
    }

    // MARK: - Conversion

    /// Converts one input buffer and returns the complete frames it
    /// finished, each exactly 640 bytes.
    func frames(from buffer: AVAudioPCMBuffer) -> [Data] {
        framer.append(convert(buffer))
    }

    /// Converts one input buffer to little-endian 16-bit samples. The
    /// converter keeps its resampling state between buffers.
    func convert(_ buffer: AVAudioPCMBuffer) -> Data {
        guard buffer.frameLength > 0 else { return Data() }
        let ratio = Self.outputFormat.sampleRate / inputFormat.sampleRate
        let capacity = AVAudioFrameCount((Double(buffer.frameLength) * ratio).rounded(.up)) + 32
        guard let output = AVAudioPCMBuffer(pcmFormat: Self.outputFormat, frameCapacity: capacity) else {
            return Data()
        }

        let input = InputState(buffer: buffer)
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, outStatus in
            if let buffer = input.take() {
                outStatus.pointee = .haveData
                return buffer
            }
            outStatus.pointee = .noDataNow
            return nil
        }
        guard status != .error, let samples = output.int16ChannelData else { return Data() }
        return Data(bytes: samples[0], count: Int(output.frameLength) * WireAudioFormat.bytesPerSample)
    }

    /// Hands the input buffer to the converter once per `convert` call.
    private final class InputState: @unchecked Sendable {
        private var buffer: AVAudioPCMBuffer?

        init(buffer: AVAudioPCMBuffer) {
            self.buffer = buffer
        }

        func take() -> AVAudioPCMBuffer? {
            defer { buffer = nil }
            return buffer
        }
    }
}
