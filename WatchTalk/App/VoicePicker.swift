import SwiftUI

// MARK: - VoicePicker

/// The server's voices with the chosen one checked (SPEC §6.12). A tap
/// chooses the voice for the next call and plays a sample of it, so the
/// list stays open for comparing.
struct VoicePicker: View {
    let model: VoicePickerModel

    var body: some View {
        List {
            if model.voices.voices.isEmpty {
                if model.isLoadingList {
                    ProgressView("Loading voices…")
                } else {
                    Text(model.message ?? "No voices yet")
                        .foregroundStyle(.secondary)
                }
            } else {
                Section {
                    ForEach(model.voices.voices) { voice in
                        Button {
                            model.choose(voice.id)
                        } label: {
                            HStack {
                                Text(voice.name)
                                Spacer()
                                if model.loadingID == voice.id {
                                    ProgressView()
                                        .frame(width: 20)
                                } else if voice.id == model.voices.selectedID {
                                    Image(systemName: "checkmark")
                                        .foregroundStyle(.tint)
                                        .accessibilityLabel("Selected")
                                }
                            }
                        }
                    }
                } footer: {
                    if let message = model.message {
                        Text(message).foregroundStyle(.red)
                    } else {
                        Text("Tap a voice to hear it. The next call uses the checked voice.")
                    }
                }
            }
        }
        .navigationTitle("Voice")
        .task { await model.refresh() }
        .onDisappear { model.stop() }
    }
}

// MARK: - Previews

#if DEBUG
private struct PreviewVoiceService: VoiceServing {
    func voices(using server: ServerConfiguration) async throws(VoiceRequestError) -> VoiceList {
        VoiceList(voices: [VoiceOption(id: "a", name: "Heart (US)"), VoiceOption(id: "b", name: "George (UK)")], voice: "a", samples: true)
    }

    func sample(_ voiceID: String, using server: ServerConfiguration) async throws(VoiceRequestError) -> Data {
        throw .notFound
    }
}

@MainActor
private func previewModel() -> VoicePickerModel {
    VoicePickerModel(
        voices: VoiceSettings(),
        configuration: { .success(ServerConfiguration(url: URL(string: "wss://example.com/ws")!, token: "t")) },
        service: PreviewVoiceService()
    )
}

#Preview("Voices") {
    NavigationStack { VoicePicker(model: previewModel()) }
}
#endif
