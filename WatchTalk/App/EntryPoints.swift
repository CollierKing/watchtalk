import Foundation
import os

// MARK: - Entry points

/// Siri (SPEC §4.6) resolves to a `CallLink` and starts a call exactly as
/// Start does, so the call still goes through CallKit and the socket still
/// waits for `provider(_:didActivate:)`. A link during a call is ignored by
/// `start()`. The complication and Smart Stack widget only open the app.
extension SessionController {
    private nonisolated static let entryLogger = Logger(subsystem: "WatchTalk", category: "EntryPoint")

    /// A user activity, such as Siri's `INStartCallIntent`.
    func continueActivity(_ activity: NSUserActivity) {
        guard let link = CallLink(activityType: activity.activityType, intent: activity.interaction?.intent) else {
            Self.entryLogger.info("Ignored activity \(activity.activityType, privacy: .public)")
            return
        }
        open(link)
    }

    func open(_ link: CallLink) {
        switch link {
        case .startCall:
            Self.entryLogger.info("Start call from entry point")
            start()
        }
    }
}
