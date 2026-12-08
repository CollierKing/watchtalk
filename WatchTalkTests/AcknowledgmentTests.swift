import Foundation
import Testing
@testable import WatchTalk

// MARK: - Fakes

/// Answers each acknowledgment request with the next queued result.
private final class FakeAcknowledgmentService: AcknowledgmentServing, @unchecked Sendable {
    var results: [Result<AcknowledgmentDownload, VoiceRequestError>] = []
    private(set) var requests: [(voiceID: String, etag: String?)] = []

    func acknowledgment(_ voiceID: String, etag: String?, using server: ServerConfiguration) async throws(VoiceRequestError) -> AcknowledgmentDownload {
        requests.append((voiceID, etag))
        return try results.removeFirst().get()
    }
}

/// A WAV as Python's `wave` module writes it.
private func wav(_ pcm: Data, sampleRate: Int = 24_000, channels: Int = 1, bits: Int = 16) -> Data {
    func le(_ value: Int, _ size: Int) -> Data { Data((0..<size).map { UInt8((value >> (8 * $0)) & 0xFF) }) }
    var data = Data("RIFF".utf8) + le(36 + pcm.count, 4) + Data("WAVE".utf8)
    data += Data("fmt ".utf8) + le(16, 4) + le(1, 2) + le(channels, 2) + le(sampleRate, 4)
    data += le(sampleRate * channels * bits / 8, 4) + le(channels * bits / 8, 2) + le(bits, 2)
    data += Data("data".utf8) + le(pcm.count, 4) + pcm
    return data
}

private let pcm = Data((0..<9_600).map { UInt8($0 % 251) })
private let server = ServerConfiguration(url: URL(string: "wss://agent.example.com/ws")!, token: "test-token")

@MainActor
private func store(
    _ service: FakeAcknowledgmentService,
    fileURL: URL? = nil,
    voiceID: String? = "bf_emma"
) -> AcknowledgmentStore {
    AcknowledgmentStore(fileURL: fileURL, service: service, configuration: { .success(server) }, voiceID: { voiceID })
}

@MainActor
private func refreshed(_ store: AcknowledgmentStore) async {
    store.refresh()
    await store.refreshTask?.value
}

// MARK: - WAV

struct AcknowledgmentWAVTests {
    @Test func readsTheSamplesOfADownlinkWAV() {
        #expect(AcknowledgmentClip.pcm(fromWAV: wav(pcm)) == pcm)
    }

    @Test func refusesAnyOtherFormat() {
        #expect(AcknowledgmentClip.pcm(fromWAV: wav(pcm, sampleRate: 16_000)) == nil)
        #expect(AcknowledgmentClip.pcm(fromWAV: wav(pcm, channels: 2)) == nil)
        #expect(AcknowledgmentClip.pcm(fromWAV: wav(pcm, bits: 8)) == nil)
        #expect(AcknowledgmentClip.pcm(fromWAV: Data("not a wav".utf8)) == nil)
        #expect(AcknowledgmentClip.pcm(fromWAV: wav(pcm).prefix(60)) == nil)
    }
}

// MARK: - Store

@MainActor
struct AcknowledgmentStoreTests {
    @Test func keepsTheClipInTheVoiceOfTheNextCall() async {
        let service = FakeAcknowledgmentService()
        service.results = [.success(.clip(wav: wav(pcm), etag: "\"a\""))]
        let store = store(service)
        await refreshed(store)
        #expect(store.pcm(for: "bf_emma") == pcm)
        #expect(store.pcm(for: "bm_george") == nil)
        #expect(store.pcm(for: nil) == nil)
        #expect(service.requests.map(\.voiceID) == ["bf_emma"])
    }

    @Test func asksAgainWithItsTagAndKeepsTheClipWhenUnchanged() async {
        let service = FakeAcknowledgmentService()
        service.results = [.success(.clip(wav: wav(pcm), etag: "\"a\"")), .success(.unchanged)]
        let store = store(service)
        await refreshed(store)
        await refreshed(store)
        #expect(service.requests.map(\.etag) == [nil, "\"a\""])
        #expect(store.pcm(for: "bf_emma") == pcm)
    }

    @Test func dropsTheClipWhenCallsStartWithoutOne() async {
        let service = FakeAcknowledgmentService()
        service.results = [.success(.clip(wav: wav(pcm), etag: "\"a\"")), .failure(.notFound)]
        let store = store(service)
        await refreshed(store)
        await refreshed(store)
        #expect(store.pcm(for: "bf_emma") == nil)
    }

    @Test func keepsTheClipWhenTheServerCannotBeAsked() async {
        let service = FakeAcknowledgmentService()
        service.results = [
            .success(.clip(wav: wav(pcm), etag: "\"a\"")),
            .failure(.unreachable(code: -1009)),
            .failure(.server(status: 503)),
            .success(.clip(wav: Data("broken".utf8), etag: "\"b\"")),
        ]
        let store = store(service)
        for _ in 0..<4 { await refreshed(store) }
        #expect(store.pcm(for: "bf_emma") == pcm)
    }

    @Test func asksNothingBeforeTheVoiceIsKnown() async {
        let service = FakeAcknowledgmentService()
        let store = store(service, voiceID: nil)
        await refreshed(store)
        #expect(service.requests.isEmpty)
    }

    @Test func theClipOutlivesTheApp() async throws {
        let fileURL = FileManager.default.temporaryDirectory
            .appending(path: UUID().uuidString)
            .appending(path: "acknowledgment.plist")
        defer { try? FileManager.default.removeItem(at: fileURL.deletingLastPathComponent()) }
        let service = FakeAcknowledgmentService()
        service.results = [.success(.clip(wav: wav(pcm), etag: "\"a\"")), .failure(.notFound)]
        await refreshed(store(service, fileURL: fileURL))
        #expect(store(service, fileURL: fileURL).pcm(for: "bf_emma") == pcm)
        await refreshed(store(service, fileURL: fileURL))
        #expect(store(service, fileURL: fileURL).pcm(for: "bf_emma") == nil)
        #expect(!FileManager.default.fileExists(atPath: fileURL.path))
    }
}

// MARK: - Calls

@MainActor
struct AcknowledgmentCallTests {
    private let call = FakeCallProvider()
    private let socket = FakeSocket()
    private let audio = FakeAudio()
    private let timers = ManualTimers()
    private let service = FakeAcknowledgmentService()
    private let clock = TestClock()

    /// A session whose store fetched `kept`, so the server answered just now.
    private func sessionAndStore(kept: Data?, voice: String = "bf_emma") async -> (SessionController, AcknowledgmentStore) {
        let voices = VoiceSettings()
        voices.remember(VoiceCatalog(voices: [VoiceOption(id: voice, name: "Emma")], current: voice))
        let acknowledgments = AcknowledgmentStore(
            service: service, configuration: { .success(server) }, voiceID: { "bf_emma" }
        )
        let clock = clock
        let session = SessionController(
            call: call, socket: socket, audio: audio, timers: timers,
            clientInfo: ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8"),
            voices: voices,
            acknowledgments: acknowledgments,
            configuration: { .success(server) },
            now: { clock.now }
        )
        if let kept {
            service.results = [.success(.clip(wav: wav(kept), etag: "\"a\""))]
            await refreshed(acknowledgments)
        }
        return (session, acknowledgments)
    }

    private func session(kept: Data?, voice: String = "bf_emma") async -> SessionController {
        let (session, _) = await sessionAndStore(kept: kept, voice: voice)
        return session
    }

    private func activating(_ session: SessionController) {
        session.start()
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        session.callProviderDidActivateAudioSession()
    }

    private func startOptions(_ text: String?) throws -> [String: Any] {
        let object = try JSONSerialization.jsonObject(with: Data(try #require(text).utf8)) as? [String: Any]
        return try #require(object?["options"] as? [String: Any])
    }

    @Test func aCallPlaysTheKeptClipAsItsAudioStartsAndSaysSo() async throws {
        let session = await session(kept: pcm)
        session.start()
        #expect(session.callProviderShouldStartCall(callID: call.currentCallID))
        #expect(audio.acknowledgments.isEmpty)
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [pcm])
        socket.emit(.opened)
        #expect(try startOptions(socket.sentTexts.first)["acknowledged"] as? Bool == true)
    }

    @Test func anAnsweredRingPlaysItToo() async throws {
        let session = await session(kept: pcm)
        let id = UUID()
        session.ring(callID: id) {}
        #expect(session.callProviderShouldAnswerCall(callID: id))
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments == [pcm])
        socket.emit(.opened)
        let options = try startOptions(socket.sentTexts.first)
        #expect(options["acknowledged"] as? Bool == true)
        #expect(options["call_id"] as? String == id.uuidString)
    }

    @Test func withoutAKeptClipTheServerPlaysIt() async throws {
        let session = await session(kept: nil)
        session.start()
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        session.callProviderDidActivateAudioSession()
        socket.emit(.opened)
        #expect(audio.acknowledgments.isEmpty)
        #expect(try startOptions(socket.sentTexts.first)["acknowledged"] == nil)
    }

    @Test func aClipInAnotherVoiceIsNotPlayed() async throws {
        let session = await session(kept: pcm, voice: "bm_george")
        session.start()
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        session.callProviderDidActivateAudioSession()
        #expect(audio.acknowledgments.isEmpty)
    }

    @Test func aResumedConnectionDoesNotSayItAgain() async throws {
        let session = await session(kept: pcm)
        session.start()
        _ = session.callProviderShouldStartCall(callID: call.currentCallID)
        session.callProviderDidActivateAudioSession()
        socket.emit(.opened)
        socket.receive(#"{"type":"session.ready","protocol_version":1,"session_id":"s1","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false,"resume_token":"t1"}"#)
        socket.emit(.closed(code: 1006))
        timers.fire(.zero)
        socket.emit(.opened)
        let resumed = try #require(socket.sentTexts.last)
        #expect(resumed.contains("\"resume\""))
        #expect(!resumed.contains("acknowledged"))
        #expect(audio.acknowledgments == [pcm])
    }

    // MARK: - Unreachable server

    @Test func withoutARecentAnswerTheClipWaitsForTheUpgrade() async throws {
        let session = await session(kept: pcm)
        clock.advance(by: SessionController.Timing.serverAnswerFresh + .seconds(1))
        activating(session)
        #expect(audio.acknowledgments.isEmpty)
        socket.emit(.opened)
        #expect(audio.acknowledgments == [pcm])
        #expect(try startOptions(socket.sentTexts.first)["acknowledged"] as? Bool == true)
    }

    @Test func aFailedRefreshAfterTheAnswerHoldsTheClip() async throws {
        let (session, acknowledgments) = await sessionAndStore(kept: pcm)
        service.results = [.failure(.server(status: 530))]
        await refreshed(acknowledgments)
        activating(session)
        #expect(audio.acknowledgments.isEmpty)
    }

    @Test func aCallThatCannotConnectPlaysNothing() async throws {
        let (session, acknowledgments) = await sessionAndStore(kept: pcm)
        service.results = [.failure(.unreachable(code: -1004))]
        await refreshed(acknowledgments)
        activating(session)
        socket.emit(.failed(upgradeStatusCode: 530))
        #expect(session.phase == .failed(.serverUnreachable))
        #expect(audio.acknowledgments.isEmpty)
    }

    @Test func aFailedUpgradeHoldsTheNextCallsClip() async throws {
        let session = await session(kept: pcm)
        activating(session)
        #expect(audio.acknowledgments == [pcm])
        socket.emit(.failed(upgradeStatusCode: 502))
        activating(session)
        #expect(audio.acknowledgments == [pcm])
        socket.emit(.opened)
        #expect(audio.acknowledgments == [pcm, pcm])
    }

    @Test func aLiveServerCheckLetsTheClipLead() async throws {
        let session = await session(kept: pcm)
        session.noteServer(answered: false)
        session.serverAnsweredLive()
        activating(session)
        #expect(audio.acknowledgments == [pcm])
    }
}
