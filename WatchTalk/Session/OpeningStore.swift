import Foundation
import os

// MARK: - OpeningSource

/// What a call's prepared first line is about (SPEC §6.17): the ring
/// it answers, or the voicemail it calls back about.
enum OpeningSource: Hashable, Sendable {
    case ring(UUID)
    case voicemail(String)
}

// MARK: - OpeningServing

enum OpeningDownload: Equatable, Sendable {
    /// The line as a WAV.
    case clip(wav: Data)
    /// 202: the server is still writing or speaking it.
    case preparing
}

/// `GET /voices/{id}/opening` (SPEC §6.17), while a ring rings or between calls.
protocol OpeningServing: Sendable {
    func opening(_ source: OpeningSource, voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> OpeningDownload
}

// MARK: - OpeningStore

/// Fetches and keeps the first line the server prepared for a ring or a
/// voicemail, so the call plays it the moment its audio starts, in place of
/// the acknowledgment, before the connection is up. A ring's line is fetched
/// while it rings; a voicemail's when the app lists it and again when it is
/// called back. Kept in memory only: a line the call does not find falls
/// back to the acknowledgment, and the server plays its own copy.
@MainActor
final class OpeningStore {
    enum Timing {
        /// Wait between asks while the server prepares the line.
        static let poll: Duration = .milliseconds(500)
        /// Asks before giving up: about as long as a ring rings (SPEC §4.7).
        static let polls = 60
    }

    /// `nil` fetches nothing (tests and previews).
    private let service: (any OpeningServing)?
    private let sleep: @Sendable (Duration) async throws -> Void
    private var lines: [OpeningSource: Data] = [:]
    private var tasks: [OpeningSource: Task<Void, Never>] = [:]
    /// Called when a fetch ends, with or without a line.
    var onFetched: ((OpeningSource) -> Void)?
    /// Each ask's outcome: `true` when the server answered.
    var onServerAnswer: ((Bool) -> Void)?

    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Opening")

    init(
        service: (any OpeningServing)? = nil,
        sleep: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) }
    ) {
        self.service = service
        self.sleep = sleep
    }

    /// The line kept for `source`, as 24 kHz mono `pcm_s16le`.
    func pcm(for source: OpeningSource) -> Data? {
        lines[source]
    }

    /// Starts fetching the line for `source` in `voiceID`, unless it is kept
    /// or already being fetched. Nothing before the Watch knows its voice.
    func fetch(_ source: OpeningSource, voiceID: String?, server: ServerConfiguration) {
        guard let service, let voiceID, lines[source] == nil, tasks[source] == nil else { return }
        tasks[source] = Task { [weak self] in
            await self?.load(source, voiceID: voiceID, server: server, service: service)
            // A cancelled fetch was already removed, and may have been replaced.
            guard let self, !Task.isCancelled else { return }
            tasks[source] = nil
            onFetched?(source)
        }
    }

    /// The line for `source` is being fetched.
    func isFetching(_ source: OpeningSource) -> Bool {
        tasks[source] != nil
    }

    /// Keeps only the lines of these waiting voicemails; a ring's line is
    /// left to its call.
    func keepVoicemails(_ ids: Set<String>) {
        for source in Set(lines.keys).union(tasks.keys) {
            if case let .voicemail(id) = source, !ids.contains(id) {
                forget(source)
            }
        }
    }

    /// The call is over, or the ring went unanswered.
    func forget(_ source: OpeningSource) {
        tasks.removeValue(forKey: source)?.cancel()
        lines[source] = nil
    }

    /// Waits for every running fetch, for tests.
    func settle() async {
        while let task = tasks.values.first {
            await task.value
        }
    }

    private func load(_ source: OpeningSource, voiceID: String, server: ServerConfiguration, service: any OpeningServing) async {
        for _ in 0..<Timing.polls {
            guard !Task.isCancelled else { return }
            do throws(VoiceRequestError) {
                let download = try await service.opening(source, voiceID: voiceID, using: server)
                guard !Task.isCancelled else { return }
                onServerAnswer?(true)
                switch download {
                case let .clip(wav):
                    guard let pcm = AcknowledgmentClip.pcm(fromWAV: wav) else {
                        Self.logger.error("Opening is not a 24 kHz mono WAV")
                        return
                    }
                    guard !Task.isCancelled else { return }
                    lines[source] = pcm
                    return
                case .preparing:
                    break
                }
            } catch {
                guard !Task.isCancelled else { return }
                onServerAnswer?(error == .notFound)
                // 404: none in this voice; anything else: the call plays the acknowledgment as before.
                Self.logger.info("Opening not fetched: \(String(describing: error), privacy: .public)")
                return
            }
            do {
                try await sleep(Timing.poll)
            } catch {
                return
            }
        }
    }
}
