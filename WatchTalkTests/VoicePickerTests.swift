import Foundation
import Testing
@testable import WatchTalk

// MARK: - Fakes

private actor FakeVoiceService: VoiceServing {
    var list: Result<VoiceList, VoiceRequestError>
    var sampleResult: Result<Data, VoiceRequestError> = .success(Data("RIFF".utf8))
    private(set) var sampleRequests: [String] = []

    init(list: Result<VoiceList, VoiceRequestError>) {
        self.list = list
    }

    func setSample(_ result: Result<Data, VoiceRequestError>) {
        sampleResult = result
    }

    func voices(using server: ServerConfiguration) async throws(VoiceRequestError) -> VoiceList {
        try list.get()
    }

    func sample(_ voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        sampleRequests.append(voiceID)
        return try sampleResult.get()
    }
}

@MainActor
private final class FakePlayer: SamplePlaying {
    var played: [Data] = []
    var stops = 0
    var failure: (any Error)?

    func play(_ audio: Data) throws {
        if let failure { throw failure }
        played.append(audio)
    }

    func stop() { stops += 1 }
}

private let server = ServerConfiguration(url: URL(string: "wss://agent.example.com:8443/ws")!, token: "test-token")
private let twoVoices = VoiceList(voices: [VoiceOption(id: "a", name: "A"), VoiceOption(id: "b/c", name: "B")], voice: "a", samples: true)

@MainActor
private func model(
    _ service: FakeVoiceService,
    player: FakePlayer = FakePlayer(),
    voices: VoiceSettings = VoiceSettings(),
    configuration: Result<ServerConfiguration, ServerConfiguration.LoadError> = .success(server)
) -> VoicePickerModel {
    VoicePickerModel(voices: voices, configuration: { configuration }, service: service, player: player)
}

/// Lets the model's sample task finish.
@MainActor
private func settle() async {
    for _ in 0..<20 { await Task.yield() }
}

// MARK: - Voice picker

@MainActor
@Suite("Voice picker (SPEC 6.12)")
struct VoicePickerTests {
    @Test func refreshLoadsTheListAndTheServersVoice() async {
        let picker = model(FakeVoiceService(list: .success(twoVoices)))
        await picker.refresh()
        #expect(picker.voices.voices.map(\.id) == ["a", "b/c"])
        #expect(picker.voices.selectedID == "a")
        #expect(picker.message == nil)
    }

    @Test func aFailedRefreshKeepsTheCachedList() async {
        let voices = VoiceSettings()
        voices.remember(twoVoices.catalog)
        let picker = model(FakeVoiceService(list: .failure(.rejected(status: 401))), voices: voices)
        await picker.refresh()
        #expect(voices.voices.count == 2)
        #expect(picker.message == "Server rejected the token")
    }

    @Test func aServerWithoutVoicesSaysSo() async {
        let picker = model(FakeVoiceService(list: .success(VoiceList(voices: [], voice: nil, samples: false))))
        await picker.refresh()
        #expect(picker.voices.voices.isEmpty)
        #expect(picker.message == "This server offers no voice choice")
    }

    @Test func noServerConfigured() async {
        let picker = model(FakeVoiceService(list: .success(twoVoices)), configuration: .failure(.missingURL))
        await picker.refresh()
        #expect(picker.message == "Set up a server first")
    }

    @Test func choosingPlaysTheSampleOnceFetched() async {
        let service = FakeVoiceService(list: .success(twoVoices))
        let player = FakePlayer()
        let picker = model(service, player: player)
        await picker.refresh()
        picker.choose("b/c")
        #expect(picker.voices.selectedID == "b/c")
        #expect(picker.loadingID == "b/c")
        await settle()
        #expect(picker.loadingID == nil)
        #expect(player.played == [Data("RIFF".utf8)])
        // A second tap plays the cached sample without fetching again.
        picker.choose("b/c")
        #expect(player.played.count == 2)
        #expect(await service.sampleRequests == ["b/c"])
    }

    @Test func noSamplesFromAServerThatCannotMakeThem() async {
        let service = FakeVoiceService(list: .success(VoiceList(voices: twoVoices.voices, voice: "a", samples: false)))
        let player = FakePlayer()
        let picker = model(service, player: player)
        await picker.refresh()
        picker.choose("b/c")
        await settle()
        #expect(picker.voices.selectedID == "b/c")
        #expect(player.played.isEmpty)
        #expect(await service.sampleRequests.isEmpty)
    }

    @Test func sampleFailuresShowAReason() async {
        let service = FakeVoiceService(list: .success(twoVoices))
        await service.setSample(.failure(.unreachable(code: -1001)))
        let picker = model(service)
        await picker.refresh()
        picker.choose("a")
        await settle()
        #expect(picker.message == "Server unreachable (error -1001)")
    }

    @Test func playbackFailureShowsItsCode() async {
        let player = FakePlayer()
        player.failure = NSError(domain: "test", code: 561_015_905)
        let picker = model(FakeVoiceService(list: .success(twoVoices)), player: player)
        await picker.refresh()
        picker.choose("a")
        await settle()
        #expect(picker.message == "Couldn't play the sample (561015905)")
    }

    @Test func stopCancelsAndSilences() async {
        let player = FakePlayer()
        let picker = model(FakeVoiceService(list: .success(twoVoices)), player: player)
        await picker.refresh()
        picker.choose("a")
        picker.stop()
        await settle()
        #expect(player.played.isEmpty)
        #expect(picker.loadingID == nil)
    }
}

// MARK: - Requests

@Suite("Voice requests (SPEC 6.12)")
struct VoiceRequestTests {
    @Test func usesTheCallsHostWithHTTPSAndTheSameHeaders() {
        let access = ServerConfiguration.AccessServiceToken(clientID: "id.access", clientSecret: "secret")
        let configured = ServerConfiguration(url: URL(string: "wss://agent.example.com:8443/ws?x=1")!, token: "test-token", access: access)
        let request = configured.httpRequest(path: ["voices", "b/c", "sample"])
        #expect(request.url?.absoluteString == "https://agent.example.com:8443/voices/b%2Fc/sample")
        #expect(request.httpMethod == "GET")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Id") == "id.access")
        #expect(request.value(forHTTPHeaderField: "CF-Access-Client-Secret") == "secret")
    }

    @Test func loopbackWSBecomesHTTP() {
        let local = ServerConfiguration(url: URL(string: "ws://127.0.0.1:8765/ws")!, token: "t")
        #expect(local.httpRequest(path: ["voices"]).url?.absoluteString == "http://127.0.0.1:8765/voices")
    }

    @Test func voiceListDecodes() throws {
        let json = #"{"voices":[{"id":"af_heart","name":"Heart (US)"}],"voice":"af_heart","samples":true}"#
        let list = try JSONDecoder().decode(VoiceList.self, from: Data(json.utf8))
        #expect(list.catalog == VoiceCatalog(voices: [VoiceOption(id: "af_heart", name: "Heart (US)")], current: "af_heart"))
        #expect(list.samples)
    }
}
