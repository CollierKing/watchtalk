import Foundation
import Observation
import os

// MARK: - VoicePickerModel

/// Settings > Voice (SPEC §6.12): loads the server's voices, and plays a
/// sample of each voice tapped while choosing it for the next call. Used
/// only between calls; Settings is not reachable during one.
@MainActor
@Observable
final class VoicePickerModel {
    let voices: VoiceSettings
    /// The voice whose sample is being fetched.
    private(set) var loadingID: String?
    private(set) var isLoadingList = false
    /// A short reason the last request or playback failed; never the URL or token.
    private(set) var message: String?

    @ObservationIgnored private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    @ObservationIgnored private let service: any VoiceServing
    @ObservationIgnored private let player: any SamplePlaying
    @ObservationIgnored private var samples: [String: Data] = [:]
    @ObservationIgnored private var samplesAvailable = true
    @ObservationIgnored private var sampleTask: Task<Void, Never>?

    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Samples")

    init(
        voices: VoiceSettings,
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>,
        service: any VoiceServing = VoiceService(),
        player: any SamplePlaying = SamplePlayer()
    ) {
        self.voices = voices
        self.configuration = configuration
        self.service = service
        self.player = player
    }

    // MARK: - Actions

    /// Refreshes the list from the server; the cached list stays on failure.
    func refresh() async {
        guard case let .success(server) = configuration() else {
            message = "Set up a server first"
            return
        }
        isLoadingList = true
        defer { isLoadingList = false }
        do throws(VoiceRequestError) {
            let list = try await service.voices(using: server)
            voices.remember(list.catalog)
            // The route may have changed to a server with other voices.
            samples = [:]
            samplesAvailable = list.samples
            message = list.catalog == nil ? "This server offers no voice choice" : nil
        } catch {
            message = Self.message(for: error, loadingList: true)
        }
    }

    /// Chooses the voice for the next call and plays its sample.
    func choose(_ id: String) {
        voices.select(id)
        guard voices.selectedID == id, samplesAvailable else { return }
        sampleTask?.cancel()
        player.stop()
        message = nil
        if let audio = samples[id] {
            play(audio)
            return
        }
        guard case let .success(server) = configuration() else { return }
        loadingID = id
        sampleTask = Task { [weak self, service] in
            let result: Result<Data, VoiceRequestError>
            do throws(VoiceRequestError) {
                result = .success(try await service.sample(id, using: server))
            } catch {
                result = .failure(error)
            }
            guard let self, !Task.isCancelled else { return }
            loadingID = nil
            switch result {
            case let .success(audio):
                samples[id] = audio
                // Play only if this is still the chosen voice.
                if voices.selectedID == id { play(audio) }
            case let .failure(error):
                message = Self.message(for: error, loadingList: false)
            }
        }
    }

    /// The picker closed: stop fetching and playing.
    func stop() {
        sampleTask?.cancel()
        sampleTask = nil
        loadingID = nil
        player.stop()
    }

    private func play(_ audio: Data) {
        do {
            try player.play(audio)
        } catch {
            let code = (error as NSError).code
            Self.logger.error("Sample playback failed: \(code, privacy: .public)")
            message = "Couldn't play the sample (\(code))"
        }
    }

    // MARK: - Messages

    static func message(for error: VoiceRequestError, loadingList: Bool) -> String {
        switch error {
        case .rejected: "Server rejected the token"
        case .notFound: loadingList ? "Server has no voice list" : "No sample for this voice"
        case let .server(status): "Server error (HTTP \(status))"
        case let .unreachable(code): "Server unreachable (error \(code))"
        case .invalidResponse: "Server sent an unexpected answer"
        }
    }
}
