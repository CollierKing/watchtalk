import Foundation

// MARK: - Size limits

extension WireProtocol {
    /// Largest text message either side may send (SPEC §6.3).
    static let maxTextByteCount = 16_384

    /// WebSocket close codes the Watch sends (SPEC §6.10).
    enum CloseCode {
        static let normal = 1000
        static let messageTooBig = 1009
    }
}

// MARK: - AudioFormatDescriptor

/// One direction's audio format as it appears in `session.start` and
/// `session.ready` (SPEC §6.5).
struct AudioFormatDescriptor: Codable, Equatable, Sendable {
    let encoding: String
    let sampleRate: Int
    let channels: Int
    /// Opus only: milliseconds of audio per packet (SPEC §5.6).
    let frameDurationMs: Int?

    init(_ format: WireAudioFormat) {
        encoding = WireAudioFormat.encoding
        sampleRate = format.sampleRate
        channels = format.channelCount
        frameDurationMs = nil
    }

    /// 20 ms Opus packets of `format`'s rate and channels (SPEC §5.6).
    static func opus(_ format: WireAudioFormat) -> AudioFormatDescriptor {
        AudioFormatDescriptor(encoding: WireCodec.opus, sampleRate: format.sampleRate, channels: format.channelCount, frameDurationMs: 20)
    }

    private init(encoding: String, sampleRate: Int, channels: Int, frameDurationMs: Int?) {
        self.encoding = encoding
        self.sampleRate = sampleRate
        self.channels = channels
        self.frameDurationMs = frameDurationMs
    }
}

// MARK: - WireCodec

/// Names in `options.audio_codecs` (SPEC §5.6).
enum WireCodec {
    static let opus = "opus"
}

// MARK: - AudioFormats

/// The `audio` object: both directions' formats.
struct AudioFormats: Codable, Equatable, Sendable {
    let uplink: AudioFormatDescriptor
    let downlink: AudioFormatDescriptor

    /// PCM (SPEC §5.3, §5.4): what `session.start` always requests, and
    /// what the server uses unless it picks an offered codec.
    static let version1 = AudioFormats(
        uplink: AudioFormatDescriptor(.uplink),
        downlink: AudioFormatDescriptor(.downlink)
    )

    /// Opus both ways, when offered and picked (SPEC §5.6).
    static let opus = AudioFormats(
        uplink: .opus(.uplink),
        downlink: .opus(.downlink)
    )
}

// MARK: - ClientInfo

/// Informational `client` object of `session.start`. Carries no user
/// identity.
struct ClientInfo: Codable, Equatable, Sendable {
    let app: String
    let appVersion: String
    let platform: String
    let osVersion: String
    let deviceModel: String
}

// MARK: - ResumeInfo

/// What the Watch needs to resume a session on a new connection (SPEC
/// §6.11): the session's ID and the latest `resume_token` from
/// `session.ready`. Encoded as the `resume` object of `session.start`.
struct ResumeInfo: Codable, Equatable, Sendable {
    let sessionId: String
    let token: String
}

// MARK: - Voices

/// One voice the server offers (SPEC §6.5): an opaque `id` sent back in
/// `session.start` and `voice.set`, and a display `name`.
struct VoiceOption: Codable, Equatable, Hashable, Identifiable, Sendable {
    let id: String
    let name: String
}

/// The voice fields of `session.ready`: what the server offers and the
/// voice in use (SPEC §6.5). The Watch never sends `voice.set`: during a
/// call the system call screen covers the app.
struct VoiceCatalog: Codable, Equatable, Sendable {
    let voices: [VoiceOption]
    let current: String
}

// MARK: - ClientMessage

/// Control messages the Watch sends (SPEC §6.5, client -> server).
enum ClientMessage: Equatable, Sendable {
    /// `resume` is set when reconnecting within a call (SPEC §6.11).
    /// `audioCodecs` offers codecs besides PCM, best first (SPEC §5.6).
    /// `voice` is an id from an earlier `session.ready` (SPEC §6.5).
    /// `callID` names the VoIP push an answered call came from (SPEC §6.13).
    /// `voicemailID` names the voicemail a call back continues (SPEC §6.14).
    case sessionStart(client: ClientInfo, transcripts: Bool, resume: ResumeInfo? = nil, audioCodecs: [String] = [], voice: String? = nil, callID: String? = nil, voicemailID: String? = nil, acknowledged: Bool = false, openingPlayed: Bool = false)
    /// `stats` are the call's content-free counters (SPEC §6.5, §8.4).
    case sessionEnd(reason: SessionEndReason, stats: CallStats? = nil)

    /// `reason` of the Watch's `session.end`.
    enum SessionEndReason: String, Sendable {
        case userHangup = "user_hangup"
        case clientError = "client_error"
    }

    // MARK: - Encoding

    /// The message as one JSON text frame.
    func encoded() -> String {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data: Data
        do {
            switch self {
            case let .sessionStart(client, transcripts, resume, audioCodecs, voice, callID, voicemailID, acknowledged, openingPlayed):
                data = try encoder.encode(SessionStartBody(
                    type: "session.start",
                    protocolVersion: WireProtocol.version,
                    audio: .version1,
                    client: client,
                    options: .init(transcripts: transcripts, audioCodecs: audioCodecs.isEmpty ? nil : audioCodecs, voice: voice, callId: callID, voicemailId: voicemailID, acknowledged: acknowledged ? true : nil, openingPlayed: openingPlayed ? true : nil),
                    resume: resume
                ))
            case let .sessionEnd(reason, stats):
                data = try encoder.encode(SessionEndBody(
                    type: "session.end",
                    protocolVersion: WireProtocol.version,
                    reason: reason.rawValue,
                    stats: stats
                ))
            }
        } catch {
            // Only plain strings, numbers, and booleans are encoded.
            preconditionFailure("Client message encoding cannot fail: \(error)")
        }
        return String(decoding: data, as: UTF8.self)
    }

    private struct SessionStartBody: Encodable {
        struct Options: Encodable {
            let transcripts: Bool
            /// Omitted when `nil`.
            let audioCodecs: [String]?
            /// Omitted when `nil`.
            let voice: String?
            /// `call_id`; omitted when `nil`.
            let callId: String?
            /// `voicemail_id`; omitted when `nil`.
            let voicemailId: String?
            /// `true` when the Watch played its kept acknowledgment; else omitted.
            let acknowledged: Bool?
            /// `opening_played`: `true` when the Watch played the server's prepared first line; else omitted.
            let openingPlayed: Bool?
        }
        let type: String
        let protocolVersion: Int
        let audio: AudioFormats
        let client: ClientInfo
        let options: Options
        /// Omitted when `nil`.
        let resume: ResumeInfo?
    }

    private struct SessionEndBody: Encodable {
        let type: String
        let protocolVersion: Int
        let reason: String
        let stats: CallStats?
    }
}

// MARK: - ServerMessage

/// Control messages the server sends (SPEC §6.5, server -> client).
enum ServerMessage: Equatable, Sendable {
    /// `resumeToken` is `nil` from a server that cannot resume sessions;
    /// `resumed` says whether this `session.ready` continues the session
    /// named in `session.start.resume` (SPEC §6.11). `voices` is `nil`
    /// when the server offers no voice choice (SPEC §6.5).
    case sessionReady(sessionID: String, audio: AudioFormats, transcripts: Bool, resumeToken: String? = nil, resumed: Bool = false, voices: VoiceCatalog? = nil)
    case agentSpeakingStarted
    case agentSpeakingStopped(reason: String)
    case playbackClear
    case transcript(role: String, text: String, isFinal: Bool)
    case sessionEnd(reason: SessionEndReason)
    case error(code: String, message: String, fatal: Bool)
    /// A message type this client does not know; ignored (SPEC §6.9).
    case unknown(type: String)

    /// `reason` of the server's `session.end`.
    enum SessionEndReason: Equatable, Sendable {
        case clientRequested
        case agentEnded
        case maxDuration
        case serverShutdown
        case error
        /// A reason added after version 1; treated as a normal remote end.
        case other(String)

        init(rawValue: String) {
            switch rawValue {
            case "client_requested": self = .clientRequested
            case "agent_ended": self = .agentEnded
            case "max_duration": self = .maxDuration
            case "server_shutdown": self = .serverShutdown
            case "error": self = .error
            default: self = .other(rawValue)
            }
        }
    }

    // MARK: - Decoding errors

    enum DecodingError: Error, Equatable {
        /// Over `WireProtocol.maxTextByteCount`; the receiver closes with 1009.
        case tooLarge(byteCount: Int)
        /// Not a JSON object, or missing `type` or `protocol_version`.
        case invalidEnvelope
        /// `protocol_version` differs from the session's; the Watch ignores it.
        case versionMismatch(Int)
        /// A known `type` with missing or mistyped fields.
        case invalidFields(type: String)
    }

    // MARK: - Decoding

    /// Decodes one text frame. Unknown fields are ignored and unknown types
    /// become `.unknown` (SPEC §6.9).
    static func decode(_ text: String) throws(DecodingError) -> ServerMessage {
        let data = Data(text.utf8)
        guard data.count <= WireProtocol.maxTextByteCount else {
            throw .tooLarge(byteCount: data.count)
        }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase

        guard let envelope = try? decoder.decode(Envelope.self, from: data) else {
            throw .invalidEnvelope
        }
        guard envelope.protocolVersion == WireProtocol.version else {
            throw .versionMismatch(envelope.protocolVersion)
        }

        func body<Body: Decodable>(_ type: Body.Type) throws(DecodingError) -> Body {
            do {
                return try decoder.decode(Body.self, from: data)
            } catch {
                throw .invalidFields(type: envelope.type)
            }
        }

        switch envelope.type {
        case "session.ready":
            let ready = try body(SessionReadyBody.self)
            return .sessionReady(
                sessionID: ready.sessionId,
                audio: ready.audio,
                transcripts: ready.transcripts ?? false,
                resumeToken: ready.resumeToken,
                resumed: ready.resumed ?? false,
                voices: ready.voiceCatalog
            )
        case "agent.speaking.started":
            return .agentSpeakingStarted
        case "agent.speaking.stopped":
            return .agentSpeakingStopped(reason: try body(ReasonBody.self).reason)
        case "playback.clear":
            return .playbackClear
        case "transcript":
            let transcript = try body(TranscriptBody.self)
            return .transcript(role: transcript.role, text: transcript.text, isFinal: transcript.final)
        case "session.end":
            return .sessionEnd(reason: SessionEndReason(rawValue: try body(ReasonBody.self).reason))
        case "error":
            let error = try body(ErrorBody.self)
            return .error(code: error.code, message: error.message, fatal: error.fatal)
        default:
            return .unknown(type: envelope.type)
        }
    }

    private struct Envelope: Decodable {
        let type: String
        let protocolVersion: Int
    }

    private struct SessionReadyBody: Decodable {
        let sessionId: String
        let audio: AudioFormats
        let transcripts: Bool?
        let resumeToken: String?
        let resumed: Bool?
        let voices: [VoiceOption]?
        let voice: String?

        /// Only a non-empty list with the voice in use counts as a choice.
        var voiceCatalog: VoiceCatalog? {
            guard let voices, !voices.isEmpty, let voice else { return nil }
            return VoiceCatalog(voices: voices, current: voice)
        }
    }

    private struct ReasonBody: Decodable {
        let reason: String
    }

    private struct TranscriptBody: Decodable {
        let role: String
        let text: String
        let final: Bool
    }

    private struct ErrorBody: Decodable {
        let code: String
        let message: String
        let fatal: Bool
    }
}
