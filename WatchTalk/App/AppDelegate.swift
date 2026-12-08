import WatchKit
import os

// MARK: - AppDelegate

/// Receives the APNs alert token for voicemail notifications (SPEC §6.14).
/// The VoIP token comes from PushKit instead (SPEC §4.7).
final class AppDelegate: NSObject, WKApplicationDelegate {
    /// Gets each alert token; set before `registerForRemoteNotifications()`.
    var onAlertToken: (@MainActor (Data) -> Void)?
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Push")

    func didRegisterForRemoteNotifications(withDeviceToken deviceToken: Data) {
        Self.logger.info("Alert token updated")
        onAlertToken?(deviceToken)
    }

    func didFailToRegisterForRemoteNotificationsWithError(_ error: any Error) {
        Self.logger.error("Alert token registration failed: \((error as NSError).code, privacy: .public)")
    }
}
