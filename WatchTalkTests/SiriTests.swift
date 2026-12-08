import Foundation
import Intents
import Testing
@testable import WatchTalk

// MARK: - Siri authorization

@MainActor
final class FakeSiriAuthorization: SiriAuthorizing {
    var status: INSiriAuthorizationStatus
    var requestCount = 0

    init(_ status: INSiriAuthorizationStatus) {
        self.status = status
    }

    func request() { requestCount += 1 }
}

@MainActor
struct SiriAuthorizationTests {
    @Test(arguments: [SessionController.Phase.idle, .failed(.serverUnreachable)])
    func requestsWhenNotDeterminedOutsideCall(_ phase: SessionController.Phase) {
        let siri = FakeSiriAuthorization(.notDetermined)
        siri.requestIfNeeded(during: phase)
        #expect(siri.requestCount == 1)
    }

    @Test(arguments: [INSiriAuthorizationStatus.authorized, .denied, .restricted])
    func neverRequestsOnceDetermined(_ status: INSiriAuthorizationStatus) {
        let siri = FakeSiriAuthorization(status)
        siri.requestIfNeeded(during: .idle)
        #expect(siri.requestCount == 0)
    }

    @Test(arguments: [
        SessionController.Phase.starting,
        .connecting,
        .active(.listening),
        .active(.agentSpeaking),
        .ending,
    ])
    func neverRequestsDuringCall(_ phase: SessionController.Phase) {
        let siri = FakeSiriAuthorization(.notDetermined)
        siri.requestIfNeeded(during: phase)
        #expect(siri.requestCount == 0)
    }
}

// MARK: - Siri prompt timing

/// The prompt comes right after a call ends, never on activation or while
/// an entry point starts a call (SPEC §10.4).
@MainActor
struct SiriPromptTimingTests {
    let call = FakeCallProvider()
    let socket = FakeSocket()
    let siri = FakeSiriAuthorization(.notDetermined)
    let session: SessionController

    init() {
        session = SessionController(
            call: call,
            socket: socket,
            audio: FakeAudio(),
            timers: ManualTimers(),
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            configuration: { .success(ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "test-token")) }
        )
        let siri = siri
        session.onPhaseChange = { old, new in siri.requestAfterCall(from: old, to: new) }
    }

    /// Starts a call from the complication's link and brings it to `active`.
    private func activeCallFromLink() {
        session.open(CallLink.startCall)
        #expect(session.callProviderShouldStartCall(callID: call.currentCallID))
        session.callProviderDidActivateAudioSession()
        socket.emit(.opened)
        socket.receive(#"{"type":"session.ready","protocol_version":1,"session_id":"4b2f8a5e","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false}"#)
        #expect(session.phase == .active(.listening))
    }

    @Test func activationThenEntryPointLinkDoesNotPrompt() {
        activeCallFromLink()
        #expect(siri.requestCount == 0)
    }

    @Test func hangUpPromptsOnceAfterCallEnds() {
        activeCallFromLink()
        session.callProviderPerformEndCall(callID: call.currentCallID) {}
        #expect(session.phase == .ending)
        #expect(siri.requestCount == 0)
        socket.emit(.closed(code: 1000))
        #expect(session.phase == .idle)
        #expect(siri.requestCount == 1)
    }

    @Test func remoteEndPromptsOnce() {
        activeCallFromLink()
        socket.receive(#"{"type":"session.end","protocol_version":1,"reason":"agent_ended"}"#)
        #expect(session.phase == .idle)
        #expect(siri.requestCount == 1)
    }

    @Test func failedCallPromptsOnce() {
        activeCallFromLink()
        socket.emit(.closed(code: 1006))
        #expect(session.phase == .failed(.connectionLost))
        #expect(siri.requestCount == 1)
    }

    @Test func noPromptOnceDetermined() {
        siri.status = .denied
        activeCallFromLink()
        socket.receive(#"{"type":"session.end","protocol_version":1,"reason":"agent_ended"}"#)
        #expect(siri.requestCount == 0)
    }
}

// MARK: - Intent handler: Siri only starts a call

/// Owner rule (SPEC §4.6): Siri may only open WatchTalk and start a call; it
/// never completes the interaction or answers itself.
struct StartCallIntentHandlerTests {
    private static let capabilities: [INCallCapability] = [.unknown, .audioCall, .videoCall]
    private static let destinations: [INCallDestinationType] = [.unknown, .normal, .emergency, .voicemail, .redial, .callBack]

    private func intent(_ capability: INCallCapability, _ destination: INCallDestinationType) -> INStartCallIntent {
        INStartCallIntent(
            callRecordFilter: nil,
            callRecordToCallBack: nil,
            audioRoute: .unknown,
            destinationType: destination,
            contacts: [INPerson(personHandle: INPersonHandle(value: "Anyone", type: .unknown), nameComponents: nil, displayName: "Anyone", image: nil, contactIdentifier: nil, customIdentifier: nil)],
            callCapability: capability
        )
    }

    @Test func handleOnlyEverContinuesInApp() {
        let handler = StartCallIntentHandler()
        for capability in Self.capabilities {
            for destination in Self.destinations {
                var codes: [INStartCallIntentResponseCode] = []
                handler.handle(intent: intent(capability, destination)) { codes.append($0.code) }
                #expect(codes == [.continueInApp], "capability \(capability.rawValue) destination \(destination.rawValue)")
            }
        }
    }

    @Test func dispatchesOnlyStartCall() {
        #expect(StartCallIntentHandler.handler(for: intent(.audioCall, .normal)) is StartCallIntentHandler)
        let message = INSendMessageIntent(
            recipients: nil, outgoingMessageType: .outgoingMessageText, content: nil,
            speakableGroupName: nil, conversationIdentifier: nil, serviceName: nil, sender: nil, attachments: nil
        )
        #expect(StartCallIntentHandler.handler(for: message) == nil)
    }

    @Test func anyContactResolvesToAgent() {
        var results: [INStartCallContactResolutionResult] = []
        StartCallIntentHandler().resolveContacts(for: intent(.audioCall, .normal)) { results = $0 }
        #expect(results.count == 1)
    }
}

// MARK: - Nothing else is exposed to Siri

/// Reads the built app bundle that hosts these tests.
struct SiriExposureTests {
    private var plugIns: [Bundle] {
        let urls = (try? FileManager.default.contentsOfDirectory(
            at: Bundle.main.builtInPlugInsURL!, includingPropertiesForKeys: nil
        )) ?? []
        return urls.filter { $0.pathExtension == "appex" }.compactMap(Bundle.init(url:))
    }

    private func extensionInfo(_ bundle: Bundle) -> [String: Any]? {
        bundle.infoDictionary?["NSExtension"] as? [String: Any]
    }

    @Test func intentsExtensionSupportsOnlyStartCall() throws {
        let intents = plugIns.filter {
            extensionInfo($0)?["NSExtensionPointIdentifier"] as? String == "com.apple.intents-service"
        }
        try #require(intents.count == 1)
        let attributes = extensionInfo(intents[0])?["NSExtensionAttributes"] as? [String: Any]
        #expect(attributes?["IntentsSupported"] as? [String] == ["INStartCallIntent"])
    }

    @Test func appExposesNoOtherSiriSurface() {
        // No in-app intent handling and no App Intents / App Shortcuts metadata.
        #expect(Bundle.main.object(forInfoDictionaryKey: "INIntentsSupported") == nil)
        let metadata = Bundle.main.bundleURL.appendingPathComponent("Metadata.appintents")
        #expect(!FileManager.default.fileExists(atPath: metadata.path))
    }
}
