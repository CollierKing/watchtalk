import Foundation
import Testing
@testable import WatchTalk

// MARK: - CallTrail

@Suite("Call trail")
struct CallTrailTests {
    @Test func recordsTenthsOfASecondSinceTheStart() {
        let start = Date(timeIntervalSinceReferenceDate: 0)
        var trail = CallTrail(startedAt: start)
        trail.record(.tap, at: start)
        trail.record(.socketOpen, at: start.addingTimeInterval(0.85))
        trail.record(.failed, at: start.addingTimeInterval(5.86))
        #expect(trail.text == "t0o8f58")
    }

    @Test func endsWithAPlusOnceFull() {
        let start = Date(timeIntervalSinceReferenceDate: 0)
        var trail = CallTrail(startedAt: start)
        for second in 0..<40 {
            trail.record(.background, at: start.addingTimeInterval(Double(second) * 10))
        }
        #expect(trail.text.count <= CallTrail.maxLength)
        #expect(trail.text.hasSuffix("+"))
        let before = trail.text
        trail.record(.foreground)
        #expect(trail.text == before)
    }

    @Test func statsStayWithinTheServersLimits() throws {
        var stats = CallStats(readyMs: 1, firstConfigurationChangeMs: 1, lastRouteChangeReason: 1, netInterface: "en0", netFamily: "ipv4", netInterfaces: "en0")
        stats.trail = String(repeating: "x", count: CallTrail.maxLength)
        var failed = FailedCall(failure: String(repeating: "y", count: 200), trail: "t0")
        failed.after.record(.launch)
        stats.record(failed)
        let text = ClientMessage.sessionEnd(reason: .userHangup, stats: stats).encoded()
        let object = try #require(try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
        let encoded = try #require(object["stats"] as? [String: Any])
        // SPEC §6.5: at most 48 entries, keys up to 40 characters, strings up to 64.
        #expect(encoded.count <= 48)
        for (key, value) in encoded {
            #expect(key.count <= 40)
            if let string = value as? String {
                #expect(string.count <= 64, "\(key)")
            }
        }
    }
}
