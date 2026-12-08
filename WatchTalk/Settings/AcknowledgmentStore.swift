import Foundation
import os

// MARK: - AcknowledgmentClip

/// The server's acknowledgment ("Hail, my lord") in one voice, kept on
/// the Watch so a call can play it the moment its audio starts, before the
/// connection is up (SPEC §6.12).
struct AcknowledgmentClip: Codable, Equatable, Sendable {
    let voiceID: String
    /// The server's `ETag`, sent back as `If-None-Match`.
    let etag: String
    /// 24 kHz mono `pcm_s16le`, the downlink format (SPEC §5.4).
    let pcm: Data

    /// The samples of a 24 kHz mono 16-bit PCM WAV; `nil` for anything else.
    static func pcm(fromWAV wav: Data) -> Data? {
        let bytes = [UInt8](wav)
        guard bytes.count >= 12,
              bytes[0..<4] == Array("RIFF".utf8)[...],
              bytes[8..<12] == Array("WAVE".utf8)[...] else { return nil }
        func uint(_ offset: Int, _ size: Int) -> Int {
            (0..<size).reduce(0) { $0 | Int(bytes[offset + $1]) << (8 * $1) }
        }
        var offset = 12
        var formatOK = false
        while offset + 8 <= bytes.count {
            let id = String(decoding: bytes[offset..<offset + 4], as: UTF8.self)
            let size = uint(offset + 4, 4)
            let body = offset + 8
            guard body + size <= bytes.count else { return nil }
            switch id {
            case "fmt " where size >= 16:
                let format = WireAudioFormat.downlink
                formatOK = uint(body, 2) == 1
                    && uint(body + 2, 2) == format.channelCount
                    && uint(body + 4, 4) == format.sampleRate
                    && uint(body + 14, 2) == 16
            case "data":
                guard formatOK, size > 0, size % WireAudioFormat.bytesPerSample == 0 else { return nil }
                return Data(bytes[body..<body + size])
            default:
                break
            }
            offset = body + size + size % 2
        }
        return nil
    }
}

// MARK: - AcknowledgmentServing

enum AcknowledgmentDownload: Equatable, Sendable {
    /// A new clip: the WAV and its `ETag`.
    case clip(wav: Data, etag: String)
    /// 304: the kept clip is current.
    case unchanged
}

/// `GET /voices/{id}/acknowledgment` (SPEC §6.12), between calls.
protocol AcknowledgmentServing: Sendable {
    func acknowledgment(_ voiceID: String, etag: String?, using server: ServerConfiguration) async throws(VoiceRequestError) -> AcknowledgmentDownload
}

// MARK: - AcknowledgmentStore

/// Keeps the acknowledgment clip in the voice the next call uses, and
/// refreshes it between calls: at launch, on foreground, after each call,
/// and when the server or the voice changes. The server says 404 when calls
/// start without one, and the clip is dropped; any other failure keeps it.
@MainActor
final class AcknowledgmentStore {
    private(set) var clip: AcknowledgmentClip?

    private let fileURL: URL?
    private let service: any AcknowledgmentServing
    private let configuration: @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError>
    private let voiceID: @MainActor () -> String?
    /// The running refresh, for tests to await.
    private(set) var refreshTask: Task<Void, Never>?
    private var refreshAgain = false
    /// Each refresh's outcome: `true` when the server answered.
    var onServerAnswer: ((Bool) -> Void)?

    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Acknowledgment")

    /// The default file, in Application Support.
    static var defaultFileURL: URL? {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?
            .appending(path: "acknowledgment.plist")
    }

    /// `fileURL` `nil` keeps the clip in memory only (tests and previews).
    init(
        fileURL: URL? = nil,
        service: any AcknowledgmentServing = VoiceService(),
        configuration: @escaping @MainActor () -> Result<ServerConfiguration, ServerConfiguration.LoadError> = { .failure(.missingURL) },
        voiceID: @escaping @MainActor () -> String? = { nil }
    ) {
        self.fileURL = fileURL
        self.service = service
        self.configuration = configuration
        self.voiceID = voiceID
        if let fileURL, let data = try? Data(contentsOf: fileURL) {
            clip = try? PropertyListDecoder().decode(AcknowledgmentClip.self, from: data)
        }
    }

    /// The clip to play for a call in `voiceID`, or `nil`: none kept for it.
    func pcm(for voiceID: String?) -> Data? {
        guard let clip, let voiceID, clip.voiceID == voiceID else { return nil }
        return clip.pcm
    }

    // MARK: - Refreshing

    /// Starts a refresh, or one more after the running one.
    func refresh() {
        guard refreshTask == nil else {
            refreshAgain = true
            return
        }
        refreshTask = Task { [weak self] in
            await self?.load()
            guard let self else { return }
            refreshTask = nil
            if refreshAgain {
                refreshAgain = false
                refresh()
            }
        }
    }

    private func load() async {
        // A Watch that has not learned its voice yet (no call so far) keeps nothing.
        guard case let .success(server) = configuration(), let voiceID = voiceID() else { return }
        let kept = clip?.voiceID == voiceID ? clip : nil
        do {
            let download = try await service.acknowledgment(voiceID, etag: kept?.etag, using: server)
            onServerAnswer?(true)
            switch download {
            case .unchanged:
                break
            case let .clip(wav, etag):
                guard let pcm = AcknowledgmentClip.pcm(fromWAV: wav) else {
                    Self.logger.error("Acknowledgment is not a 24 kHz mono WAV")
                    return
                }
                save(AcknowledgmentClip(voiceID: voiceID, etag: etag, pcm: pcm))
            }
        } catch .notFound {
            onServerAnswer?(true)
            save(nil)
        } catch {
            onServerAnswer?(false)
            Self.logger.info("Acknowledgment not refreshed: \(String(describing: error), privacy: .public)")
        }
    }

    private func save(_ clip: AcknowledgmentClip?) {
        guard clip != self.clip else { return }
        self.clip = clip
        guard let fileURL else { return }
        do {
            if let clip {
                try FileManager.default.createDirectory(at: fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                try PropertyListEncoder().encode(clip).write(to: fileURL, options: .atomic)
            } else if FileManager.default.fileExists(atPath: fileURL.path) {
                try FileManager.default.removeItem(at: fileURL)
            }
        } catch {
            Self.logger.error("Acknowledgment not saved: \(error.localizedDescription, privacy: .private)")
        }
    }
}
