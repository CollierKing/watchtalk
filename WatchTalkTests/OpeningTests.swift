import Foundation
import Testing
@testable import WatchTalk

// MARK: - Fakes

/// Answers each opening request with the next queued result; `.notFound` once they run out.
private final class FakeOpeningService: OpeningServing, @unchecked Sendable {
    var results: [Result<OpeningDownload, VoiceRequestError>] = []
    private(set) var requests: [(source: OpeningSource, voiceID: String)] = []

    func opening(_ source: OpeningSource, voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> OpeningDownload {
        requests.append((source, voiceID))
        guard !results.isEmpty else { throw .notFound }
        return try results.removeFirst().get()
    }
}

/// A 24 kHz mono 16-bit WAV, as the server sends it.
private func wav(_ pcm: Data) -> Data {
    func le(_ value: Int, _ size: Int) -> Data { Data((0..<size).map { UInt8((value >> (8 * $0)) & 0xFF) }) }
    var data = Data("RIFF".utf8) + le(36 + pcm.count, 4) + Data("WAVE".utf8)
    data += Data("fmt ".utf8) + le(16, 4) + le(1, 2) + le(1, 2) + le(24_000, 4) + le(48_000, 4) + le(2, 2) + le(16, 2)
    data += Data("data".utf8) + le(pcm.count, 4) + pcm
    return data
}

private let line = Data((0..<19_200).map { UInt8($0 % 241) })
private let greeting = Data((0..<4_800).map { UInt8($0 % 13) })
private let server = ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "test-token")
private let ringID = UUID()

@MainActor
private func store(_ service: FakeOpeningService) -> OpeningStore {
    OpeningStore(service: service, sleep: { _ in })
}

// MARK: - Request

struct OpeningRequestTests {
    @Test func asksInTheVoiceAboutTheRingOrTheVoicemail() throws {
        let ring = VoiceService.openingRequest(.ring(ringID), voiceID: "bf_emma", server)
        #expect(ring.url?.absoluteString == "https://agent.example.com/voices/bf_emma/opening?call_id=\(ringID.uuidString)")
        #expect(ring.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
        let callBack = VoiceService.openingRequest(.voicemail("V1"), voiceID: "bf_emma", server)
        #expect(callBack.url?.absoluteString == "https://agent.example.com/voices/bf_emma/opening?voicemail_id=V1")
    }
}

// MARK: - Store

@MainActor
struct OpeningStoreTests {
    @Test func asksAgainWhileTheServerPreparesItThenKeepsIt() async {
        let service = FakeOpeningService()
        service.results = [.success(.preparing), .success(.preparing), .success(.clip(wav: wav(line)))]
        let openings = store(service)
        openings.fetch(.ring(ringID), voiceID: "bf_emma", server: server)
        await openings.settle()
        #expect(openings.pcm(for: .ring(ringID)) == line)
        #expect(service.requests.count == 3)
        #expect(service.requests.allSatisfy { $0.source == .ring(ringID) && $0.voiceID == "bf_emma" })
        // Kept: not asked again.
        openings.fetch(.ring(ringID), voiceID: "bf_emma", server: server)
        await openings.settle()
        #expect(service.requests.count == 3)
    }

    @Test func noneInThisVoiceOrABrokenClipKeepsNothing() async {
        let service = FakeOpeningService()
        service.results = [.failure(.notFound), .success(.clip(wav: Data("broken".utf8)))]
        let openings = store(service)
        openings.fetch(.voicemail("V1"), voiceID: "bf_emma", server: server)
        await openings.settle()
        openings.fetch(.voicemail("V2"), voiceID: "bf_emma", server: server)
        await openings.settle()
        #expect(openings.pcm(for: .voicemail("V1")) == nil)
        #expect(openings.pcm(for: .voicemail("V2")) == nil)
    }

    @Test func givesUpAfterAboutARing() async {
        let service = FakeOpeningService()
        service.results = Array(repeating: .success(.preparing), count: OpeningStore.Timing.polls + 5)
        let openings = store(service)
        openings.fetch(.ring(ringID), voiceID: "bf_emma", server: server)
        await openings.settle()
        #expect(service.requests.count == OpeningStore.Timing.polls)
        #expect(openings.pcm(for: .ring(ringID)) == nil)
    }

    @Test func asksNothingBeforeTheVoiceIsKnown() async {
        let service = FakeOpeningService()
        let openings = store(service)
        openings.fetch(.ring(ringID), voiceID: nil, server: server)
        await openings.settle()
        #expect(service.requests.isEmpty)
    }

    @Test func keepsOnlyTheWaitingVoicemailsAndTheRing() async {
        let service = FakeOpeningService()
        service.results = Array(repeating: .success(.clip(wav: wav(line))), count: 3)
        let openings = store(service)
        for source in [OpeningSource.voicemail("V1"), .voicemail("V2"), .ring(ringID)] {
            openings.fetch(source, voiceID: "bf_emma", server: server)
            await openings.settle()
        }
        openings.keepVoicemails(["V2"])
        #expect(openings.pcm(for: .voicemail("V1")) == nil)
        #expect(openings.pcm(for: .voicemail("V2")) == line)
        #expect(openings.pcm(for: .ring(ringID)) == line)
        openings.forget(.ring(ringID))
        #expect(openings.pcm(for: .ring(ringID)) == nil)
    }
}

// MARK: - Calls

@MainActor
struct OpeningCallTests {
    private let call = FakeCallProvider()
    private let socket = FakeSocket()
    private let audio = FakeAudio()
    private let timers = ManualTimers()

    private func session(_ service: FakeOpeningService, keptGreeting: Bool = true) async -> (SessionController, OpeningStore) {
        let voices = VoiceSettings()
        voices.remember(VoiceCatalog(voices: [VoiceOption(id: "bf_emma", name: "Emma")], current: "bf_emma"))
        let greetingService = KeptGreeting(keptGreeting ? greeting : nil)
        let acknowledgments = AcknowledgmentStore(
            service: greetingService, configuration: { .success(server) }, voiceID: { "bf_emma" }
        )
        let openings = store(service)
        let session = SessionController(
            call: call, socket: socket, audio: audio, timers: timers,
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            voices: voices,
            acknowledgments: acknowledgments,
            openings: openings,
            configuration: { .success(server) }
        )
        // The refresh is the server's recent answer that lets the clip lead the upgrade.
        acknowledgments.refresh()
        await acknowledgments.refreshTask?.value
        return (session, openings)
    }

    private func startOptions() throws -> [String: Any] {
        let text = try #require(socket.sentTexts.first)
        let object = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
        return try #require(object?["options"] as? [String: Any])
    }

    @Test func anAnsweredRingPlaysItsLineInPlaceOfTheGreeting() async throws {
        let service = FakeOpeningService()
        service.results = [.success(.preparing), .success(.clip(wav: wav(line)))]
        let (session, openings) = await session(service)
        session.ring(callID: ringID) {}
        await openings.settle()
        #expect(session.callProviderShouldAnswerCall(callID: ringID))
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [line])
        socket.emit(.opened)
        let options = try startOptions()
        #expect(options["opening_played"] as? Bool == true)
        #expect(options["acknowledged"] as? Bool == true)
    }

    @Test func aRingWhoseLineIsNotHereYetPlaysTheGreeting() async throws {
        let service = FakeOpeningService()
        service.results = [.failure(.notFound)]
        let (session, openings) = await session(service)
        session.ring(callID: ringID) {}
        await openings.settle()
        _ = session.callProviderShouldAnswerCall(callID: ringID)
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [greeting])
        socket.emit(.opened)
        let options = try startOptions()
        #expect(options["opening_played"] == nil)
        #expect(options["acknowledged"] as? Bool == true)
    }

    @Test func aCallBackPlaysTheLineFetchedWhenTheVoicemailWasListed() async throws {
        let service = FakeOpeningService()
        service.results = [.success(.clip(wav: wav(line)))]
        let (session, openings) = await session(service)
        session.prefetchOpenings(voicemailIDs: ["V1"])
        await openings.settle()
        session.callBack(voicemailID: "V1")
        #expect(session.callProviderShouldStartCall(callID: call.currentCallID))
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [line])
        socket.emit(.opened)
        #expect(try startOptions()["opening_played"] as? Bool == true)
        #expect(service.requests.count == 1)
    }

    @Test func aPlainCallHasNoLine() async throws {
        let service = FakeOpeningService()
        let (session, _) = await session(service)
        session.start()
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [greeting])
        #expect(service.requests.isEmpty)
    }

    @Test func aRingWhoseLineCouldNotBeAskedForWaitsForTheUpgrade() async throws {
        let service = FakeOpeningService()
        service.results = [.failure(.server(status: 530))]
        let (session, openings) = await session(service)
        session.ring(callID: ringID) {}
        await openings.settle()
        _ = session.callProviderShouldAnswerCall(callID: ringID)
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments.isEmpty)
        socket.emit(.opened)
        #expect(audio.acknowledgments == [greeting])
        #expect(try startOptions()["acknowledged"] as? Bool == true)
    }

    @Test func theLineIsForgottenWhenTheRingGoesUnanswered() async throws {
        let service = FakeOpeningService()
        service.results = [.success(.clip(wav: wav(line)))]
        let (session, openings) = await session(service)
        session.ring(callID: ringID) {}
        await openings.settle()
        timers.fire(SessionController.Timing.ring)
        #expect(openings.pcm(for: .ring(ringID)) == nil)
    }
}

// MARK: - A line still on its way

/// Holds each opening request until `release` answers it.
private final class GatedOpeningService: OpeningServing, @unchecked Sendable {
    private var waiting: CheckedContinuation<Result<OpeningDownload, VoiceRequestError>, Never>?

    var isWaiting: Bool { waiting != nil }

    func opening(_ source: OpeningSource, voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> OpeningDownload {
        let result = await withCheckedContinuation { waiting = $0 }
        return try result.get()
    }

    func release(_ result: Result<OpeningDownload, VoiceRequestError>) {
        waiting?.resume(returning: result)
        waiting = nil
    }
}

@MainActor
struct OpeningOnItsWayTests {
    private let call = FakeCallProvider()
    private let socket = FakeSocket()
    private let audio = FakeAudio()
    private let timers = ManualTimers()

    private func callingBack(_ service: GatedOpeningService) async -> (SessionController, OpeningStore) {
        let voices = VoiceSettings()
        voices.remember(VoiceCatalog(voices: [VoiceOption(id: "bf_emma", name: "Emma")], current: "bf_emma"))
        let acknowledgments = AcknowledgmentStore(
            service: KeptGreeting(greeting), configuration: { .success(server) }, voiceID: { "bf_emma" }
        )
        let openings = OpeningStore(service: service, sleep: { _ in })
        let session = SessionController(
            call: call, socket: socket, audio: audio, timers: timers,
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            voices: voices,
            acknowledgments: acknowledgments,
            openings: openings,
            configuration: { .success(server) }
        )
        acknowledgments.refresh()
        await acknowledgments.refreshTask?.value
        // Call back from the notification: the fetch starts with the call.
        session.callBack(voicemailID: "V1")
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        while !service.isWaiting { await Task.yield() }
        session.callProviderDidActivateAudioSession()
        return (session, openings)
    }

    private func startOptions() throws -> [String: Any] {
        let text = try #require(socket.sentTexts.first)
        let object = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
        return try #require(object?["options"] as? [String: Any])
    }

    @Test func aLineArrivingSoonAfterTheAudioStartsPlaysInPlaceOfTheGreeting() async throws {
        let service = GatedOpeningService()
        let (session, openings) = await callingBack(service)
        defer { withExtendedLifetime(session) {} }
        #expect(audio.acknowledgments.isEmpty)
        service.release(.success(.clip(wav: wav(line))))
        await openings.settle()
        #expect(audio.acknowledgments == [line])
        timers.fire(SessionController.Timing.openingWait)
        socket.emit(.opened)
        #expect(audio.acknowledgments == [line])
        #expect(try startOptions()["opening_played"] as? Bool == true)
    }

    @Test func aLineLaterThanTheWaitLeavesTheGreeting() async throws {
        let service = GatedOpeningService()
        let (session, openings) = await callingBack(service)
        defer { withExtendedLifetime(session) {} }
        timers.fire(SessionController.Timing.openingWait)
        #expect(audio.acknowledgments == [greeting])
        service.release(.success(.clip(wav: wav(line))))
        await openings.settle()
        socket.emit(.opened)
        #expect(audio.acknowledgments == [greeting])
        #expect(try startOptions()["opening_played"] == nil)
    }

    @Test func theConnectionComingFirstDecidesForTheGreeting() async throws {
        let service = GatedOpeningService()
        let (session, openings) = await callingBack(service)
        defer { withExtendedLifetime(session) {} }
        socket.emit(.opened)
        #expect(audio.acknowledgments == [greeting])
        #expect(try startOptions()["opening_played"] == nil)
        service.release(.failure(.notFound))
        await openings.settle()
        #expect(audio.acknowledgments == [greeting])
    }
}

/// The acknowledgment the Watch keeps, or none.
private struct KeptGreeting: AcknowledgmentServing {
    let pcm: Data?

    init(_ pcm: Data?) { self.pcm = pcm }

    func acknowledgment(_ voiceID: String, etag: String?, using server: ServerConfiguration) async throws(VoiceRequestError) -> AcknowledgmentDownload {
        guard let pcm else { throw .notFound }
        return .clip(wav: wav(pcm), etag: "\"g\"")
    }
}
