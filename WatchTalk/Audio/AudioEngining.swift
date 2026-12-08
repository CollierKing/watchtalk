import Foundation

// MARK: - AudioEngining

/// The call's audio session and engine (SPEC §5), behind a protocol so the
/// session is testable without audio hardware.
@MainActor
protocol AudioEngining: AnyObject {
    /// Each complete 640-byte uplink frame (SPEC §5.3), in capture order.
    var onUplinkFrame: (@MainActor (Data) -> Void)? { get set }
    /// The engine stopped and could not be restarted during a call.
    var onFailure: (@MainActor () -> Void)? { get set }

    /// Asks for microphone permission before a call starts.
    func requestRecordPermission(completion: @escaping @MainActor (Bool) -> Void)
    /// Sets the `playAndRecord` / `voiceChat` category, before CallKit
    /// activates the session (SPEC §5.1).
    func configureSession() throws
    /// Builds and starts the voice-processing engine (SPEC §5.2). Called
    /// only after CallKit activated the audio session.
    func start() throws
    /// Removes the tap and stops the player and engine. Discards any
    /// partial uplink frame.
    func stop()

    /// An agent turn starts: hold its first audio for the jitter buffer.
    func beginAgentTurn()
    /// The server sent the turn's last frame: play anything still held.
    func endAgentTurn()
    /// Schedules one valid downlink frame (SPEC §5.4) in arrival order.
    func enqueuePlayback(_ frame: Data)
    /// Stops and discards all queued agent audio at once (SPEC §5.4).
    func clearPlayback()
    /// Plays the acknowledgment the Watch keeps (`AcknowledgmentStore`) as
    /// soon as the engine has settled, before any agent turn.
    func playAcknowledgment(_ pcm: Data)
    /// Content-free playback counters and state for this call (section 8.4).
    var stats: AudioStats { get }
}

// MARK: - AudioStats

/// What the engine did with the call's agent audio. No audio, only counts.
struct AudioStats: Equatable, Sendable {
    var buffersScheduled = 0
    var convertFailures = 0
    var configurationChanges = 0
    var engineRunning = false
    var playerPlaying = false
    /// Output port types, such as `Speaker`.
    var outputRoute = ""
    var outputVolume = 0.0
    /// Buffers the player finished with: played, or dropped by a stop.
    var buffersPlayed = 0
    /// Engine start to the first configuration change.
    var firstConfigurationChangeMs: Int?
    /// The output hardware format at the end of the call.
    var outputRateAtEnd = 0
    var outputChannelsAtEnd = 0
    /// Engine restarts because scheduled audio stopped playing.
    var stallRebuilds = 0
    /// Once-a-second checks made during the call.
    var renderTicks = 0
    /// Checks where the output node's render time had not moved.
    var outputStuckTicks = 0
    /// Checks where the player's render time had not moved.
    var playerStuckTicks = 0
    /// Audio session notifications during the call.
    var interruptions = 0
    var routeChanges = 0
    var lastRouteChangeReason: Int?
    var mediaResets = 0
    var silenceHints = 0
    /// Engine start to the kept acknowledgment being scheduled.
    var acknowledgmentMs: Int?
}
