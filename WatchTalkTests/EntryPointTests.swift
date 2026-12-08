import Foundation
import Intents
import Testing
@testable import WatchTalk

// MARK: - CallLink Siri activity

struct CallLinkActivityTests {
    private func intent(_ capability: INCallCapability, _ destination: INCallDestinationType = .normal) -> INStartCallIntent {
        INStartCallIntent(
            callRecordFilter: nil,
            callRecordToCallBack: nil,
            audioRoute: .unknown,
            destinationType: destination,
            contacts: nil,
            callCapability: capability
        )
    }

    @Test func audioCallStartsCall() {
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.audioCall)) == .startCall)
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.unknown, .unknown)) == .startCall)
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.audioCall, .redial)) == .startCall)
    }

    @Test func activityWithoutIntentStartsCall() {
        #expect(CallLink(activityType: "INStartCallIntent", intent: nil) == .startCall)
    }

    @Test func videoEmergencyAndVoicemailAreIgnored() {
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.videoCall)) == nil)
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.audioCall, .emergency)) == nil)
        #expect(CallLink(activityType: "INStartCallIntent", intent: intent(.audioCall, .voicemail)) == nil)
    }

    @Test func otherActivitiesAreIgnored() {
        #expect(CallLink(activityType: "com.example.browse", intent: nil) == nil)
        #expect(CallLink(activityType: "INStartCallIntent", intent: INSendMessageIntent(
            recipients: nil, outgoingMessageType: .outgoingMessageText, content: nil,
            speakableGroupName: nil, conversationIdentifier: nil, serviceName: nil, sender: nil, attachments: nil
        )) == nil)
    }
}

// MARK: - Routing into the call manager

@MainActor
struct EntryPointRoutingTests {
    let call = FakeCallProvider()
    let audio = FakeAudio()
    let session: SessionController

    init() {
        session = SessionController(
            call: call,
            socket: FakeSocket(),
            audio: audio,
            timers: ManualTimers(),
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            configuration: { .success(ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "test-token")) }
        )
    }

    @Test func linkRequestsCallKitStart() {
        session.open(CallLink.startCall)
        #expect(call.startRequests.count == 1)
        #expect(session.phase == .starting)
    }

    @Test func siriActivityRequestsCallKitStart() {
        session.continueActivity(NSUserActivity(activityType: INStartCallIntentIdentifier))
        #expect(call.startRequests.count == 1)
        #expect(session.phase == .starting)
    }

    @Test func otherActivityDoesNothing() {
        session.continueActivity(NSUserActivity(activityType: "com.example.browse"))
        #expect(call.startRequests.isEmpty)
        #expect(session.phase == .idle)
    }

    /// The link only requests a CallKit start; the socket still waits for the
    /// call's audio session (SPEC §3, §4.2).
    @Test func linkDoesNotStartAudioOrSocketBeforeCallKit() {
        session.open(CallLink.startCall)
        #expect(audio.startCount == 0)
        #expect(audio.configureCount == 0)
    }

    @Test func linkDuringCallDoesNotStartSecondCall() {
        session.open(CallLink.startCall)
        #expect(session.callProviderShouldStartCall(callID: call.currentCallID))
        session.callProviderDidActivateAudioSession()
        #expect(session.phase == .connecting)

        session.open(CallLink.startCall)
        session.continueActivity(NSUserActivity(activityType: INStartCallIntentIdentifier))
        #expect(call.startRequests.count == 1)
        #expect(session.phase == .connecting)
    }

    @Test func linkWhileStartingDoesNotStartSecondCall() {
        session.open(CallLink.startCall)
        session.open(CallLink.startCall)
        #expect(call.startRequests.count == 1)
    }

    @Test func linkAfterFailureStartsNewCall() {
        audio.permissionGranted = false
        session.open(CallLink.startCall)
        #expect(session.phase == .failed(.microphoneDenied))

        audio.permissionGranted = true
        session.open(CallLink.startCall)
        #expect(call.startRequests.count == 1)
        #expect(session.phase == .starting)
    }

    @Test func unconfiguredServerFailsWithoutCall() {
        let session = SessionController(
            call: call,
            socket: FakeSocket(),
            audio: audio,
            timers: ManualTimers(),
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            configuration: { .failure(.missingURL) }
        )
        session.open(CallLink.startCall)
        #expect(call.startRequests.isEmpty)
        #expect(session.phase == .failed(.notConfigured))
    }
}
