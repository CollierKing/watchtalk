import Foundation
import UserNotifications
import os

// MARK: - VoicemailNotification

/// The alert push the server sends after a missed ring (SPEC §6.14): a
/// one-line preview, the `voicemail` category, and the voicemail's id.
enum VoicemailNotification {
    static let category = "voicemail"
    static let playAction = "play"
    static let callBackAction = "call_back"
    static let idKey = "voicemail_id"

    /// What the wearer chose on a notification.
    enum Choice: Equatable {
        /// Tapped the notification or chose Play: show its voicemail's screen
        ///, or the waiting ones when it names none.
        case open(voicemailID: String?)
        /// Chose Call back: start the call straight away.
        case callBack(voicemailID: String)
        /// Dismissed it, or not a voicemail notification.
        case none
    }

    static func choice(action: String, category: String, userInfo: [AnyHashable: Any]) -> Choice {
        guard category == Self.category else { return .none }
        let id = (userInfo[idKey] as? String).flatMap { $0.isEmpty ? nil : $0 }
        switch action {
        case UNNotificationDefaultActionIdentifier, playAction:
            return .open(voicemailID: id)
        case callBackAction:
            guard let id else { return .open(voicemailID: nil) }
            return .callBack(voicemailID: id)
        default:
            return .none
        }
    }

    /// Play and Call back both open the app: playback needs the foreground,
    /// and a call needs CallKit. Both need the Watch unlocked: a voicemail
    /// holds the owner's words, and a call can change their data.
    static var notificationCategory: UNNotificationCategory {
        UNNotificationCategory(
            identifier: category,
            actions: [
                UNNotificationAction(
                    identifier: playAction, title: "Play", options: [.foreground, .authenticationRequired]
                ),
                UNNotificationAction(
                    identifier: callBackAction, title: "Call back", options: [.foreground, .authenticationRequired]
                ),
            ],
            intentIdentifiers: [],
            options: []
        )
    }
}

// MARK: - VoicemailNotificationCenter

/// The app's `UNUserNotificationCenter` delegate, set at launch so a
/// response that launched the app is delivered. Asks for permission once,
/// right after a call ends, like the Siri prompt (SPEC §10.4); voicemails
/// still show on the Start screen without it.
@MainActor
final class VoicemailNotificationCenter: NSObject {
    private let center: UNUserNotificationCenter
    private let onArrival: @MainActor () -> Void
    private let onChoice: @MainActor (VoicemailNotification.Choice) -> Void
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Voicemail")

    /// `onArrival` runs when a voicemail notification arrives in the
    /// foreground; `onChoice` when the wearer acts on one.
    init(
        center: UNUserNotificationCenter = .current(),
        onArrival: @escaping @MainActor () -> Void,
        onChoice: @escaping @MainActor (VoicemailNotification.Choice) -> Void
    ) {
        self.center = center
        self.onArrival = onArrival
        self.onChoice = onChoice
        super.init()
        center.setNotificationCategories([VoicemailNotification.notificationCategory])
        center.delegate = self
    }

    /// Right after a call ends (the phase returns to `idle` or `failed`
    /// from `ending` or `active`), never on app activation, where an entry
    /// point may be about to start a call. `siriPending` defers the prompt
    /// to a later call so the two system prompts never stack.
    static func shouldAsk(from old: SessionController.Phase, to new: SessionController.Phase, siriPending: Bool) -> Bool {
        guard !siriPending else { return false }
        switch (old, new) {
        case (.ending, .idle), (.ending, .failed), (.active, .idle), (.active, .failed): return true
        default: return false
        }
    }

    /// Asks for alert and sound permission if it was never asked.
    func requestAuthorizationIfNeeded() async {
        let settings = await center.notificationSettings()
        guard settings.authorizationStatus == .notDetermined else { return }
        do {
            let granted = try await center.requestAuthorization(options: [.alert, .sound])
            Self.logger.info("Notification permission granted: \(granted, privacy: .public)")
        } catch {
            Self.logger.error("Notification permission request failed: \((error as NSError).code, privacy: .public)")
        }
    }
}

// MARK: - UNUserNotificationCenterDelegate

extension VoicemailNotificationCenter: UNUserNotificationCenterDelegate {
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        let isVoicemail = notification.request.content.categoryIdentifier == VoicemailNotification.category
        if isVoicemail {
            await MainActor.run { onArrival() }
        }
        return [.banner, .sound]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let content = response.notification.request.content
        let choice = VoicemailNotification.choice(
            action: response.actionIdentifier,
            category: content.categoryIdentifier,
            userInfo: content.userInfo
        )
        Self.logger.info("Voicemail notification response: \(String(describing: choice), privacy: .public)")
        await MainActor.run { onChoice(choice) }
    }
}
