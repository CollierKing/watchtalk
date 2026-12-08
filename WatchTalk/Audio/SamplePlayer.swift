import AVFoundation
import os

// MARK: - SamplePlaying

/// Plays a voice sample between calls (SPEC §6.12).
@MainActor
protocol SamplePlaying: AnyObject {
    /// Stops any sample playing and plays `audio` (a WAV file's bytes).
    func play(_ audio: Data) throws
    func stop()
}

// MARK: - ClipPlaying

/// Plays a voicemail between calls (SPEC §6.14): a sample player that can
/// also pause, resume, and report its position for the transcript's
/// auto-scroll.
@MainActor
protocol ClipPlaying: SamplePlaying {
    /// Called when a clip plays to its end.
    var onFinish: (@MainActor () -> Void)? { get set }
    /// Seconds into the clip; `0` with no clip.
    var currentTime: TimeInterval { get }
    /// The clip's length in seconds; `0` with no clip.
    var duration: TimeInterval { get }
    var isPlaying: Bool { get }
    func pause()
    /// Continues a paused clip; `false` if there is none or it did not start.
    func resume() -> Bool
}

// MARK: - SamplePlayer

/// `AVAudioPlayer` for short clips while the app is in the foreground. The
/// output goes to the Watch speaker, or to connected Bluetooth audio.
@MainActor
final class SamplePlayer: NSObject, ClipPlaying, AVAudioPlayerDelegate {
    private var player: AVAudioPlayer?
    var onFinish: (@MainActor () -> Void)?

    var currentTime: TimeInterval { player?.currentTime ?? 0 }
    var duration: TimeInterval { player?.duration ?? 0 }
    var isPlaying: Bool { player?.isPlaying ?? false }
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Samples")

    func play(_ audio: Data) throws {
        stop()
        let session = AVAudioSession.sharedInstance()
        // Not long-form audio, so no Bluetooth route is required.
        try session.setCategory(.playback, mode: .default)
        try session.setActive(true)
        let player = try AVAudioPlayer(data: audio)
        player.delegate = self
        self.player = player
        guard player.play() else {
            Self.logger.error("Sample did not start")
            throw CocoaError(.featureUnsupported)
        }
    }

    func pause() {
        player?.pause()
    }

    func resume() -> Bool {
        player?.play() ?? false
    }

    func stop() {
        guard let player else { return }
        player.stop()
        self.player = nil
        deactivate()
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        // Only the player's identity crosses to the main actor; the player
        // itself is not Sendable.
        let finished = ObjectIdentifier(player)
        Task { @MainActor in
            guard let current = self.player, ObjectIdentifier(current) == finished else { return }
            self.player = nil
            self.deactivate()
            self.onFinish?()
        }
    }

    private func deactivate() {
        do {
            try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        } catch {
            Self.logger.error("Audio session deactivation failed: \(error.localizedDescription, privacy: .private)")
        }
    }
}
