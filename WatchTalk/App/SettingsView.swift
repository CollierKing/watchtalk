import SwiftUI

// MARK: - SettingsView

/// Server settings (SPEC §10.2): the active route, each route's details,
/// and the agent's voice. Reached from the start screen only, never during
/// a call.
struct SettingsView: View {
    let settings: ServerSettings
    let voicePicker: VoicePickerModel

    var body: some View {
        List {
            Picker("Route", selection: activeRoute) {
                ForEach(ServerRoute.allCases) { route in
                    Text(route.title).tag(route)
                }
            }
            Section("Servers") {
                ForEach(ServerRoute.allCases) { route in
                    NavigationLink {
                        RouteEditor(route: route, settings: settings)
                    } label: {
                        VStack(alignment: .leading) {
                            Text(route.title)
                            Text(settings.isConfigured(route) ? "Set" : "Not set")
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            Section("Agent") {
                NavigationLink {
                    VoicePicker(model: voicePicker)
                } label: {
                    VStack(alignment: .leading) {
                        Text("Voice")
                        Text(voicePicker.voices.selected?.name ?? "Server default")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    }
                }
            }
            Section("About") {
                LabeledContent("Version", value: Self.version)
            }
        }
        .navigationTitle("Settings")
    }

    /// Marketing version and build number, for example "0.1.0 (13)".
    static var version: String {
        let info = Bundle.main.infoDictionary ?? [:]
        let marketing = info["CFBundleShortVersionString"] as? String ?? "?"
        let build = info["CFBundleVersion"] as? String ?? "?"
        return "\(marketing) (\(build))"
    }

    private var activeRoute: Binding<ServerRoute> {
        Binding(get: { settings.activeRoute }, set: { settings.setActiveRoute($0) })
    }
}

// MARK: - RouteEditor

/// One route's URL, token, and (tunnel only) Access values. Long values can
/// be typed on the paired iPhone, which watchOS offers for Watch text fields.
struct RouteEditor: View {
    let route: ServerRoute
    let settings: ServerSettings

    @State private var details = RouteDetails()
    @State private var error: ServerConfiguration.LoadError?
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        Form {
            TextField("Server URL", text: $details.url)
                .textContentType(.URL)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            SecureField("Token", text: $details.token)
            if route.usesAccess {
                SecureField("Access client ID", text: $details.accessClientID)
                SecureField("Access client secret", text: $details.accessClientSecret)
            }
            if let error {
                Text(error.message)
                    .font(.footnote)
                    .foregroundStyle(.red)
            }
            Button("Save") {
                error = settings.save(details, for: route)
                if error == nil { dismiss() }
            }
        }
        .navigationTitle(route.title)
        .onAppear { details = settings.details(for: route) }
    }
}

// MARK: - Validation messages

extension ServerConfiguration.LoadError {
    var message: String {
        switch self {
        case .missingURL: "Enter the server URL"
        case .invalidURL: "The URL must start with wss://"
        case .missingToken: "Enter the token"
        case .incompleteAccessToken: "Enter both Access values, or neither"
        }
    }
}

// MARK: - Previews

#if DEBUG
private final class PreviewSecrets: SecretStoring {
    private var values: [String: String] = [:]
    func secret(for key: String) -> String? { values[key] }
    func setSecret(_ value: String?, for key: String) { values[key] = value }
}

@MainActor
private func previewSettings() -> ServerSettings {
    let defaults = UserDefaults(suiteName: "WatchTalk.preview")!
    defaults.removePersistentDomain(forName: "WatchTalk.preview")
    let settings = ServerSettings(defaults: defaults, secrets: PreviewSecrets())
    settings.save(RouteDetails(url: "wss://mac.tailnet.ts.net:8443/ws", token: "token"), for: .tailnet)
    return settings
}

#Preview("Settings") {
    let settings = previewSettings()
    NavigationStack {
        SettingsView(settings: settings, voicePicker: VoicePickerModel(voices: VoiceSettings(), configuration: { settings.configuration() }))
    }
}

#Preview("Tunnel editor") {
    NavigationStack { RouteEditor(route: .tunnel, settings: previewSettings()) }
}
#endif
