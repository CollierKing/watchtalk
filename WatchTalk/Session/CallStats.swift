import Foundation

// MARK: - CallStats

/// Content-free counters for one call, sent in the Watch's `session.end`
/// and logged in the server's session summary (SPEC sections 6.5, 8.4).
/// Never audio, transcripts, or the server address.
struct CallStats: Encodable, Equatable, Sendable {
    /// Start tapped to the first `session.ready`.
    var readyMs: Int?
    var downlinkPackets = 0
    var downlinkBytes = 0
    var decodeFailures = 0
    /// Downlink audio dropped because the call was not active.
    var droppedInactive = 0
    /// Downlink audio dropped between `playback.clear` and the next turn.
    var droppedDiscarding = 0
    var droppedInvalid = 0
    var framesEnqueued = 0
    var agentTurns = 0
    var clears = 0
    /// Times the app left the foreground during the call.
    var appInactiveCount = 0
    var appActiveAtEnd = true
    var buffersScheduled = 0
    var convertFailures = 0
    var configurationChanges = 0
    var engineRunning = false
    var playerPlaying = false
    var outputRoute = ""
    var outputVolume = 0.0
    var buffersPlayed = 0
    var firstConfigurationChangeMs: Int?
    var outputRateAtEnd = 0
    var outputChannelsAtEnd = 0
    var stallRebuilds = 0
    var renderTicks = 0
    var outputStuckTicks = 0
    var playerStuckTicks = 0
    var interruptions = 0
    var routeChanges = 0
    var lastRouteChangeReason: Int?
    var mediaResets = 0
    var silenceHints = 0
    /// Engine start to the kept acknowledgment being scheduled.
    var acknowledgmentMs: Int?
    /// The network of the call's latest connection (`NetworkPath`).
    var netInterface: String?
    var netFamily: String?
    var netCellular = false
    var netExpensive = false
    var netConstrained = false
    var netProxy = false
    /// The call's latest connection used the direct path (SPEC §9.3).
    var netDirect = false
    var netInterfaces: String?
    /// This call's `CallTrail`.
    var trail: String?
    /// The latest unreported failed call before this one: its reason,
    /// trail, what followed it, seconds since it, and how many failed.
    var prevFailure: String?
    var prevTrail: String?
    var prevAfter: String?
    var prevAgeS: Int?
    var prevCount: Int?

    mutating func record(_ path: NetworkPath) {
        netInterface = path.interface.map { String($0.prefix(16)) } ?? "unknown"
        netFamily = path.addressFamily
        netCellular = path.isCellular
        netExpensive = path.isExpensive
        netConstrained = path.isConstrained
        netProxy = path.isProxy
        netDirect = path.isDirect
        netInterfaces = String(path.interfaces.prefix(64))
    }

    mutating func record(_ failed: FailedCall, at date: Date = .now) {
        prevFailure = failed.failure
        prevTrail = failed.trail
        prevAfter = failed.after.text
        prevAgeS = failed.age(at: date)
        prevCount = failed.count
    }

    /// Copies the engine's playback state, read before the engine stops.
    mutating func record(_ audio: AudioStats) {
        buffersScheduled = audio.buffersScheduled
        convertFailures = audio.convertFailures
        configurationChanges = audio.configurationChanges
        engineRunning = audio.engineRunning
        playerPlaying = audio.playerPlaying
        outputRoute = String(audio.outputRoute.prefix(64))
        outputVolume = (audio.outputVolume * 100).rounded() / 100
        buffersPlayed = audio.buffersPlayed
        firstConfigurationChangeMs = audio.firstConfigurationChangeMs
        outputRateAtEnd = audio.outputRateAtEnd
        outputChannelsAtEnd = audio.outputChannelsAtEnd
        stallRebuilds = audio.stallRebuilds
        renderTicks = audio.renderTicks
        outputStuckTicks = audio.outputStuckTicks
        playerStuckTicks = audio.playerStuckTicks
        interruptions = audio.interruptions
        routeChanges = audio.routeChanges
        lastRouteChangeReason = audio.lastRouteChangeReason
        mediaResets = audio.mediaResets
        silenceHints = audio.silenceHints
        acknowledgmentMs = audio.acknowledgmentMs
    }
}
