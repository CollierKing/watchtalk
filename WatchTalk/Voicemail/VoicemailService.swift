import Foundation
import os

// MARK: - Voicemail

/// One voicemail the server keeps after a missed ring (SPEC §6.14), as
/// `GET /voicemails` lists it. `transcript` is shown, never logged.
struct Voicemail: Decodable, Equatable, Identifiable, Sendable {
    let id: String
    let transcript: String
    let createdAt: Date?
    let hasAudio: Bool
    /// Seconds of audio; `nil` without audio.
    let durationS: Double?

    enum CodingKeys: String, CodingKey {
        case id, transcript
        case createdAt = "created_at"
        case hasAudio = "has_audio"
        case durationS = "duration_s"
    }

    init(id: String, transcript: String, createdAt: Date? = nil, hasAudio: Bool, durationS: Double? = nil) {
        self.id = id
        self.transcript = transcript
        self.createdAt = createdAt
        self.hasAudio = hasAudio
        self.durationS = durationS
    }

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        transcript = try container.decode(String.self, forKey: .transcript)
        hasAudio = try container.decode(Bool.self, forKey: .hasAudio)
        durationS = try container.decodeIfPresent(Double.self, forKey: .durationS)
        createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt).flatMap(Self.date(from:))
    }

    /// ISO 8601, with or without fractional seconds.
    static func date(from text: String) -> Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = formatter.date(from: text) { return date }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: text)
    }
}

// MARK: - VoicemailServing

/// The server's voicemail endpoints, used between calls (SPEC §6.14).
/// Errors reuse the voice requests' cases: both are plain HTTPS requests
/// with the call's headers.
protocol VoicemailServing: Sendable {
    /// The waiting voicemails, newest first.
    func waiting(using server: ServerConfiguration) async throws(VoiceRequestError) -> [Voicemail]
    /// The voicemail's WAV.
    func audio(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data
    /// Deletes it; a voicemail that is already gone counts as deleted.
    func delete(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError)
    /// Tells the server the ring went unanswered. Best effort: the server
    /// treats an expired ring the same way.
    func reportMissed(callID: UUID, using server: ServerConfiguration) async
}

// MARK: - VoicemailService

/// Plain HTTPS data tasks, which TN3135 allows outside a call (SPEC §3
/// rule 3). Same host, token, and Access headers as the call. Logs HTTP
/// statuses and error codes only.
struct VoicemailService: VoicemailServing {
    private let session: URLSession
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Voicemail")

    init(session: URLSession = URLSession(configuration: .ephemeral)) {
        self.session = session
    }

    func waiting(using server: ServerConfiguration) async throws(VoiceRequestError) -> [Voicemail] {
        let (data, status) = try await send(Self.waitingRequest(server))
        switch status {
        case 200:
            do {
                return try JSONDecoder().decode(Waiting.self, from: data).voicemails
            } catch {
                throw .invalidResponse
            }
        // An older server keeps one voicemail, at `GET /voicemail`.
        case 404: return try await newest(using: server).map { [$0] } ?? []
        default: throw Self.error(status)
        }
    }

    private func newest(using server: ServerConfiguration) async throws(VoiceRequestError) -> Voicemail? {
        let (data, status) = try await send(Self.newestRequest(server))
        switch status {
        case 200:
            do {
                return try JSONDecoder().decode(Voicemail.self, from: data)
            } catch {
                throw .invalidResponse
            }
        case 404: return nil
        default: throw Self.error(status)
        }
    }

    private struct Waiting: Decodable {
        let voicemails: [Voicemail]
    }

    func audio(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        let (data, status) = try await send(Self.audioRequest(id, server))
        guard status == 200 else { throw Self.error(status) }
        return data
    }

    func delete(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError) {
        let (_, status) = try await send(Self.deleteRequest(id, server))
        guard status == 204 || status == 404 else { throw Self.error(status) }
    }

    func reportMissed(callID: UUID, using server: ServerConfiguration) async {
        do throws(VoiceRequestError) {
            let (_, status) = try await send(Self.missedRequest(callID, server))
            Self.logger.info("Missed call report: HTTP \(status, privacy: .public)")
        } catch {
            Self.logger.error("Missed call report failed: \(String(describing: error), privacy: .public)")
        }
    }

    // MARK: Requests

    static func waitingRequest(_ server: ServerConfiguration) -> URLRequest {
        server.httpRequest(path: ["voicemails"])
    }

    static func newestRequest(_ server: ServerConfiguration) -> URLRequest {
        server.httpRequest(path: ["voicemail"])
    }

    static func audioRequest(_ id: String, _ server: ServerConfiguration) -> URLRequest {
        server.httpRequest(path: ["voicemail", id, "audio"])
    }

    static func deleteRequest(_ id: String, _ server: ServerConfiguration) -> URLRequest {
        server.httpRequest(path: ["voicemail", id], method: "DELETE")
    }

    static func missedRequest(_ callID: UUID, _ server: ServerConfiguration) -> URLRequest {
        server.httpRequest(path: ["calls", callID.uuidString, "missed"], method: "POST")
    }

    // MARK: Transport

    private func send(_ request: URLRequest) async throws(VoiceRequestError) -> (Data, Int) {
        do {
            let (data, response) = try await session.data(for: request)
            return (data, (response as? HTTPURLResponse)?.statusCode ?? 0)
        } catch let error as URLError {
            throw .unreachable(code: error.errorCode)
        } catch {
            throw .unreachable(code: 0)
        }
    }

    private static func error(_ status: Int) -> VoiceRequestError {
        switch status {
        case 401, 403, 429: .rejected(status: status)
        case 404: .notFound
        default: .server(status: status)
        }
    }
}
