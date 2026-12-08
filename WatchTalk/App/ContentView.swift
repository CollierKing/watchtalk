import SwiftUI

// MARK: - ContentView

/// Start screen and call screen (SPEC §4.4), driven by the session, with
/// the server settings one tap away while no call is running (§10.2).
struct ContentView: View {
    let session: SessionController
    let settings: ServerSettings
    let voicePicker: VoicePickerModel
    @Bindable var voicemail: VoicemailModel
    let serverStatus: ServerStatusModel

    @State private var showsSettings = false
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        NavigationStack {
            CallScreen(
                phase: session.phase,
                isMuted: session.isMuted,
                failureDetail: session.failureDetail,
                onStart: session.start,
                onEnd: session.end,
                onToggleMute: session.toggleMute,
                voicemailCount: voicemail.voicemails.count,
                onOpenVoicemail: voicemail.openFromStart,
                serverStatus: serverStatus.status
            )
            .toolbar {
                if canEditSettings {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Settings", systemImage: "gearshape") { showsSettings = true }
                    }
                }
            }
            .navigationDestination(isPresented: $showsSettings) {
                SettingsView(settings: settings, voicePicker: voicePicker)
            }
            // SPEC §6.14: from the Start screen's row or a notification; the
            // list when the row opens more than one.
            .navigationDestination(isPresented: $voicemail.isPresented) {
                if voicemail.showsList {
                    VoicemailListView(model: voicemail, onCallBack: session.callBack(voicemailID:))
                } else {
                    VoicemailView(model: voicemail, onCallBack: session.callBack(voicemailID:))
                }
            }
        }
        // A call started from Siri or the complication shows the call screen.
        .onChange(of: canEditSettings) { _, canEdit in
            if !canEdit {
                showsSettings = false
                voicemail.isPresented = false
            }
        }
        // SPEC §6.15: only while Start shows and the app is active; a new
        // call, route or saved setting restarts the check.
        .task(id: statusCheck) {
            guard statusCheck.runs else { return }
            await serverStatus.monitor()
        }
    }

    private var statusCheck: StatusCheck {
        StatusCheck(
            runs: canEditSettings && scenePhase == .active,
            route: settings.activeRoute,
            revision: settings.revision
        )
    }

    private var canEditSettings: Bool {
        switch session.phase {
        case .idle, .failed: true
        default: false
        }
    }

    /// What restarts the server check.
    private struct StatusCheck: Equatable {
        let runs: Bool
        let route: ServerRoute
        let revision: Int
    }
}

// MARK: - CallScreen

/// One screen per call state: Start (with the last failure's short reason),
/// progress while the call starts, and status, mute, and end during a call.
struct CallScreen: View {
    let phase: SessionController.Phase
    let isMuted: Bool
    var failureDetail: String?
    let onStart: @MainActor () -> Void
    let onEnd: @MainActor () -> Void
    let onToggleMute: @MainActor () -> Void
    /// Voicemails waiting (SPEC §6.14): a row above Start opens them.
    var voicemailCount = 0
    var onOpenVoicemail: @MainActor () -> Void = {}
    /// The server dot under Start (SPEC §6.15); `nil` hides it.
    var serverStatus: ServerStatusModel.Status?

    var body: some View {
        VStack(spacing: 10) {
            switch phase {
            case .idle:
                voicemailRow
                startButton
                serverRow
            case let .failed(failure):
                Text(failure.message)
                    .font(.footnote)
                    .foregroundStyle(.red)
                    .multilineTextAlignment(.center)
                if let failureDetail {
                    Text(failureDetail)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                voicemailRow
                startButton
                serverRow
            case .ringing:
                progress("Incoming call…")
                endButton
            case .starting:
                progress("Starting…")
                endButton
            case .connecting:
                progress("Connecting…")
                endButton
            case let .active(activity):
                status(activity)
                HStack {
                    muteButton
                    endButton
                }
            case .ending:
                progress("Ending…")
            }
        }
        .padding()
    }

    // MARK: - Parts

    /// "1 voicemail", "3 voicemails".
    static func voicemailRowTitle(_ count: Int) -> String {
        count == 1 ? "1 voicemail" : "\(count) voicemails"
    }

    @ViewBuilder
    private var voicemailRow: some View {
        if voicemailCount > 0 {
            Button(action: onOpenVoicemail) {
                HStack {
                    Image(systemName: "recordingtape")
                    Text(Self.voicemailRowTitle(voicemailCount))
                    Spacer()
                    Image(systemName: "chevron.right")
                        .foregroundStyle(.secondary)
                }
                .font(.footnote)
            }
            .buttonStyle(.borderless)
        }
    }

    @ViewBuilder
    private var serverRow: some View {
        if let serverStatus {
            ServerStatusRow(status: serverStatus)
        }
    }

    private var startButton: some View {
        Button("Start", systemImage: "phone.fill", action: onStart)
            .tint(.green)
    }

    private var endButton: some View {
        Button("End", systemImage: "phone.down.fill", role: .destructive, action: onEnd)
            .labelStyle(.iconOnly)
            .tint(.red)
    }

    private var muteButton: some View {
        Button(isMuted ? "Unmute" : "Mute", systemImage: isMuted ? "mic.slash.fill" : "mic.fill", action: onToggleMute)
            .labelStyle(.iconOnly)
            .tint(isMuted ? .orange : nil)
    }

    private func progress(_ title: String) -> some View {
        VStack(spacing: 6) {
            ProgressView()
            Text(title)
        }
    }

    private func status(_ activity: SessionController.Activity) -> some View {
        let isSpeaking = activity == .agentSpeaking
        return VStack(spacing: 6) {
            if activity == .reconnecting {
                ProgressView()
                Text("Reconnecting…")
            } else {
                Image(systemName: isSpeaking ? "waveform" : "ear")
                    .font(.title2)
                    .symbolEffect(.variableColor.iterative, isActive: isSpeaking)
                Text(isSpeaking ? "Agent speaking" : "Listening")
            }
            if isMuted {
                Text("Muted")
                    .font(.footnote)
                    .foregroundStyle(.orange)
            }
        }
    }
}

// MARK: - ServerStatusRow

/// A dot and a short line under Start: green when the server answers, red
/// with the reason when it does not, grey before the first answer.
struct ServerStatusRow: View {
    let status: ServerStatusModel.Status

    var body: some View {
        HStack(spacing: 5) {
            Circle()
                .fill(color)
                .frame(width: 7, height: 7)
            Text(text)
                .lineLimit(2)
        }
        .font(.caption2)
        .foregroundStyle(.secondary)
        .multilineTextAlignment(.center)
        .accessibilityElement(children: .combine)
    }

    private var color: Color {
        switch status {
        case .live: .green
        case .down: .red
        case .unknown, .notConfigured: .gray
        }
    }

    private var text: String {
        switch status {
        case .live: "Server live"
        case let .down(reason): reason
        case .unknown: "Checking server…"
        case .notConfigured: CallFailure.notConfigured.message
        }
    }
}

// MARK: - Previews

#Preview("Idle") {
    CallScreen(phase: .idle, isMuted: false, onStart: {}, onEnd: {}, onToggleMute: {}, serverStatus: .live)
}

#Preview("Server down") {
    CallScreen(phase: .idle, isMuted: false, onStart: {}, onEnd: {}, onToggleMute: {}, serverStatus: .down("Server error (HTTP 530)"))
}

#Preview("Voicemail waiting") {
    CallScreen(phase: .idle, isMuted: false, onStart: {}, onEnd: {}, onToggleMute: {}, voicemailCount: 1)
}

#Preview("Voicemails waiting") {
    CallScreen(phase: .idle, isMuted: false, onStart: {}, onEnd: {}, onToggleMute: {}, voicemailCount: 3)
}

#Preview("Failed") {
    CallScreen(phase: .failed(.serverUnreachable), isMuted: false, failureDetail: "Error -1001", onStart: {}, onEnd: {}, onToggleMute: {})
}

#Preview("Agent speaking") {
    CallScreen(phase: .active(.agentSpeaking), isMuted: true, onStart: {}, onEnd: {}, onToggleMute: {})
}

#Preview("Reconnecting") {
    CallScreen(phase: .active(.reconnecting), isMuted: false, onStart: {}, onEnd: {}, onToggleMute: {})
}
