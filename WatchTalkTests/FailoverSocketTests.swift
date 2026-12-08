import Foundation
import Testing
@testable import WatchTalk

// MARK: - FailoverSocketTests

/// SPEC §9.3: the iPhone path and the Watch's own network, first to open wins.
@Suite("Failover socket")
@MainActor
struct FailoverSocketTests {
    let system = FakeSocket()
    let direct = FakeSocket()
    let timers = ManualTimers()
    let socket: FailoverSocket
    var events: [AgentSocketEvent] { recorder.events }
    private let recorder = Recorder()
    let request = URLRequest(url: URL(string: "wss://agent.example.com/ws")!)

    final class Recorder {
        var events: [AgentSocketEvent] = []
    }

    init() {
        socket = FailoverSocket(system: system, direct: direct, timers: timers)
        socket.onEvent = { [recorder] in recorder.events.append($0) }
    }

    private func fireHeadStart() {
        timers.fire(FailoverSocket.directHeadStart)
    }

    // MARK: - Opening

    @Test func aWorkingIPhonePathOpensAlone() {
        socket.open(request)
        system.emit(.opened)
        fireHeadStart()
        #expect(direct.openedRequests.isEmpty)
        #expect(events == [.opened])
    }

    @Test func theDirectPathStartsAfterTheHeadStart() {
        socket.open(request)
        #expect(direct.openedRequests.isEmpty)
        fireHeadStart()
        #expect(direct.openedRequests == [request])
    }

    @Test func theDirectPathStartsAtOnceWhenTheIPhonePathFails() {
        socket.open(request)
        system.emit(.failed(upgradeStatusCode: nil, errorCode: -1200))
        #expect(direct.openedRequests == [request])
        #expect(events.isEmpty)
        fireHeadStart()
        #expect(direct.openedRequests.count == 1)
    }

    @Test func theDirectPathWinsWhenTheIPhoneHasNoInternet() {
        socket.open(request)
        system.emit(.failed(upgradeStatusCode: nil, errorCode: -1200))
        direct.emit(.opened)
        #expect(events == [.opened])
        socket.send(text: "start")
        socket.send(audio: Data([1, 2]))
        socket.sendPing()
        #expect(direct.sentTexts == ["start"])
        #expect(direct.sentAudio == [Data([1, 2])])
        #expect(direct.pingCount == 1)
        #expect(system.sentTexts.isEmpty)
    }

    @Test func theFirstPathToOpenWinsAndTheOtherIsCancelled() {
        socket.open(request)
        fireHeadStart()
        let systemCancels = system.cancelCount
        direct.emit(.opened)
        #expect(system.cancelCount == systemCancels + 1)
        system.emit(.opened)
        #expect(events == [.opened])
    }

    @Test func anHTTPStatusEndsTheAttemptAtOnce() {
        socket.open(request)
        system.emit(.failed(upgradeStatusCode: 401))
        #expect(direct.openedRequests.isEmpty)
        #expect(events == [.failed(upgradeStatusCode: 401)])
        fireHeadStart()
        #expect(direct.openedRequests.isEmpty)
    }

    @Test func theAttemptFailsOnlyWhenBothPathsFail() {
        socket.open(request)
        fireHeadStart()
        direct.emit(.failed(upgradeStatusCode: nil, errorCode: 50))
        #expect(events.isEmpty)
        system.emit(.failed(upgradeStatusCode: nil, errorCode: -1200))
        #expect(events == [.failed(upgradeStatusCode: nil, errorCode: -1200)])
    }

    @Test func theIPhonePathsErrorIsReportedWhenItFailsFirst() {
        socket.open(request)
        system.emit(.failed(upgradeStatusCode: nil, errorCode: -1200))
        direct.emit(.failed(upgradeStatusCode: nil, errorCode: 50))
        #expect(events == [.failed(upgradeStatusCode: nil, errorCode: -1200)])
    }

    // MARK: - After opening

    @Test func onlyTheWinnersEventsAreForwarded() {
        socket.open(request)
        fireHeadStart()
        direct.emit(.opened)
        system.emit(.text("stale"))
        direct.emit(.text("hello"))
        direct.emit(.pong)
        #expect(events == [.opened, .text("hello"), .pong])
    }

    @Test func aDropAfterOpeningIsForwardedAndTheNextOpenStartsOver() {
        socket.open(request)
        system.emit(.opened)
        system.emit(.failed(upgradeStatusCode: nil, errorCode: -1005))
        #expect(events == [.opened, .failed(upgradeStatusCode: nil, errorCode: -1005)])
        socket.open(request)
        #expect(system.openedRequests.count == 2)
        fireHeadStart()
        #expect(direct.openedRequests == [request])
    }

    @Test func closeGoesToTheWinner() {
        socket.open(request)
        system.emit(.opened)
        socket.close(code: 1000)
        #expect(system.closeCodes == [1000])
        #expect(direct.closeCodes.isEmpty)
        system.emit(.text("late"))
        #expect(events == [.opened])
    }

    @Test func cancelStopsBothPathsAndTheHeadStart() {
        socket.open(request)
        socket.cancel()
        fireHeadStart()
        #expect(direct.openedRequests.isEmpty)
        system.emit(.opened)
        #expect(events.isEmpty)
    }

    // MARK: - Stats

    @Test func callStatsSayWhenTheDirectPathCarriedTheCall() throws {
        var stats = CallStats()
        var path = NetworkPath(interface: "en0", addressFamily: "ipv4")
        path.isDirect = true
        stats.record(path)
        #expect(stats.netDirect)
        stats.record(NetworkPath(interface: "utun0", addressFamily: "ipv6"))
        #expect(!stats.netDirect)
    }
}
