import Foundation
import Testing
@testable import WatchTalk

// MARK: - Fakes

private actor FakeStatusService: VoiceServing {
    var list: Result<VoiceList, VoiceRequestError>
    private(set) var requests = 0
    /// The next request is held until `release()`, to overlap checks.
    private var gate: CheckedContinuation<Void, Never>?
    private var holds = false

    init(list: Result<VoiceList, VoiceRequestError>) {
        self.list = list
    }

    func set(_ list: Result<VoiceList, VoiceRequestError>) { self.list = list }
    func hold() { holds = true }
    func release() {
        gate?.resume()
        gate = nil
    }

    func voices(using server: ServerConfiguration) async throws(VoiceRequestError) -> VoiceList {
        requests += 1
        let answer = list
        if holds {
            holds = false
            await withCheckedContinuation { gate = $0 }
        }
        return try answer.get()
    }

    func sample(_ voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        Data()
    }
}

private let server = ServerConfiguration(url: URL(string: "wss://example.test/ws")!, token: "t")
private let list = VoiceList(voices: [VoiceOption(id: "af_heart", name: "Heart")], voice: "af_heart", samples: true)

// MARK: - ServerStatusTests

@MainActor
struct ServerStatusTests {
    @Test func unknownUntilChecked() {
        let model = ServerStatusModel(configuration: { .success(server) }, service: FakeStatusService(list: .success(list)))
        #expect(model.status == .unknown)
    }

    @Test func liveWhenTheVoiceListAnswers() async {
        let model = ServerStatusModel(configuration: { .success(server) }, service: FakeStatusService(list: .success(list)))
        await model.check()
        #expect(model.status == .live)
        #expect(!model.isChecking)
    }

    @Test(arguments: [
        (VoiceRequestError.server(status: 530), "Server error (HTTP 530)"),
        (.rejected(status: 401), "Server rejected the token"),
        (.unreachable(code: -1004), "Server unreachable (error -1004)"),
    ])
    func downWithTheReason(error: VoiceRequestError, reason: String) async {
        let model = ServerStatusModel(configuration: { .success(server) }, service: FakeStatusService(list: .failure(error)))
        await model.check()
        #expect(model.status == .down(reason))
    }

    @Test func notConfiguredWithoutAServerAndNoRequest() async {
        let service = FakeStatusService(list: .success(list))
        let model = ServerStatusModel(configuration: { .failure(.missingURL) }, service: service)
        await model.check()
        #expect(model.status == .notConfigured)
        #expect(await service.requests == 0)
    }

    @Test func recoversOnTheNextCheck() async {
        let service = FakeStatusService(list: .failure(.server(status: 530)))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        await model.check()
        #expect(model.status == .down("Server error (HTTP 530)"))
        await service.set(.success(list))
        await model.check()
        #expect(model.status == .live)
    }

    @Test func onLiveRunsForEveryLiveAnswerOnly() async {
        let service = FakeStatusService(list: .success(list))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        var lives = 0
        model.onLive = { lives += 1 }
        await model.check()
        await model.check()
        #expect(lives == 2)
        await service.set(.failure(.server(status: 530)))
        await model.check()
        #expect(lives == 2)
    }

    @Test func onDownRunsForEveryDownAnswerOnly() async {
        let service = FakeStatusService(list: .failure(.server(status: 530)))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        var downs = 0
        model.onDown = { downs += 1 }
        await model.check()
        await model.check()
        #expect(downs == 2)
        await service.set(.success(list))
        await model.check()
        #expect(downs == 2)
    }

    @Test func aCancelledCheckKeepsTheLastStatus() async {
        let service = FakeStatusService(list: .success(list))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        await model.check()
        await service.set(.failure(.unreachable(code: -999)))
        await service.hold()
        let task = Task { await model.check() }
        while await service.requests < 2 { await Task.yield() }
        task.cancel()
        await service.release()
        await task.value
        #expect(model.status == .live)
        #expect(!model.isChecking)
    }

    @Test func onlyTheNewestCheckSetsTheStatus() async {
        let service = FakeStatusService(list: .failure(.server(status: 530)))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        await service.hold()
        let stale = Task { await model.check() }
        while await service.requests < 1 { await Task.yield() }
        await service.set(.success(list))
        await model.check()
        #expect(model.status == .live)
        await service.release()
        await stale.value
        #expect(model.status == .live)
    }

    @Test func monitorChecksUntilCancelled() async {
        let service = FakeStatusService(list: .success(list))
        let model = ServerStatusModel(configuration: { .success(server) }, service: service)
        let task = Task { await model.monitor(every: .milliseconds(10)) }
        while await service.requests < 3 { await Task.yield() }
        task.cancel()
        await task.value
        let count = await service.requests
        try? await Task.sleep(for: .milliseconds(50))
        #expect(await service.requests == count)
        #expect(model.status == .live)
    }
}
