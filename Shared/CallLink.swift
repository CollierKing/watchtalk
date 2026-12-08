import Foundation
import Intents

// MARK: - CallLink

/// The one entry point that starts a conversation outside the app: Siri's
/// start-call activity (SPEC §4.6). The complication and Smart Stack widget
/// only open the app (owner decision 2026-12-03), so there is no deep link.
enum CallLink: Equatable, Sendable {
    case startCall

    // MARK: - Parsing

    /// Siri's start-call activity (`INStartCallIntent`, delivered after the
    /// Intents extension answers `.continueInApp`). The intent is optional:
    /// the system may deliver the activity without one.
    init?(activityType: String, intent: INIntent?) {
        guard activityType == INStartCallIntentIdentifier else { return nil }
        if let intent {
            guard let call = intent as? INStartCallIntent,
                  Self.accepts(capability: call.callCapability, destination: call.destinationType)
            else { return nil }
        }
        self = .startCall
    }

    // MARK: - Siri requests

    /// WatchTalk places audio calls to the agent only: no video, emergency,
    /// or voicemail.
    static func accepts(capability: INCallCapability, destination: INCallDestinationType) -> Bool {
        let audio = capability == .audioCall || capability == .unknown
        let destinationOK = switch destination {
        case .unknown, .normal, .redial, .callBack: true
        default: false
        }
        return audio && destinationOK
    }
}
