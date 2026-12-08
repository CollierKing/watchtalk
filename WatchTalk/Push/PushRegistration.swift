import Foundation
import os

// MARK: - PushRegistering

/// `PUT /push/voip` (SPEC §6.13) or `PUT /push/alert` (SPEC §6.14): one of
/// the Watch's push tokens for the server.
protocol PushRegistering: Sendable {
    /// `true` once the server stored the token.
    func register(token: String, environment: String, server: ServerConfiguration) async -> Bool
}

// MARK: - PushRegistrationService

/// A plain HTTPS data task, which TN3135 allows outside a call (SPEC §3
/// rule 3). Same host, token, and Access headers as the call. Logs the
/// HTTP status only, never the token or the URL.
struct PushRegistrationService: PushRegistering {
    /// Which token this service registers.
    enum Kind: String, Sendable {
        /// PushKit's VoIP token, for incoming calls (SPEC §6.13).
        case voip
        /// The APNs alert token, for voicemail notifications (SPEC §6.14).
        case alert
    }

    private let kind: Kind
    private let session: URLSession
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Push")

    init(kind: Kind = .voip, session: URLSession = URLSession(configuration: .ephemeral)) {
        self.kind = kind
        self.session = session
    }

    func register(token: String, environment: String, server: ServerConfiguration) async -> Bool {
        var request = Self.request(token: token, environment: environment, server: server, kind: kind)
        request.timeoutInterval = 15
        do {
            let (_, response) = try await session.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            Self.logger.info("\(kind.rawValue, privacy: .public) token registration: HTTP \(status, privacy: .public)")
            return status == 204
        } catch let error as URLError {
            Self.logger.error("\(kind.rawValue, privacy: .public) token registration failed: \(error.errorCode, privacy: .public)")
            return false
        } catch {
            return false
        }
    }

    static func request(token: String, environment: String, server: ServerConfiguration, kind: Kind = .voip) -> URLRequest {
        var request = server.httpRequest(path: ["push", kind.rawValue], method: "PUT")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(
            withJSONObject: ["token": token, "environment": environment], options: [.sortedKeys]
        )
        return request
    }
}

// MARK: - PushRegistration

/// Keeps the active server told about one of this Watch's push tokens
/// (SPEC §6.13, §6.14): after each token update, at launch, when the app comes to the
/// foreground, and when the server settings change. A token is sent once
/// per launch for each server; a failed attempt is retried at the next of
/// those moments.
@MainActor
final class PushRegistration {
    /// The APNs environment that issued this build's tokens: Xcode builds
    /// sign for development, TestFlight builds for production.
    static var buildEnvironment: String {
        #if DEBUG
        "development"
        #else
        "production"
        #endif
    }

    private let service: any PushRegistering
    private let environment: String
    private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    private var token: String?
    private var registered: Registration?
    private var inFlight: Registration?

    private struct Registration: Equatable {
        let token: String
        let server: ServerConfiguration
    }

    /// The running registration, for tests to await.
    private(set) var task: Task<Void, Never>?

    init(
        service: any PushRegistering = PushRegistrationService(),
        environment: String = PushRegistration.buildEnvironment,
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    ) {
        self.service = service
        self.environment = environment
        self.configuration = configuration
    }

    /// The current token, or `nil` once it was invalidated.
    func update(token data: Data?) {
        token = data.map { $0.map { String(format: "%02x", $0) }.joined() }
        registered = nil
        registerIfNeeded()
    }

    /// Sends the token to the active server unless it already has it.
    func registerIfNeeded() {
        guard let token, case let .success(server) = configuration() else { return }
        let registration = Registration(token: token, server: server)
        guard registration != registered, registration != inFlight else { return }
        inFlight = registration
        let service = service
        let environment = environment
        task = Task { [weak self] in
            let stored = await service.register(token: token, environment: environment, server: server)
            guard let self, inFlight == registration else { return }
            inFlight = nil
            if stored { registered = registration }
        }
    }
}
