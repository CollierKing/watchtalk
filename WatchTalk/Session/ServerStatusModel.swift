import Foundation
import Observation

// MARK: - ServerStatusModel

/// The Start screen's server dot (SPEC §6.15): whether the active
/// route's server answers, checked with the same authenticated
/// `GET /voices` as Settings > Voice (§6.12). A plain HTTPS data task, which
/// TN3135 allows outside a call (§3 rule 3); never run during one.
@MainActor
@Observable
final class ServerStatusModel {
    // MARK: - Status

    enum Status: Equatable, Sendable {
        /// Not checked yet since launch.
        case unknown
        /// The active route has no valid server.
        case notConfigured
        /// The server answered with its voice list.
        case live
        /// A short reason, as Settings > Voice words it; never the URL or token.
        case down(String)
    }

    private(set) var status: Status = .unknown
    /// A check is running; the last status stays shown meanwhile.
    private(set) var isChecking = false

    /// How often the Start screen checks while it shows.
    static let interval: Duration = .seconds(60)

    /// Called each time a check answers live, even when the dot was
    /// already green.
    @ObservationIgnored var onLive: (@MainActor () -> Void)?
    /// Called each time a check answers down.
    @ObservationIgnored var onDown: (@MainActor () -> Void)?

    @ObservationIgnored private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    @ObservationIgnored private let service: any VoiceServing
    /// Only the newest check sets the status.
    @ObservationIgnored private var generation = 0

    init(
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>,
        service: any VoiceServing = VoiceService()
    ) {
        self.configuration = configuration
        self.service = service
    }

    // MARK: - Checking

    /// Checks the active route's server once. A cancelled check (the Start
    /// screen went away) leaves the status as it was.
    func check() async {
        generation += 1
        let current = generation
        guard case let .success(server) = configuration() else {
            isChecking = false
            status = .notConfigured
            return
        }
        isChecking = true
        let result: Status
        do throws(VoiceRequestError) {
            _ = try await service.voices(using: server)
            result = .live
        } catch {
            result = .down(VoicePickerModel.message(for: error, loadingList: true))
        }
        guard current == generation else { return }
        isChecking = false
        guard !Task.isCancelled else { return }
        status = result
        switch result {
        case .live: onLive?()
        case .down: onDown?()
        case .unknown, .notConfigured: break
        }
    }

    /// Checks now and then every `interval` until the calling task is
    /// cancelled.
    func monitor(every interval: Duration = ServerStatusModel.interval) async {
        while !Task.isCancelled {
            await check()
            try? await Task.sleep(for: interval)
        }
    }
}
