import Foundation
import Testing
@testable import WatchTalk

// MARK: - Server configuration

@Suite("Server configuration (SPEC 6.1, 10.2)")
struct ServerConfigurationTests {
    private func load(
        url: String?,
        token: String? = "secret-token",
        accessID: String? = nil,
        accessSecret: String? = nil
    ) -> Result<ServerConfiguration, ServerConfiguration.LoadError> {
        var info: [String: Any] = [:]
        info[ServerConfiguration.urlKey] = url
        info[ServerConfiguration.tokenKey] = token
        info[ServerConfiguration.accessClientIDKey] = accessID
        info[ServerConfiguration.accessClientSecretKey] = accessSecret
        return ServerConfiguration.load(from: info)
    }

    @Test(arguments: ["wss://agent.example.com/ws", "ws://localhost:8000/ws", "ws://127.0.0.1:8000/ws"])
    func acceptsAllowedURLs(_ url: String) throws {
        let configuration = try load(url: url).get()
        #expect(configuration.url.absoluteString == url)
        #expect(configuration.token == "secret-token")
    }

    @Test(arguments: ["WSS://agent.example.com/ws", "Wss://agent.example.com/ws", "WS://localhost:8000/ws"])
    func lowercasesTheScheme(_ url: String) throws {
        let configuration = try load(url: url).get()
        #expect(configuration.url.scheme == url.prefix(while: { $0 != ":" }).lowercased())
        #expect(configuration.upgradeRequest().url?.scheme == configuration.url.scheme)
    }

    @Test(arguments: [
        // nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- the test checks that ws:// is rejected
        "ws://agent.example.com/ws",
        "https://agent.example.com/ws",
        // `wss://host/ws` written in an xcconfig without `/$()/`: the `//`
        // starts a comment and leaves only the scheme.
        "wss:",
    ])
    func rejectsDisallowedURLs(_ url: String) {
        #expect(load(url: url) == .failure(.invalidURL))
    }

    @Test(arguments: [nil, "", " "])
    func requiresURL(_ url: String?) {
        #expect(load(url: url) == .failure(.missingURL))
    }

    @Test(arguments: [nil, ""])
    func requiresToken(_ token: String?) {
        #expect(load(url: "wss://agent.example.com/ws", token: token) == .failure(.missingToken))
    }

    @Test func tokenGoesInTheAuthorizationHeaderOnly() throws {
        let request = try load(url: "wss://agent.example.com/ws").get().upgradeRequest()
        #expect(request.url?.absoluteString == "wss://agent.example.com/ws")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer secret-token")
    }

    @Test func descriptionIsRedacted() throws {
        let configuration = try load(
            url: "wss://agent.example.com/ws", accessID: "client-id.access", accessSecret: "access-secret"
        ).get()
        for text in [String(describing: configuration), String(reflecting: configuration), "\(configuration)"] {
            #expect(!text.contains("secret-token"))
            #expect(!text.contains("agent.example.com"))
            #expect(!text.contains("client-id.access"))
            #expect(!text.contains("access-secret"))
        }
    }

    // MARK: - Cloudflare Access

    @Test func accessHeadersAreSentWhenConfigured() throws {
        let request = try load(
            url: "wss://agent.example.com/ws", accessID: " client-id.access ", accessSecret: "access-secret"
        ).get().upgradeRequest()
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Id") == "client-id.access")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Secret") == "access-secret")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer secret-token")
        #expect(request.url?.absoluteString == "wss://agent.example.com/ws")
    }

    @Test(arguments: [(nil, nil), ("", ""), (" ", nil)] as [(String?, String?)])
    func accessHeadersAreOmittedWhenNotConfigured(_ id: String?, _ secret: String?) throws {
        let configuration = try load(url: "wss://agent.example.com/ws", accessID: id, accessSecret: secret).get()
        #expect(configuration.access == nil)
        let request = configuration.upgradeRequest()
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Id") == nil)
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Secret") == nil)
    }

    @Test(arguments: [("client-id.access", nil), (nil, "access-secret"), ("client-id.access", " ")] as [(String?, String?)])
    func halfAnAccessTokenIsRejected(_ id: String?, _ secret: String?) {
        #expect(load(url: "wss://agent.example.com/ws", accessID: id, accessSecret: secret) == .failure(.incompleteAccessToken))
    }
}
