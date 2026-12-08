import SwiftUI

// MARK: - VoicemailListView

/// The waiting voicemails, newest first: each row shows the first
/// line of its transcript and its age, and opens its voicemail screen.
/// After Delete there, the list shows what is left.
struct VoicemailListView: View {
    @Bindable var model: VoicemailModel
    let onCallBack: @MainActor (String) -> Void

    var body: some View {
        List(model.voicemails) { voicemail in
            Button {
                model.shownID = voicemail.id
            } label: {
                VoicemailRow(voicemail: voicemail)
            }
        }
        .navigationTitle("Voicemail")
        .navigationDestination(item: $model.shownID) { _ in
            VoicemailView(model: model, onCallBack: onCallBack)
        }
    }
}

// MARK: - VoicemailRow

/// One voicemail in the list: its transcript's first line and its age.
struct VoicemailRow: View {
    let voicemail: Voicemail

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(voicemail.transcript)
                .lineLimit(1)
            if let createdAt = voicemail.createdAt {
                Text(createdAt, format: .relative(presentation: .named))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
    }
}

// MARK: - Previews

#Preview("Row") {
    List {
        VoicemailRow(voicemail: Voicemail(
            id: "vm-1", transcript: "You haven't logged lunch yet. Call me back when you can.",
            createdAt: .now.addingTimeInterval(-600), hasAudio: true
        ))
        VoicemailRow(voicemail: Voicemail(
            id: "vm-2", transcript: "It's been three days since your last workout.",
            createdAt: .now.addingTimeInterval(-7200), hasAudio: false
        ))
    }
}
