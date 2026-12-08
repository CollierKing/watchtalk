import Foundation

// MARK: - VoiceList

/// `GET /voices` (SPEC §6.12): the offered voices, the server's default,
/// and whether it can send samples.
struct VoiceList: Decodable, Equatable, Sendable {
    let voices: [VoiceOption]
    let voice: String?
    let samples: Bool

    /// As a `session.ready` would report it; `nil` without a usable list.
    var catalog: VoiceCatalog? {
        guard !voices.isEmpty else { return nil }
        return VoiceCatalog(voices: voices, current: voice ?? voices[0].id)
    }
}

// MARK: - VoiceServing

enum VoiceRequestError: Error, Equatable {
    /// 401, 403, or 429: the token or the Access values were refused.
    case rejected(status: Int)
    /// 404: no sample for this voice.
    case notFound
    /// Any other HTTP status.
    case server(status: Int)
    /// No response; `code` is the `URLError` code.
    case unreachable(code: Int)
    /// A response that is not a voice list.
    case invalidResponse
}

/// The server's voice endpoints, used between calls (SPEC §6.12).
protocol VoiceServing: Sendable {
    func voices(using server: ServerConfiguration) async throws(VoiceRequestError) -> VoiceList
    /// A short WAV of the agent speaking in the voice.
    func sample(_ voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data
}

// MARK: - VoiceService

/// Plain HTTPS data tasks, which TN3135 allows outside a call (SPEC §3
/// rule 3). Same host, token, and Access headers as the call's upgrade
/// request; nothing is logged.
struct VoiceService: VoiceServing {
    private let session: URLSession

    init(session: URLSession = URLSession(configuration: .ephemeral)) {
        self.session = session
    }

    func voices(using server: ServerConfiguration) async throws(VoiceRequestError) -> VoiceList {
        let data = try await get(server.httpRequest(path: ["voices"]))
        do {
            return try JSONDecoder().decode(VoiceList.self, from: data)
        } catch {
            throw .invalidResponse
        }
    }

    func sample(_ voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        try await get(server.httpRequest(path: ["voices", voiceID, "sample"]))
    }

    private func get(_ request: URLRequest) async throws(VoiceRequestError) -> Data {
        let (data, response) = try await fetch(request)
        switch response.statusCode {
        case 200: return data
        case let status: throw Self.error(status: status)
        }
    }

    private func fetch(_ request: URLRequest) async throws(VoiceRequestError) -> (Data, HTTPURLResponse) {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch let error as URLError {
            throw .unreachable(code: error.errorCode)
        } catch {
            throw .unreachable(code: 0)
        }
        guard let response = response as? HTTPURLResponse else { throw .server(status: 0) }
        return (data, response)
    }

    private static func error(status: Int) -> VoiceRequestError {
        switch status {
        case 401, 403, 429: .rejected(status: status)
        case 404: .notFound
        default: .server(status: status)
        }
    }
}

// MARK: - AcknowledgmentServing

extension VoiceService: AcknowledgmentServing {
    func acknowledgment(_ voiceID: String, etag: String?, using server: ServerConfiguration) async throws(VoiceRequestError) -> AcknowledgmentDownload {
        var request = server.httpRequest(path: ["voices", voiceID, "acknowledgment"])
        request.cachePolicy = .reloadIgnoringLocalCacheData
        if let etag {
            request.setValue(etag, forHTTPHeaderField: "If-None-Match")
        }
        let (data, response) = try await fetch(request)
        switch response.statusCode {
        case 200:
            guard let tag = response.value(forHTTPHeaderField: "ETag") else { throw .invalidResponse }
            return .clip(wav: data, etag: tag)
        case 304:
            return .unchanged
        case let status:
            throw Self.error(status: status)
        }
    }
}

// MARK: - OpeningServing

extension VoiceService: OpeningServing {
    func opening(_ source: OpeningSource, voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> OpeningDownload {
        let (data, response) = try await fetch(Self.openingRequest(source, voiceID: voiceID, server))
        switch response.statusCode {
        case 200: return .clip(wav: data)
        case 202: return .preparing
        case let status: throw Self.error(status: status)
        }
    }

    /// `GET /voices/{id}/opening?call_id=…` for a ring, `?voicemail_id=…` for a call back.
    static func openingRequest(_ source: OpeningSource, voiceID: String, _ server: ServerConfiguration) -> URLRequest {
        var request = server.httpRequest(path: ["voices", voiceID, "opening"])
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let item = switch source {
        case let .ring(callID): URLQueryItem(name: "call_id", value: callID.uuidString)
        case let .voicemail(id): URLQueryItem(name: "voicemail_id", value: id)
        }
        if let url = request.url, var components = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            components.queryItems = [item]
            request.url = components.url ?? url
        }
        return request
    }
}
