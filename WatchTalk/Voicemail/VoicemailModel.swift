import Foundation
import Observation
import os

// MARK: - VoicemailModel

/// The waiting voicemails (SPEC §6.14): the Start screen's row, the
/// list when more than one waits, the voicemail screen's playback and
/// transcript, Delete, and Call back. Used only between calls.
@MainActor
@Observable
final class VoicemailModel {
    /// The voicemails on the server, newest first.
    private(set) var voicemails: [Voicemail] = []
    /// The voicemail screens are showing, pushed from the Start screen.
    var isPresented = false
    /// They open on the list; otherwise straight on the voicemail `shownID` names.
    private(set) var showsList = false
    /// The voicemail whose screen is showing: the one opened from the list,
    /// or the only one.
    var shownID: String?
    private(set) var isLoadingAudio = false
    private(set) var isPlaying = false
    /// The transcript follows playback until the wearer scrolls it.
    private(set) var autoScrolls = true
    /// A short reason the last request or playback failed; never the URL,
    /// token, or transcript.
    private(set) var message: String?

    /// The voicemail on screen.
    var current: Voicemail? {
        guard let shownID else { return nil }
        return voicemails.first { $0.id == shownID }
    }

    @ObservationIgnored private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    @ObservationIgnored private let service: any VoicemailServing
    @ObservationIgnored private var player: any ClipPlaying
    /// The current voicemail's audio, once fetched.
    @ObservationIgnored private var audio: (id: String, data: Data)?
    @ObservationIgnored private var audioTask: Task<Void, Never>?
    /// The running refresh, for tests to await.
    @ObservationIgnored private(set) var refreshTask: Task<Void, Never>?
    /// The ids waiting after each refresh, so the session fetches their call backs' first lines.
    @ObservationIgnored var onWaiting: (@MainActor ([String]) -> Void)?

    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Voicemail")

    init(
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>,
        service: any VoicemailServing = VoicemailService(),
        player: any ClipPlaying = SamplePlayer()
    ) {
        self.configuration = configuration
        self.service = service
        self.player = player
        self.player.onFinish = { [weak self] in self?.isPlaying = false }
    }

    // MARK: - Playback position

    /// How far playback is, from 0 to 1; `0` when stopped at the start.
    var progress: Double {
        let duration = player.duration
        guard duration > 0 else { return 0 }
        return min(max(player.currentTime / duration, 0), 1)
    }

    /// Seconds of audio, for the screen's header.
    var duration: TimeInterval? {
        player.duration > 0 ? player.duration : current?.durationS
    }

    // MARK: - Refreshing

    /// Starts a refresh unless one is running: at launch, on foreground,
    /// after a call, and when a voicemail notification arrives.
    func refresh() {
        guard refreshTask == nil else { return }
        refreshTask = Task { [weak self] in
            await self?.load()
            self?.refreshTask = nil
        }
    }

    private func load() async {
        guard case let .success(server) = configuration() else {
            voicemails = []
            close()
            return
        }
        do throws(VoiceRequestError) {
            show(try await service.waiting(using: server))
        } catch {
            // Keep what is shown; the next refresh tries again.
            Self.logger.error("Voicemail refresh failed: \(String(describing: error), privacy: .public)")
        }
    }

    private func show(_ latest: [Voicemail]) {
        voicemails = latest
        onWaiting?(latest.map(\.id))
        guard !latest.isEmpty else {
            close()
            return
        }
        if let shownID, !latest.contains(where: { $0.id == shownID }) {
            // The voicemail on screen is gone (expired, or called back from elsewhere).
            stopPlayback()
            audio = nil
            self.shownID = nil
            showsList = true
        }
    }

    /// The Start screen's row: the only voicemail, or the list.
    func openFromStart() {
        guard let first = voicemails.first else { return }
        message = nil
        if voicemails.count == 1 {
            showsList = false
            shownID = first.id
        } else {
            showsList = true
            shownID = nil
        }
        isPresented = true
    }

    /// A notification was tapped, or its Play action chosen: show its
    /// voicemail once the server confirms it is still there, else whatever
    /// waits.
    func present(voicemailID: String? = nil) {
        refresh()
        let task = refreshTask
        Task { [weak self] in
            await task?.value
            guard let self, !voicemails.isEmpty else { return }
            if let voicemailID, voicemails.contains(where: { $0.id == voicemailID }) {
                message = nil
                showsList = false
                shownID = voicemailID
                isPresented = true
            } else {
                openFromStart()
            }
        }
    }

    // MARK: - Voicemail screen

    /// The voicemail screen appeared: fetch the audio if needed and play it.
    func opened() {
        message = nil
        guard let current, current.hasAudio else { return }
        if let audio, audio.id == current.id {
            play(audio.data)
            return
        }
        guard case let .success(server) = configuration() else { return }
        let id = current.id
        isLoadingAudio = true
        audioTask?.cancel()
        audioTask = Task { [weak self, service] in
            let result: Result<Data, VoiceRequestError>
            do throws(VoiceRequestError) {
                result = .success(try await service.audio(id, using: server))
            } catch {
                result = .failure(error)
            }
            guard let self, !Task.isCancelled else { return }
            isLoadingAudio = false
            switch result {
            case let .success(data):
                audio = (id, data)
                if isPresented, self.current?.id == id { play(data) }
            case .failure(.notFound):
                message = "No audio for this voicemail"
            case let .failure(error):
                message = VoicePickerModel.message(for: error, loadingList: false)
            }
        }
    }

    /// Play or pause. After the clip ended, plays it again from the start.
    func togglePlayback() {
        if isPlaying {
            player.pause()
            isPlaying = false
        } else if player.duration > 0, player.resume() {
            isPlaying = true
            autoScrolls = true
        } else if let audio, audio.id == current?.id {
            play(audio.data)
        } else {
            opened()
        }
    }

    /// Turning the Crown or swiping the transcript: stop following playback
    /// until the next play.
    func wearerScrolled() {
        autoScrolls = false
    }

    /// The voicemail screen closed.
    func closed() {
        audioTask?.cancel()
        audioTask = nil
        isLoadingAudio = false
        stopPlayback()
    }

    /// Delete tapped: remove it from the server, then go back to the list
    /// while others wait, else to Start.
    func delete() async {
        guard let current, case let .success(server) = configuration() else { return }
        do throws(VoiceRequestError) {
            try await service.delete(current.id, using: server)
            stopPlayback()
            audio = nil
            voicemails.removeAll { $0.id == current.id }
            shownID = nil
            if voicemails.isEmpty {
                close()
            } else {
                showsList = true
            }
        } catch {
            message = VoicePickerModel.message(for: error, loadingList: false)
        }
    }

    /// Call back tapped: stop playback, close the screens, and return the
    /// id for `session.start`. The server deletes that voicemail once the
    /// call back's session starts, so it stays here until the next refresh.
    func callBack() -> String? {
        guard let current else { return nil }
        closed()
        close()
        return current.id
    }

    private func close() {
        isPresented = false
        showsList = false
        shownID = nil
    }

    // MARK: - Missed calls

    /// An incoming call went unanswered (SPEC §4.7).
    ///
    /// A declined ring leaves the app in the background, where watchOS
    /// suspends it within moments and holds the request until the app next
    /// wakes (device check D14c). The expiring activity keeps the app running
    /// until the report is sent, for at most `missedReportLimit`.
    func reportMissed(callID: UUID, server: ServerConfiguration) {
        let service = self.service
        ProcessInfo.processInfo.performExpiringActivity(withReason: "Report a missed call") { expired in
            guard !expired else { return }
            let sent = DispatchSemaphore(value: 0)
            Task {
                await service.reportMissed(callID: callID, using: server)
                sent.signal()
            }
            _ = sent.wait(timeout: .now() + Self.missedReportLimit)
        }
    }

    /// How long the app stays awake to send a missed-call report.
    nonisolated static let missedReportLimit: TimeInterval = 10

    // MARK: - Helpers

    private func play(_ data: Data) {
        do {
            try player.play(data)
            isPlaying = true
            autoScrolls = true
        } catch {
            let code = (error as NSError).code
            Self.logger.error("Voicemail playback failed: \(code, privacy: .public)")
            isPlaying = false
            message = "Couldn't play the voicemail (\(code))"
        }
    }

    private func stopPlayback() {
        player.stop()
        isPlaying = false
    }
}

// MARK: - AutoScroll

/// Where the transcript scrolls while the voicemail plays. The TTS gives no
/// word timings, so the spoken line is estimated in proportion to playback
/// and kept in the middle of the screen. `bottomInset` is space below the
/// text (clear of the bottom bar) that is scrolled to but never spoken.
enum AutoScroll {
    static func offset(progress: Double, contentHeight: Double, viewportHeight: Double, bottomInset: Double = 0) -> Double {
        let maxOffset = max(0, contentHeight - viewportHeight)
        let spoken = min(max(progress, 0), 1) * max(0, contentHeight - bottomInset)
        return min(max(spoken - viewportHeight / 2, 0), maxOffset)
    }
}
