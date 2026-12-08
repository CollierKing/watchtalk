import CryptoKit
import Foundation
import Observation

// MARK: - ServerRoute

/// How the Watch reaches the server (SPEC §9, §10.2).
enum ServerRoute: String, CaseIterable, Identifiable, Sendable {
    /// `tailscale serve`, through the paired iPhone running Tailscale (§9.2).
    case tailnet
    /// The public Cloudflare Tunnel address behind Access (§9.1).
    case tunnel

    var id: String { rawValue }

    var title: String {
        switch self {
        case .tailnet: "Tailscale"
        case .tunnel: "Cloudflare Tunnel"
        }
    }

    /// Only the tunnel sits behind Cloudflare Access.
    var usesAccess: Bool { self == .tunnel }
}

// MARK: - RouteDetails

/// One route's values as entered. Validated only when saved or used.
struct RouteDetails: Equatable, Sendable, CustomStringConvertible, CustomDebugStringConvertible {
    var url = ""
    var token = ""
    var accessClientID = ""
    var accessClientSecret = ""

    var isEmpty: Bool {
        [url, token, accessClientID, accessClientSecret].allSatisfy {
            $0.trimmingCharacters(in: .whitespaces).isEmpty
        }
    }

    /// Validates with the same rules as a build-time configuration (SPEC
    /// §6.1, §7). The tailnet route never sends Access headers.
    func configuration(for route: ServerRoute) -> Result<ServerConfiguration, ServerConfiguration.LoadError> {
        var info: [String: Any] = [
            ServerConfiguration.urlKey: url,
            ServerConfiguration.tokenKey: token,
        ]
        if route.usesAccess {
            info[ServerConfiguration.accessClientIDKey] = accessClientID
            info[ServerConfiguration.accessClientSecretKey] = accessClientSecret
        }
        return ServerConfiguration.load(from: info)
    }

    var description: String { "RouteDetails(<redacted>)" }
    var debugDescription: String { description }
}

// MARK: - ServerSettings

/// The active route and each route's details, set on the Watch (SPEC
/// §10.2). URLs and the active route live in app preferences; tokens and
/// Access values in the Keychain. Nothing here is logged.
@MainActor
@Observable
final class ServerSettings {
    private(set) var activeRoute: ServerRoute
    /// Bumped on every save so views reading `details(for:)` refresh.
    private(set) var revision = 0

    @ObservationIgnored private let defaults: UserDefaults
    @ObservationIgnored private let secrets: any SecretStoring

    private enum Key {
        static let activeRoute = "server.activeRoute"
        static func importedFingerprint(_ route: ServerRoute) -> String { "server.\(route.rawValue).importedBuildFingerprint" }
        static func url(_ route: ServerRoute) -> String { "server.\(route.rawValue).url" }
        static func token(_ route: ServerRoute) -> String { "\(route.rawValue).token" }
        static func accessID(_ route: ServerRoute) -> String { "\(route.rawValue).accessClientID" }
        static func accessSecret(_ route: ServerRoute) -> String { "\(route.rawValue).accessClientSecret" }
    }

    init(defaults: UserDefaults = .standard, secrets: any SecretStoring = KeychainSecretStore()) {
        self.defaults = defaults
        self.secrets = secrets
        activeRoute = defaults.string(forKey: Key.activeRoute).flatMap(ServerRoute.init) ?? .tailnet
    }

    // MARK: - Reading

    func details(for route: ServerRoute) -> RouteDetails {
        _ = revision
        return RouteDetails(
            url: defaults.string(forKey: Key.url(route)) ?? "",
            token: secrets.secret(for: Key.token(route)) ?? "",
            accessClientID: route.usesAccess ? secrets.secret(for: Key.accessID(route)) ?? "" : "",
            accessClientSecret: route.usesAccess ? secrets.secret(for: Key.accessSecret(route)) ?? "" : ""
        )
    }

    func isConfigured(_ route: ServerRoute) -> Bool {
        (try? details(for: route).configuration(for: route).get()) != nil
    }

    /// The active route's configuration, read at Start.
    func configuration() -> Result<ServerConfiguration, ServerConfiguration.LoadError> {
        details(for: activeRoute).configuration(for: activeRoute)
    }

    // MARK: - Writing

    func setActiveRoute(_ route: ServerRoute) {
        activeRoute = route
        defaults.set(route.rawValue, forKey: Key.activeRoute)
    }

    /// Saves `details` if they are valid, or clears the route when they are
    /// all empty. Returns the validation failure otherwise.
    @discardableResult
    func save(_ details: RouteDetails, for route: ServerRoute) -> ServerConfiguration.LoadError? {
        if !details.isEmpty, case let .failure(error) = details.configuration(for: route) {
            return error
        }
        store(details, for: route)
        return nil
    }

    private func store(_ details: RouteDetails, for route: ServerRoute) {
        let url = details.url.trimmingCharacters(in: .whitespaces)
        if url.isEmpty {
            defaults.removeObject(forKey: Key.url(route))
        } else {
            defaults.set(url, forKey: Key.url(route))
        }
        secrets.setSecret(details.token.trimmingCharacters(in: .whitespaces), for: Key.token(route))
        if route.usesAccess {
            secrets.setSecret(details.accessClientID.trimmingCharacters(in: .whitespaces), for: Key.accessID(route))
            secrets.setSecret(details.accessClientSecret.trimmingCharacters(in: .whitespaces), for: Key.accessSecret(route))
        }
        revision += 1
    }

    // MARK: - Build values

    /// Copies a build's compiled-in servers (`Config/Server.local.xcconfig`,
    /// SPEC §10.2) into their routes: the Tailscale route from the server URL
    /// and token, the Cloudflare Tunnel route from the tunnel URL, the same
    /// token, and the Access values. (An older file with only a server URL
    /// and Access values fills the tunnel.) Each route is filled once per
    /// set of values and only while it is empty, so a route cleared on the
    /// Watch is not refilled. A filled route becomes active only if the
    /// active route has no valid server. Builds without values change nothing.
    func importBuildValuesIfNeeded(from info: [String: Any]) {
        let tunnelURL = (info[ServerConfiguration.tunnelURLKey] as? String)?
            .trimmingCharacters(in: .whitespaces) ?? ""
        var sets: [(ServerRoute, [String: Any])] = []
        if tunnelURL.isEmpty {
            let hasAccess = !((info[ServerConfiguration.accessClientIDKey] as? String) ?? "").isEmpty
            sets.append((hasAccess ? .tunnel : .tailnet, info))
        } else {
            var tailnet = info
            tailnet[ServerConfiguration.accessClientIDKey] = nil
            tailnet[ServerConfiguration.accessClientSecretKey] = nil
            var tunnel = info
            tunnel[ServerConfiguration.urlKey] = tunnelURL
            sets.append((.tailnet, tailnet))
            sets.append((.tunnel, tunnel))
        }
        for (route, values) in sets {
            guard case let .success(configuration) = ServerConfiguration.load(from: values),
                  route == .tunnel || configuration.access == nil
            else { continue }
            importOnce(configuration, into: route)
        }
    }

    private func importOnce(_ configuration: ServerConfiguration, into route: ServerRoute) {
        // A digest, so the preference never holds the token itself.
        let fingerprint = SHA256.hash(data: Data([
            configuration.url.absoluteString, configuration.token,
            configuration.access?.clientID ?? "", configuration.access?.clientSecret ?? "",
        ].joined(separator: "\n").utf8)).map { String(format: "%02x", $0) }.joined()
        guard defaults.string(forKey: Key.importedFingerprint(route)) != fingerprint else { return }
        defaults.set(fingerprint, forKey: Key.importedFingerprint(route))
        guard details(for: route).isEmpty else { return }
        store(RouteDetails(
            url: configuration.url.absoluteString,
            token: configuration.token,
            accessClientID: configuration.access?.clientID ?? "",
            accessClientSecret: configuration.access?.clientSecret ?? ""
        ), for: route)
        if !isConfigured(activeRoute) {
            setActiveRoute(route)
        }
    }
}
