import Foundation
import Testing
@testable import WatchTalk

// MARK: - Fakes

private final class MemorySecrets: SecretStoring {
    var values: [String: String] = [:]

    func secret(for key: String) -> String? { values[key] }

    func setSecret(_ value: String?, for key: String) {
        values[key] = (value?.isEmpty ?? true) ? nil : value
    }
}

@MainActor
private struct Harness {
    let defaults: UserDefaults
    let secrets = MemorySecrets()

    init() {
        let suite = "ServerSettingsTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
    }

    func settings() -> ServerSettings {
        ServerSettings(defaults: defaults, secrets: secrets)
    }
}

private let tailnet = RouteDetails(url: "wss://mac.tailnet.ts.net:8443/ws", token: "tailnet-token")
private let tunnel = RouteDetails(
    url: "wss://wt-label.example.com/ws",
    token: "tunnel-token",
    accessClientID: "client-id.access",
    accessClientSecret: "access-secret"
)

// MARK: - Server settings

@MainActor
@Suite("Server settings (SPEC 10.2)")
struct ServerSettingsTests {
    @Test func startsOnTailnetWithNothingConfigured() {
        let settings = Harness().settings()
        #expect(settings.activeRoute == .tailnet)
        #expect(settings.configuration() == .failure(.missingURL))
        #expect(!settings.isConfigured(.tailnet) && !settings.isConfigured(.tunnel))
    }

    @Test func activeRouteDecidesTheCallsServer() throws {
        let settings = Harness().settings()
        #expect(settings.save(tailnet, for: .tailnet) == nil)
        #expect(settings.save(tunnel, for: .tunnel) == nil)
        #expect(try settings.configuration().get().url.absoluteString == tailnet.url)
        #expect(try settings.configuration().get().access == nil)
        settings.setActiveRoute(.tunnel)
        let configuration = try settings.configuration().get()
        #expect(configuration.url.absoluteString == tunnel.url)
        #expect(configuration.access == .init(clientID: "client-id.access", clientSecret: "access-secret"))
    }

    @Test func valuesSurviveARelaunchAndSecretsStayOutOfPreferences() throws {
        let h = Harness()
        let settings = h.settings()
        settings.save(tunnel, for: .tunnel)
        settings.setActiveRoute(.tunnel)
        let relaunched = h.settings()
        #expect(relaunched.activeRoute == .tunnel)
        #expect(relaunched.details(for: .tunnel) == tunnel)
        let preferences = h.defaults.dictionaryRepresentation().values.compactMap { $0 as? String }
        for secret in ["tunnel-token", "client-id.access", "access-secret"] {
            #expect(!preferences.contains(secret))
            #expect(h.secrets.values.values.contains(secret))
        }
    }

    @Test func tailnetNeverSendsAccessHeaders() throws {
        let settings = Harness().settings()
        var details = tailnet
        details.accessClientID = "client-id.access"
        details.accessClientSecret = "access-secret"
        settings.save(details, for: .tailnet)
        #expect(settings.details(for: .tailnet).accessClientID.isEmpty)
        #expect(try settings.configuration().get().access == nil)
    }

    @Test(arguments: [
        // nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- the test checks that ws:// is rejected
        (RouteDetails(url: "ws://agent.example.com/ws", token: "t"), ServerConfiguration.LoadError.invalidURL),
        (RouteDetails(url: "wss://agent.example.com/ws"), .missingToken),
        (RouteDetails(token: "t"), .missingURL),
        (RouteDetails(url: "wss://agent.example.com/ws", token: "t", accessClientID: "id"), .incompleteAccessToken),
    ])
    func invalidDetailsAreNotSaved(details: RouteDetails, error: ServerConfiguration.LoadError) {
        let settings = Harness().settings()
        #expect(settings.save(details, for: .tunnel) == error)
        #expect(settings.details(for: .tunnel).isEmpty)
    }

    @Test func savingEmptyDetailsClearsTheRoute() {
        let h = Harness()
        let settings = h.settings()
        settings.save(tunnel, for: .tunnel)
        #expect(settings.save(RouteDetails(), for: .tunnel) == nil)
        #expect(settings.details(for: .tunnel).isEmpty)
        #expect(h.secrets.values.isEmpty)
    }

    @Test func descriptionIsRedacted() {
        for text in [String(describing: tunnel), String(reflecting: tunnel)] {
            for value in [tunnel.url, tunnel.token, tunnel.accessClientID, tunnel.accessClientSecret] {
                #expect(!text.contains(value))
            }
        }
    }

    // MARK: - Build values

    private func info(_ details: RouteDetails) -> [String: Any] {
        [
            ServerConfiguration.urlKey: details.url,
            ServerConfiguration.tokenKey: details.token,
            ServerConfiguration.accessClientIDKey: details.accessClientID,
            ServerConfiguration.accessClientSecretKey: details.accessClientSecret,
        ]
    }

    @Test func buildValuesFillTheirRouteOnce() {
        let h = Harness()
        let settings = h.settings()
        settings.importBuildValuesIfNeeded(from: info(tunnel))
        #expect(settings.activeRoute == .tunnel)
        #expect(settings.details(for: .tunnel) == tunnel)
        // A route cleared on the Watch is not refilled by the same values.
        settings.save(RouteDetails(), for: .tunnel)
        h.settings().importBuildValuesIfNeeded(from: info(tunnel))
        #expect(h.settings().details(for: .tunnel).isEmpty)
        #expect(!h.defaults.dictionaryRepresentation().values.contains { ($0 as? String)?.contains("tunnel-token") == true })
    }

    @Test func laterBuildValuesFillAnEmptyRouteButNeverOverwrite() {
        let h = Harness()
        h.settings().importBuildValuesIfNeeded(from: [:])  // A build without values.
        h.settings().importBuildValuesIfNeeded(from: info(tailnet))
        #expect(h.settings().details(for: .tailnet) == tailnet)
        var changed = tailnet
        changed.token = "newer-token"
        h.settings().importBuildValuesIfNeeded(from: info(changed))
        #expect(h.settings().details(for: .tailnet) == tailnet)
    }

    @Test func buildWithoutAccessValuesFillsTailnet() {
        let settings = Harness().settings()
        settings.importBuildValuesIfNeeded(from: info(tailnet))
        #expect(settings.activeRoute == .tailnet)
        #expect(settings.details(for: .tailnet) == tailnet)
    }

    @Test func buildWithBothRoutesFillsBoth() {
        let settings = Harness().settings()
        var both = info(tailnet)
        both[ServerConfiguration.tunnelURLKey] = tunnel.url
        both[ServerConfiguration.accessClientIDKey] = tunnel.accessClientID
        both[ServerConfiguration.accessClientSecretKey] = tunnel.accessClientSecret
        settings.importBuildValuesIfNeeded(from: both)
        #expect(settings.details(for: .tailnet) == tailnet)
        var expectedTunnel = tunnel
        expectedTunnel.token = tailnet.token
        #expect(settings.details(for: .tunnel) == expectedTunnel)
        #expect(settings.activeRoute == .tailnet)
    }

    @Test func importDoesNotSwitchAwayFromAWorkingRoute() {
        let h = Harness()
        h.settings().save(tailnet, for: .tailnet)
        h.settings().importBuildValuesIfNeeded(from: info(tunnel))
        #expect(h.settings().activeRoute == .tailnet)
        #expect(h.settings().details(for: .tunnel) == tunnel)
    }

    @Test func versionShowsMarketingVersionAndBuild() {
        #expect(SettingsView.version.contains("("))
    }

    @Test func buildWithoutServerChangesNothing() {
        let settings = Harness().settings()
        settings.importBuildValuesIfNeeded(from: [:])
        #expect(settings.details(for: .tailnet).isEmpty && settings.details(for: .tunnel).isEmpty)
    }
}

// MARK: - Keychain

@Suite("Keychain secret store")
struct KeychainSecretStoreTests {
    @Test func roundTripAndDelete() {
        let store = KeychainSecretStore(service: "WatchTalk.tests.\(UUID().uuidString)")
        #expect(store.secret(for: "token") == nil)
        store.setSecret("first", for: "token")
        store.setSecret("second", for: "token")
        #expect(store.secret(for: "token") == "second")
        store.setSecret(nil, for: "token")
        #expect(store.secret(for: "token") == nil)
    }
}
