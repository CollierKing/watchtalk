import Foundation
import Observation

// MARK: - VoiceSettings

/// The agent's voice as chosen on the Watch (SPEC §6.12, §10.2): the last
/// voice list the server offered and the chosen voice's id, sent in every
/// `session.start`. Voice ids are opaque; the Watch never interprets them.
@MainActor
@Observable
final class VoiceSettings {
    /// From the latest voice list or `session.ready`; empty before the
    /// first one or when the server offers no choice.
    private(set) var voices: [VoiceOption] = []
    /// The chosen voice, or `nil` for the server's default.
    private(set) var selectedID: String?

    /// `nil` keeps everything in memory (tests and previews).
    @ObservationIgnored private let defaults: UserDefaults?

    private static let key = "voice.settings"

    private struct Stored: Codable {
        var voices: [VoiceOption]
        var selectedID: String?
    }

    init(defaults: UserDefaults? = nil) {
        self.defaults = defaults
        guard let data = defaults?.data(forKey: Self.key),
              let stored = try? JSONDecoder().decode(Stored.self, from: data)
        else { return }
        voices = stored.voices
        selectedID = stored.selectedID
    }

    var selected: VoiceOption? {
        voices.first { $0.id == selectedID }
    }

    // MARK: - Updating

    /// Records what the server offers. A choice the server does not offer
    /// becomes the voice the server uses instead.
    func remember(_ catalog: VoiceCatalog?) {
        guard let catalog else {
            // The server offers no choice; keep the choice for a server that does.
            voices = []
            save()
            return
        }
        voices = catalog.voices
        if !catalog.voices.contains(where: { $0.id == selectedID }) {
            selectedID = catalog.current
        }
        save()
    }

    func select(_ id: String) {
        guard voices.contains(where: { $0.id == id }) else { return }
        selectedID = id
        save()
    }

    private func save() {
        guard let defaults else { return }
        if let data = try? JSONEncoder().encode(Stored(voices: voices, selectedID: selectedID)) {
            defaults.set(data, forKey: Self.key)
        }
    }
}
