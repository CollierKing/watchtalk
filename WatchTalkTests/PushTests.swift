import Foundation
import Testing
@testable import WatchTalk

// MARK: - Push payload

@Suite("Push: VoIP payload (SPEC 6.13)")
struct IncomingPushTests {
    @Test func callIDIsRead() {
        let id = UUID()
        #expect(IncomingPush.callID(from: ["call_id": id.uuidString]) == id)
    }

    @Test func missingOrInvalidCallIDIsNil() {
        #expect(IncomingPush.callID(from: [:]) == nil)
        #expect(IncomingPush.callID(from: ["call_id": "not-a-uuid"]) == nil)
        #expect(IncomingPush.callID(from: ["call_id": 7]) == nil)
    }

    @Test func callerIsReadTrimmed() {
        #expect(IncomingPush.caller(from: ["caller": " Lunch check-in "]) == "Lunch check-in")
    }

    @Test func missingEmptyOrLongCallerIsNil() {
        #expect(IncomingPush.caller(from: [:]) == nil)
        #expect(IncomingPush.caller(from: ["caller": "  "]) == nil)
        #expect(IncomingPush.caller(from: ["caller": 7]) == nil)
        #expect(IncomingPush.caller(from: ["caller": String(repeating: "x", count: 41)]) == nil)
    }
}

// MARK: - Registration request

@MainActor
@Suite("Push: token registration request (SPEC 6.13)")
struct PushRegistrationRequestTests {
    @Test func putsTheTokenWithTheCallHeaders() throws {
        let server = ServerConfiguration(
            url: URL(string: "wss://agent.example.com/ws")!, token: "secret",
            access: .init(clientID: "id.access", clientSecret: "shh")
        )
        let request = PushRegistrationService.request(token: "ab12", environment: "production", server: server)
        #expect(request.httpMethod == "PUT")
        #expect(request.url?.absoluteString == "https://agent.example.com/push/voip")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer secret")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Id") == "id.access")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Secret") == "shh")
        #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/json")
        let body = try #require(request.httpBody)
        let object = try #require(JSONSerialization.jsonObject(with: body) as? [String: String])
        #expect(object == ["token": "ab12", "environment": "production"])
    }

    @Test func debugBuildsUseTheDevelopmentEnvironment() {
        #expect(PushRegistration.buildEnvironment == "development")
    }
}

// MARK: - Registration

private final class FakeRegistrar: PushRegistering, @unchecked Sendable {
    private let lock = NSLock()
    private var _calls: [(token: String, environment: String, url: URL)] = []
    var answer = true

    var calls: [(token: String, environment: String, url: URL)] {
        lock.withLock { _calls }
    }

    func register(token: String, environment: String, server: ServerConfiguration) async -> Bool {
        lock.withLock { _calls.append((token, environment, server.url)) }
        return answer
    }
}

@MainActor
@Suite("Push: keeping the server told about the token")
struct PushRegistrationTests {
    private static let tailnet = ServerConfiguration(url: URL(string: "wss://mac.tailnet.ts.net:8443/ws")!, token: "t")
    private static let tunnel = ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "t")

    @MainActor
    private final class Box {
        var configuration: Result<ServerConfiguration, ServerConfiguration.LoadError> = .success(tailnet)
    }

    private func make(_ registrar: FakeRegistrar, _ box: Box) -> PushRegistration {
        PushRegistration(service: registrar, environment: "production", configuration: { box.configuration })
    }

    @Test func tokenIsSentAsHexOnce() async {
        let registrar = FakeRegistrar()
        let registration = make(registrar, Box())
        registration.update(token: Data([0xAB, 0x01, 0xFF]))
        await registration.task?.value
        registration.registerIfNeeded()
        await registration.task?.value
        #expect(registrar.calls.count == 1)
        #expect(registrar.calls.first?.token == "ab01ff")
        #expect(registrar.calls.first?.environment == "production")
    }

    @Test func nothingIsSentWithoutATokenOrServer() async {
        let registrar = FakeRegistrar()
        let box = Box()
        box.configuration = .failure(.missingURL)
        let registration = make(registrar, box)
        registration.registerIfNeeded()
        registration.update(token: Data([1]))
        await registration.task?.value
        #expect(registrar.calls.isEmpty)
    }

    @Test func aNewServerGetsTheToken() async {
        let registrar = FakeRegistrar()
        let box = Box()
        let registration = make(registrar, box)
        registration.update(token: Data([1]))
        await registration.task?.value
        box.configuration = .success(Self.tunnel)
        registration.registerIfNeeded()
        await registration.task?.value
        #expect(registrar.calls.map(\.url) == [Self.tailnet.url, Self.tunnel.url])
    }

    @Test func aFailedRegistrationIsRetried() async {
        let registrar = FakeRegistrar()
        registrar.answer = false
        let registration = make(registrar, Box())
        registration.update(token: Data([1]))
        await registration.task?.value
        registrar.answer = true
        registration.registerIfNeeded()
        await registration.task?.value
        registration.registerIfNeeded()
        await registration.task?.value
        #expect(registrar.calls.count == 2)
    }

    @Test func aNewTokenIsSent() async {
        let registrar = FakeRegistrar()
        let registration = make(registrar, Box())
        registration.update(token: Data([1]))
        await registration.task?.value
        registration.update(token: Data([2]))
        await registration.task?.value
        #expect(registrar.calls.map(\.token) == ["01", "02"])
    }

    @Test func anInvalidatedTokenIsNotSent() async {
        let registrar = FakeRegistrar()
        let registration = make(registrar, Box())
        registration.update(token: nil)
        registration.registerIfNeeded()
        await registration.task?.value
        #expect(registrar.calls.isEmpty)
    }
}
