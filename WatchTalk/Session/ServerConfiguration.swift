import Foundation

// MARK: - ServerConfiguration

/// Server URL, bearer token, and optional Cloudflare Access service token for
/// development (SPEC §10.2). All come from the git-ignored
/// `Config/Server.local.xcconfig` through `Config/Info.plist`, stay in memory
/// only, and are never logged: `description` is redacted.
struct ServerConfiguration: Equatable, Sendable, CustomStringConvertible, CustomDebugStringConvertible {
    static let urlKey = "WatchTalkServerURL"
    static let tokenKey = "WatchTalkServerToken"
    static let accessClientIDKey = "WatchTalkAccessClientID"
    static let accessClientSecretKey = "WatchTalkAccessClientSecret"
    /// Pre-fill only (SPEC §10.2): the Cloudflare Tunnel route's URL.
    static let tunnelURLKey = "WatchTalkTunnelURL"

    let url: URL
    let token: String
    /// Set when the server sits behind Cloudflare Access (SPEC §9.1); `nil`
    /// for the tailnet route and a local server.
    let access: AccessServiceToken?

    init(url: URL, token: String, access: AccessServiceToken? = nil) {
        self.url = url
        self.token = token
        self.access = access
    }

    // MARK: - Access service token

    /// Cloudflare Access service token, sent as two headers on the upgrade
    /// request so the edge lets it through (SPEC §7).
    struct AccessServiceToken: Equatable, Sendable {
        let clientID: String
        let clientSecret: String
    }

    // MARK: - Loading

    enum LoadError: Error, Equatable {
        case missingURL
        /// Not `wss`, or `ws` to a non-loopback host, or no host at all
        /// (for example `wss:` left by an xcconfig `//` comment).
        case invalidURL
        case missingToken
        /// Only one of the two Access values is set.
        case incompleteAccessToken
    }

    /// Reads and validates the configuration from Info.plist values.
    static func load(from info: [String: Any]) -> Result<ServerConfiguration, LoadError> {
        guard let rawURL = (info[urlKey] as? String)?.trimmingCharacters(in: .whitespaces),
              !rawURL.isEmpty else {
            return .failure(.missingURL)
        }
        guard let url = URL(string: rawURL), isAllowed(url) else {
            return .failure(.invalidURL)
        }
        guard let token = (info[tokenKey] as? String)?.trimmingCharacters(in: .whitespaces),
              !token.isEmpty else {
            return .failure(.missingToken)
        }
        let clientID = value(info[accessClientIDKey])
        let clientSecret = value(info[accessClientSecretKey])
        let access: AccessServiceToken?
        switch (clientID, clientSecret) {
        case (nil, nil): access = nil
        case let (clientID?, clientSecret?): access = AccessServiceToken(clientID: clientID, clientSecret: clientSecret)
        default: return .failure(.incompleteAccessToken)
        }
        return .success(ServerConfiguration(url: lowercasingScheme(url), token: token, access: access))
    }

    /// `url` with its scheme lowercased. `isAllowed` accepts `WSS://`, and the
    /// direct leg picks TLS by comparing the scheme, so every later use must
    /// see `wss`.
    private static func lowercasingScheme(_ url: URL) -> URL {
        guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return url }
        components.scheme = components.scheme?.lowercased()
        return components.url ?? url
    }

    /// A trimmed, non-empty string value, else `nil`.
    private static func value(_ raw: Any?) -> String? {
        guard let text = (raw as? String)?.trimmingCharacters(in: .whitespaces), !text.isEmpty else { return nil }
        return text
    }

    /// `wss` always; `ws` only for loopback hosts during Simulator
    /// development (SPEC §6.1).
    private static func isAllowed(_ url: URL) -> Bool {
        guard let host = url.host(), !host.isEmpty else { return false }
        switch url.scheme?.lowercased() {
        case "wss": return true
        case "ws": return ["localhost", "127.0.0.1", "::1"].contains(host.lowercased())
        default: return false
        }
    }

    // MARK: - Upgrade request

    /// The WebSocket upgrade request: the configured URL verbatim, the token
    /// in the `Authorization` header, never in the URL, and the Access
    /// service token headers when configured (SPEC §6.1, §7).
    func upgradeRequest() -> URLRequest {
        var request = URLRequest(url: url)
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let access {
            request.setValue(access.clientID, forHTTPHeaderField: "CF-Access-Client-Id")
            request.setValue(access.clientSecret, forHTTPHeaderField: "CF-Access-Client-Secret")
        }
        return request
    }

    /// The server's HTTPS address for `path`, for requests between calls
    /// (SPEC §6.12, §6.13): the call URL with `wss` replaced by `https` (`ws`
    /// by `http`) and its path replaced, with the upgrade request's headers.
    func httpRequest(path: [String], method: String = "GET") -> URLRequest {
        var request = upgradeRequest()
        var components = URLComponents(url: url, resolvingAgainstBaseURL: false)
        components?.scheme = url.scheme?.lowercased() == "ws" ? "http" : "https"
        components?.query = nil
        components?.fragment = nil
        let allowed = CharacterSet.urlPathAllowed.subtracting(CharacterSet(charactersIn: "/"))
        components?.percentEncodedPath = "/" + path
            .map { $0.addingPercentEncoding(withAllowedCharacters: allowed) ?? "" }
            .joined(separator: "/")
        request.url = components?.url ?? url
        request.httpMethod = method
        request.timeoutInterval = 15
        return request
    }

    // MARK: - Redaction

    var description: String { "ServerConfiguration(<redacted>)" }
    var debugDescription: String { description }
}
