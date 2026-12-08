import Intents

// MARK: - IntentHandler

/// The Intents extension's principal class (SPEC §4.6). It supports only
/// `INStartCallIntent`, handled by `StartCallIntentHandler` in `Shared/`,
/// which always hands off to the app with `.continueInApp`.
final class IntentHandler: INExtension {
    override func handler(for intent: INIntent) -> Any? {
        StartCallIntentHandler.handler(for: intent)
    }
}
