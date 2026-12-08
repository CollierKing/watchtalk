import Foundation

// MARK: - AgentSocketEvent

/// What the socket reports for the connection opened by the latest `open`.
/// Nothing is reported after `close` or `cancel`.
enum AgentSocketEvent: Equatable, Sendable {
    /// The upgrade completed (`didOpenWithProtocol`).
    case opened
    case text(String)
    case binary(Data)
    /// A pong arrived for the last ping.
    case pong
    /// The server closed the connection with `code`.
    case closed(code: Int)
    /// The connection failed. `upgradeStatusCode` is the HTTP status of
    /// the upgrade response, when there was one; `errorCode` the
    /// `URLError` code, when the system reported one.
    case failed(upgradeStatusCode: Int?, errorCode: Int? = nil)
    /// The network the connection used, from a request made right after
    /// it opened.
    case path(NetworkPath)
}

// MARK: - AgentSocketing

/// One WebSocket connection per call (SPEC §6.1), behind a protocol so the
/// session is testable without a network. Callers must only call `open`
/// during an active CallKit call (SPEC §3).
@MainActor
protocol AgentSocketing: AnyObject {
    var onEvent: (@MainActor (AgentSocketEvent) -> Void)? { get set }

    func open(_ request: URLRequest)
    func send(text: String)
    func send(audio: Data)
    func sendPing()
    /// Sends a close frame with `code` and stops reporting events.
    func close(code: Int)
    /// Cancels the connection, including one still being opened, and stops
    /// reporting events.
    func cancel()
}
