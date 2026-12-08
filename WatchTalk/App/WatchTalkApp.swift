import Intents
import SwiftUI
import WatchKit

// MARK: - WatchTalkApp

@main
struct WatchTalkApp: App {
    @WKApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @State private var session: SessionController
    @State private var settings: ServerSettings
    @State private var voicePicker: VoicePickerModel
    @State private var voicemail: VoicemailModel
    @State private var serverStatus: ServerStatusModel
    private let acknowledgments: AcknowledgmentStore
    private let pushRegistration: PushRegistration
    private let pushRegistry: VoIPPushRegistry
    private let alertRegistration: PushRegistration
    private let notifications: VoicemailNotificationCenter
    @Environment(\.scenePhase) private var scenePhase

    init() {
        let settings = ServerSettings()
        settings.importBuildValuesIfNeeded(from: Bundle.main.infoDictionary ?? [:])
        let voices = VoiceSettings(defaults: .standard)
        let timers = TaskTimerScheduler()
        // The acknowledgment a call plays the moment its audio starts.
        let acknowledgments = AcknowledgmentStore(
            fileURL: AcknowledgmentStore.defaultFileURL,
            configuration: { settings.configuration() },
            voiceID: { voices.selectedID }
        )
        self.acknowledgments = acknowledgments
        let session = SessionController(
            call: CallManager(),
            socket: FailoverSocket(system: AgentSocket(), direct: DirectSocket(), timers: timers),
            audio: AudioEngine(),
            timers: timers,
            clientInfo: .current(),
            voices: voices,
            failedCalls: FailedCallStore(defaults: .standard),
            acknowledgments: acknowledgments,
            openings: OpeningStore(service: VoiceService()),
            configuration: { settings.configuration() }
        )
        // Siri authorization prompt, once, right after a call ends (SPEC §10.4).
        let siri: any SiriAuthorizing = SiriAuthorization()
        let voicemail = VoicemailModel(configuration: { settings.configuration() })
        // Each waiting voicemail's call back opens with the line the server prepared.
        voicemail.onWaiting = { ids in session.prefetchOpenings(voicemailIDs: ids) }
        // Voicemail notifications (SPEC §6.14): the delegate is set at
        // launch, so a response that launched the app is delivered.
        let notifications = VoicemailNotificationCenter(
            onArrival: { voicemail.refresh() },
            onChoice: { choice in
                switch choice {
                case let .open(id): voicemail.present(voicemailID: id)
                case let .callBack(id): session.callBack(voicemailID: id)
                case .none: voicemail.refresh()
                }
            }
        )
        self.notifications = notifications
        session.onPhaseChange = { old, new in
            let siriPending = siri.status == .notDetermined
            siri.requestAfterCall(from: old, to: new)
            if VoicemailNotificationCenter.shouldAsk(from: old, to: new, siriPending: siriPending) {
                Task { await notifications.requestAuthorizationIfNeeded() }
            }
            // A call back's session deletes its voicemail (SPEC §6.14).
            switch new {
            case .idle, .failed:
                voicemail.refresh()
                // A call may have changed the voice or the server's phrase.
                acknowledgments.refresh()
            default: break
            }
        }
        session.onMissedCall = { callID, server in voicemail.reportMissed(callID: callID, server: server) }
        _session = State(initialValue: session)
        _voicemail = State(initialValue: voicemail)
        _settings = State(initialValue: settings)
        _voicePicker = State(initialValue: VoicePickerModel(voices: voices, configuration: { settings.configuration() }))
        let serverStatus = ServerStatusModel(configuration: { settings.configuration() })
        serverStatus.onLive = { session.serverAnsweredLive() }
        serverStatus.onDown = { session.noteServer(answered: false) }
        _serverStatus = State(initialValue: serverStatus)
        // Agent-initiated calls (SPEC §4.7): created at launch, so a push
        // that launched the app reaches CallKit.
        let registration = PushRegistration(configuration: { settings.configuration() })
        pushRegistration = registration
        pushRegistry = VoIPPushRegistry(
            onToken: { token in registration.update(token: token) },
            onCall: { callID, caller, completion in
                session.ring(callID: callID ?? UUID(), caller: caller, completion: completion)
            }
        )
        alertRegistration = PushRegistration(
            service: PushRegistrationService(kind: .alert),
            configuration: { settings.configuration() }
        )
    }

    var body: some Scene {
        WindowGroup {
            ContentView(
                session: session,
                settings: settings,
                voicePicker: voicePicker,
                voicemail: voicemail,
                serverStatus: serverStatus
            )
                // Siri, after the Intents extension answers `.continueInApp`.
                .onContinueUserActivity(INStartCallIntentIdentifier) { activity in
                    session.continueActivity(activity)
                }
                .task {
                    let registration = alertRegistration
                    appDelegate.onAlertToken = { token in registration.update(token: token) }
                    WKApplication.shared().registerForRemoteNotifications()
                    voicemail.refresh()
                    acknowledgments.refresh()
                }
                .onChange(of: scenePhase) { _, phase in
                    session.appBecame(active: phase == .active)
                    guard phase == .active else { return }
                    registerPushTokens()
                    voicemail.refresh()
                    acknowledgments.refresh()
                }
                .onChange(of: settings.revision) {
                    registerPushTokens()
                    voicemail.refresh()
                    acknowledgments.refresh()
                }
                .onChange(of: settings.activeRoute) {
                    registerPushTokens()
                    voicemail.refresh()
                }
                .onChange(of: session.voices.selectedID) {
                    acknowledgments.refresh()
                }
        }
    }

    private func registerPushTokens() {
        pushRegistration.registerIfNeeded()
        alertRegistration.registerIfNeeded()
    }
}
