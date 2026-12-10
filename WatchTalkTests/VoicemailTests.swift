import Foundation
import Testing
import UserNotifications
@testable import WatchTalk

// MARK: - Fakes

private final class FakeVoicemailService: VoicemailServing, @unchecked Sendable {
    private let lock = NSLock()
    private var _waiting: Result<[Voicemail], VoiceRequestError> = .success([])
    private var _audio: Result<Data, VoiceRequestError> = .success(Data([1, 2, 3]))
    private var _deleteError: VoiceRequestError?
    private var _audioRequests: [String] = []
    private var _deleted: [String] = []
    private var _missed: [UUID] = []

    var waiting: Result<[Voicemail], VoiceRequestError> {
        get { lock.withLock { _waiting } }
        set { lock.withLock { _waiting = newValue } }
    }
    var audio: Result<Data, VoiceRequestError> {
        get { lock.withLock { _audio } }
        set { lock.withLock { _audio = newValue } }
    }
    var deleteError: VoiceRequestError? {
        get { lock.withLock { _deleteError } }
        set { lock.withLock { _deleteError = newValue } }
    }
    var audioRequests: [String] { lock.withLock { _audioRequests } }
    var deleted: [String] { lock.withLock { _deleted } }
    var missed: [UUID] { lock.withLock { _missed } }

    func waiting(using server: ServerConfiguration) async throws(VoiceRequestError) -> [Voicemail] {
        try waiting.get()
    }

    func audio(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        lock.withLock { _audioRequests.append(id) }
        return try audio.get()
    }

    func delete(_ id: String, using server: ServerConfiguration) async throws(VoiceRequestError) {
        if let deleteError { throw deleteError }
        lock.withLock { _deleted.append(id) }
    }

    func reportMissed(callID: UUID, using server: ServerConfiguration) async {
        lock.withLock { _missed.append(callID) }
    }
}

@MainActor
private final class FakeClipPlayer: ClipPlaying {
    var onFinish: (@MainActor () -> Void)?
    var currentTime: TimeInterval = 0
    var duration: TimeInterval = 0
    var isPlaying = false
    var played: [Data] = []
    var stopCount = 0
    var pauseCount = 0
    var playFails = false

    func play(_ audio: Data) throws {
        if playFails { throw CocoaError(.featureUnsupported) }
        played.append(audio)
        duration = 12
        currentTime = 0
        isPlaying = true
    }

    func pause() {
        pauseCount += 1
        isPlaying = false
    }

    func resume() -> Bool {
        guard duration > 0 else { return false }
        isPlaying = true
        return true
    }

    func stop() {
        stopCount += 1
        duration = 0
        currentTime = 0
        isPlaying = false
    }

    func finish() {
        duration = 0
        isPlaying = false
        onFinish?()
    }
}

private let server = ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "secret")
private let spoken = Voicemail(id: "vm-1", transcript: "Your 3pm with Dana moved to 4.", hasAudio: true, durationS: 12)
private let textOnly = Voicemail(id: "vm-2", transcript: "Your 3pm with Dana moved to 4.", hasAudio: false)

@MainActor
private func makeModel(
    _ service: FakeVoicemailService,
    _ player: FakeClipPlayer = FakeClipPlayer(),
    configuration: Result<ServerConfiguration, ServerConfiguration.LoadError> = .success(server)
) -> VoicemailModel {
    VoicemailModel(configuration: { configuration }, service: service, player: player)
}

/// Lets the model's detached tasks run.
@MainActor
private func settle() async {
    for _ in 0..<20 { await Task.yield() }
}

// MARK: - Requests

@Suite("Voicemail: requests (SPEC 6.14)")
struct VoicemailRequestTests {
    private let configured = ServerConfiguration(
        url: URL(string: "wss://agent.example.com/ws")!, token: "secret",
        access: .init(clientID: "id.access", clientSecret: "shh")
    )

    @Test func waitingIsAGetWithTheCallHeaders() {
        let request = VoicemailService.waitingRequest(configured)
        #expect(request.httpMethod == "GET")
        #expect(request.url?.absoluteString == "https://agent.example.com/voicemails")
        #expect(VoicemailService.newestRequest(configured).url?.absoluteString == "https://agent.example.com/voicemail")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer secret")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Id") == "id.access")
    }

    @Test func audioAndDeleteNameTheVoicemail() {
        #expect(VoicemailService.audioRequest("vm-1", configured).url?.absoluteString == "https://agent.example.com/voicemail/vm-1/audio")
        let delete = VoicemailService.deleteRequest("vm-1", configured)
        #expect(delete.httpMethod == "DELETE")
        #expect(delete.url?.absoluteString == "https://agent.example.com/voicemail/vm-1")
    }

    @Test func missedNamesTheRingsCallIDAsTheServerSentIt() {
        let id = UUID(uuidString: "C0FFEE00-0000-4000-8000-000000000001")!
        let request = VoicemailService.missedRequest(id, configured)
        #expect(request.httpMethod == "POST")
        #expect(request.url?.absoluteString == "https://agent.example.com/calls/C0FFEE00-0000-4000-8000-000000000001/missed")
    }

    @MainActor
    @Test func alertTokenGoesToItsOwnPath() {
        let request = PushRegistrationService.request(token: "ab", environment: "development", server: configured, kind: .alert)
        #expect(request.httpMethod == "PUT")
        #expect(request.url?.absoluteString == "https://agent.example.com/push/alert")
    }
}

// MARK: - Decoding

@Suite("Voicemail: GET /voicemail body")
struct VoicemailDecodingTests {
    @Test func decodesWithFractionalSeconds() throws {
        let json = #"{"id":"vm-1","transcript":"Hi","created_at":"2026-11-29T15:04:05.123456+00:00","has_audio":true,"duration_s":9.5}"#
        let voicemail = try JSONDecoder().decode(Voicemail.self, from: Data(json.utf8))
        #expect(voicemail.id == "vm-1")
        #expect(voicemail.hasAudio)
        #expect(voicemail.durationS == 9.5)
        #expect(voicemail.createdAt != nil)
    }

    @Test func decodesTextOnlyWithoutFractionalSeconds() throws {
        let json = #"{"id":"vm-2","transcript":"Hi","created_at":"2026-11-29T15:04:05Z","has_audio":false,"duration_s":null}"#
        let voicemail = try JSONDecoder().decode(Voicemail.self, from: Data(json.utf8))
        #expect(!voicemail.hasAudio)
        #expect(voicemail.durationS == nil)
        #expect(voicemail.createdAt == Voicemail.date(from: "2026-11-29T15:04:05Z"))
    }

    @Test func anUnreadableDateIsIgnored() throws {
        let json = #"{"id":"vm-3","transcript":"Hi","created_at":"yesterday","has_audio":false}"#
        let voicemail = try JSONDecoder().decode(Voicemail.self, from: Data(json.utf8))
        #expect(voicemail.createdAt == nil)
    }
}

// MARK: - Notification actions

@Suite("Voicemail: notification actions")
struct VoicemailNotificationTests {
    private let info: [AnyHashable: Any] = ["voicemail_id": "vm-1"]

    @Test func tapAndPlayOpenTheScreen() {
        #expect(VoicemailNotification.choice(action: UNNotificationDefaultActionIdentifier, category: "voicemail", userInfo: info) == .open(voicemailID: "vm-1"))
        #expect(VoicemailNotification.choice(action: "play", category: "voicemail", userInfo: info) == .open(voicemailID: "vm-1"))
        #expect(VoicemailNotification.choice(action: "play", category: "voicemail", userInfo: [:]) == .open(voicemailID: nil))
    }

    @Test func callBackNamesTheVoicemail() {
        #expect(VoicemailNotification.choice(action: "call_back", category: "voicemail", userInfo: info) == .callBack(voicemailID: "vm-1"))
    }

    @Test func callBackWithoutAnIDOpensTheScreen() {
        #expect(VoicemailNotification.choice(action: "call_back", category: "voicemail", userInfo: [:]) == .open(voicemailID: nil))
    }

    @Test func dismissAndOtherCategoriesDoNothing() {
        #expect(VoicemailNotification.choice(action: UNNotificationDismissActionIdentifier, category: "voicemail", userInfo: info) == .none)
        #expect(VoicemailNotification.choice(action: "play", category: "other", userInfo: info) == .none)
    }

    @Test func bothActionsOpenTheAppOnceUnlocked() {
        let actions = VoicemailNotification.notificationCategory.actions
        #expect(actions.map(\.identifier) == ["play", "call_back"])
        #expect(actions.allSatisfy { $0.options.contains([.foreground, .authenticationRequired]) })
    }
}

// MARK: - Auto-scroll

@Suite("Voicemail: transcript auto-scroll")
struct AutoScrollTests {
    @Test func startsAtTheTop() {
        #expect(AutoScroll.offset(progress: 0, contentHeight: 600, viewportHeight: 150) == 0)
    }

    @Test func keepsTheSpokenLineInTheMiddle() {
        // Halfway: line at 300, viewport centered on it.
        #expect(AutoScroll.offset(progress: 0.5, contentHeight: 600, viewportHeight: 150) == 225)
    }

    @Test func stopsAtTheBottom() {
        #expect(AutoScroll.offset(progress: 1, contentHeight: 600, viewportHeight: 150) == 450)
        #expect(AutoScroll.offset(progress: 1.5, contentHeight: 600, viewportHeight: 150) == 450)
    }

    @Test func theInsetBelowTheTextIsNeverSpoken() {
        // 600 tall with 100 of inset: the text ends at 500, which is spoken last,
        // and the viewport can still reach the bottom of the inset.
        #expect(AutoScroll.offset(progress: 1, contentHeight: 600, viewportHeight: 150, bottomInset: 100) == 425)
        #expect(AutoScroll.offset(progress: 0.5, contentHeight: 600, viewportHeight: 150, bottomInset: 100) == 175)
    }

    @Test func shortTextNeverScrolls() {
        #expect(AutoScroll.offset(progress: 0.8, contentHeight: 100, viewportHeight: 150) == 0)
    }
}

// MARK: - Model

@MainActor
@Suite("Voicemail: model")
struct VoicemailModelTests {
    @Test func refreshShowsTheWaitingVoicemail() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        #expect(model.voicemails == [spoken])
    }

    @Test func noVoicemailOrNoServerShowsNothing() async {
        let service = FakeVoicemailService()
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        #expect(model.voicemails.isEmpty)

        service.waiting = .success([spoken])
        let unconfigured = makeModel(service, configuration: .failure(.missingURL))
        unconfigured.refresh()
        await unconfigured.refreshTask?.value
        #expect(unconfigured.voicemails.isEmpty)
    }

    @Test func aFailedRefreshKeepsWhatIsShown() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        service.waiting = .failure(.unreachable(code: -1009))
        model.refresh()
        await model.refreshTask?.value
        #expect(model.voicemails == [spoken])
    }

    @Test func openingFetchesAndPlaysTheAudio() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        #expect(service.audioRequests == ["vm-1"])
        #expect(player.played == [Data([1, 2, 3])])
        #expect(model.isPlaying)
        #expect(model.autoScrolls)
    }

    @Test func reopeningPlaysTheFetchedAudioAgain() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        model.closed()
        model.opened()
        #expect(service.audioRequests == ["vm-1"])
        #expect(player.played.count == 2)
    }

    @Test func aTextOnlyVoicemailFetchesNoAudio() async {
        let service = FakeVoicemailService()
        service.waiting = .success([textOnly])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        #expect(service.audioRequests.isEmpty)
        #expect(player.played.isEmpty)
        #expect(!model.isPlaying)
    }

    @Test func missingAudioShowsAMessage() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        service.audio = .failure(.notFound)
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        #expect(model.message == "No audio for this voicemail")
        #expect(!model.isPlaying)
    }

    @Test func pauseResumeAndReplayAfterTheEnd() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()

        model.togglePlayback()
        #expect(player.pauseCount == 1)
        #expect(!model.isPlaying)
        model.togglePlayback()
        #expect(model.isPlaying)
        #expect(player.played.count == 1)

        player.finish()
        #expect(!model.isPlaying)
        model.togglePlayback()
        #expect(player.played.count == 2)
        #expect(model.isPlaying)
    }

    @Test func scrollingStopsTheAutoScrollUntilTheNextPlay() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        model.wearerScrolled()
        #expect(!model.autoScrolls)
        model.togglePlayback()
        model.togglePlayback()
        #expect(model.autoScrolls)
    }

    @Test func progressFollowsThePlayer() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        player.currentTime = 3
        #expect(model.progress == 0.25)
    }

    @Test func deleteRemovesItAndClosesTheScreen() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        await model.delete()
        #expect(service.deleted == ["vm-1"])
        #expect(model.current == nil)
        #expect(!model.isPresented)
    }

    @Test func aFailedDeleteKeepsTheVoicemail() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        service.deleteError = .server(status: 500)
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        await model.delete()
        #expect(model.current == spoken)
        #expect(model.isPresented)
        #expect(model.message == "Server error (HTTP 500)")
    }

    @Test func callBackStopsPlaybackClosesAndReturnsTheID() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        #expect(model.callBack() == "vm-1")
        #expect(!model.isPresented)
        #expect(!model.isPlaying)
        #expect(player.stopCount >= 1)
    }

    @Test func aNewerVoicemailWaitsBesideTheOneShowing() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        let newer = Voicemail(id: "vm-9", transcript: "Newer", hasAudio: true, durationS: 5)
        service.waiting = .success([newer, spoken])
        model.refresh()
        await model.refreshTask?.value
        #expect(model.voicemails == [newer, spoken])
        #expect(model.current == spoken)
        #expect(model.isPlaying)
    }

    @Test func theStartRowOpensTheOnlyVoicemailOrTheList() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        #expect(model.isPresented && !model.showsList)
        #expect(model.current == spoken)

        model.isPresented = false
        service.waiting = .success([textOnly, spoken])
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        #expect(model.isPresented && model.showsList)
        #expect(model.current == nil)
        model.shownID = spoken.id
        #expect(model.current == spoken)
    }

    @Test func deleteFromTheListGoesBackToWhatIsLeft() async {
        let service = FakeVoicemailService()
        service.waiting = .success([textOnly, spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.shownID = spoken.id
        await model.delete()
        #expect(service.deleted == ["vm-1"])
        #expect(model.voicemails == [textOnly])
        #expect(model.isPresented && model.showsList)
        #expect(model.shownID == nil)

        model.shownID = textOnly.id
        await model.delete()
        #expect(model.voicemails.isEmpty)
        #expect(!model.isPresented && !model.showsList)
    }

    @Test func deletingTheOneANotificationOpenedShowsTheRest() async {
        let service = FakeVoicemailService()
        service.waiting = .success([textOnly, spoken])
        let model = makeModel(service)
        model.present(voicemailID: spoken.id)
        await settle()
        #expect(model.isPresented && !model.showsList)
        #expect(model.current == spoken)
        await model.delete()
        #expect(model.isPresented && model.showsList)
        #expect(model.voicemails == [textOnly])
    }

    @Test func callingBackOneClosesTheScreensAndLeavesTheOthers() async {
        let service = FakeVoicemailService()
        service.waiting = .success([textOnly, spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.shownID = spoken.id
        #expect(model.callBack() == "vm-1")
        #expect(!model.isPresented && !model.showsList && model.shownID == nil)
        #expect(model.voicemails == [textOnly, spoken])
    }

    @Test func presentShowsTheScreenOnlyIfAVoicemailIsWaiting() async {
        let service = FakeVoicemailService()
        let model = makeModel(service)
        model.present()
        await settle()
        #expect(!model.isPresented)

        service.waiting = .success([spoken])
        model.present()
        await settle()
        #expect(model.isPresented)
        #expect(model.current == spoken)
    }

    @Test func presentingAGoneVoicemailShowsTheList() async {
        let service = FakeVoicemailService()
        service.waiting = .success([textOnly, spoken])
        let model = makeModel(service)
        model.present(voicemailID: "vm-gone")
        await settle()
        #expect(model.isPresented && model.showsList)
    }

    @Test func aGoneVoicemailClosesTheScreen() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let model = makeModel(service)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        service.waiting = .success([])
        model.refresh()
        await model.refreshTask?.value
        #expect(!model.isPresented)
    }

    @Test func aGoneVoicemailWithOthersLeftShowsTheList() async {
        let service = FakeVoicemailService()
        service.waiting = .success([spoken])
        let player = FakeClipPlayer()
        let model = makeModel(service, player)
        model.refresh()
        await model.refreshTask?.value
        model.openFromStart()
        model.opened()
        await settle()
        service.waiting = .success([textOnly])
        model.refresh()
        await model.refreshTask?.value
        #expect(model.isPresented && model.showsList)
        #expect(model.current == nil)
        #expect(!model.isPlaying)
    }

    @Test func theRowCountsTheVoicemails() {
        #expect(CallScreen.voicemailRowTitle(1) == "1 voicemail")
        #expect(CallScreen.voicemailRowTitle(3) == "3 voicemails")
    }

    @Test func missedCallsAreReported() async {
        let service = FakeVoicemailService()
        let model = makeModel(service)
        let id = UUID()
        model.reportMissed(callID: id, server: server)
        await settle()
        #expect(service.missed == [id])
    }
}

// MARK: - Notification permission

@MainActor
@Suite("Voicemail: when the notification prompt shows")
struct VoicemailPromptTests {
    @Test func asksRightAfterACallEnds() {
        #expect(VoicemailNotificationCenter.shouldAsk(from: .ending, to: .idle, siriPending: false))
        #expect(VoicemailNotificationCenter.shouldAsk(from: .active(.listening), to: .failed(.connectionLost), siriPending: false))
    }

    @Test func neverOnActivationOrBeforeACall() {
        #expect(!VoicemailNotificationCenter.shouldAsk(from: .idle, to: .starting, siriPending: false))
        #expect(!VoicemailNotificationCenter.shouldAsk(from: .ringing, to: .idle, siriPending: false))
        #expect(!VoicemailNotificationCenter.shouldAsk(from: .starting, to: .failed(.microphoneDenied), siriPending: false))
    }

    @Test func waitsForASiriPromptToGoFirst() {
        #expect(!VoicemailNotificationCenter.shouldAsk(from: .ending, to: .idle, siriPending: true))
    }
}
