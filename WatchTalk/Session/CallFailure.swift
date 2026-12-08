// MARK: - CallFailure

/// Why a call ended as failed. `message` is the short reason the start
/// screen shows until the next Start (SPEC §4.3).
enum CallFailure: String, Equatable, Sendable {
    case notConfigured
    case microphoneDenied
    case callFailed
    case audioUnavailable
    case audioInterrupted
    case serverUnreachable
    case tokenRejected
    case agentUnavailable
    case connectionLost
    case serverError
    case incompatibleServer

    var message: String {
        switch self {
        case .notConfigured: "Server not configured"
        case .microphoneDenied: "Microphone access denied"
        case .callFailed: "Call didn't start"
        case .audioUnavailable: "Audio unavailable"
        case .audioInterrupted: "Audio interrupted"
        case .serverUnreachable: "Server unreachable"
        case .tokenRejected: "Server rejected the token"
        case .agentUnavailable: "Agent unavailable"
        case .connectionLost: "Connection lost"
        case .serverError: "Server error"
        case .incompatibleServer: "Server incompatible"
        }
    }

    /// A failure that a server check answering live (SPEC §6.15) shows is
    /// over: the route, the server and the token all work again.
    var isClearedByLiveServer: Bool {
        switch self {
        case .serverUnreachable, .tokenRejected: true
        default: false
        }
    }

    /// A failure on the Watch itself, reported to the server as
    /// `session.end` with `client_error` when the socket is open (SPEC §6.5).
    var isLocal: Bool {
        switch self {
        case .audioUnavailable, .audioInterrupted: true
        default: false
        }
    }

    // MARK: - Server error codes

    /// Failure for a fatal server `error` message (SPEC §6.5).
    init(serverErrorCode code: String) {
        switch code {
        case "provider_unavailable", "provider_error":
            self = .agentUnavailable
        case "session_not_started", "unsupported_protocol_version", "unsupported_audio_format":
            self = .incompatibleServer
        default:
            self = .serverError
        }
    }

    /// Failure for a socket that failed before the upgrade completed
    /// (SPEC §7): 401 or 403 means a token was rejected, by the server or by
    /// Cloudflare Access; 429 means too many failed token checks.
    init(upgradeStatusCode statusCode: Int?) {
        switch statusCode {
        case 401, 403, 429: self = .tokenRejected
        default: self = .serverUnreachable
        }
    }
}
