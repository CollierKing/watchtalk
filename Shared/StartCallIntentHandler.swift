import Intents

// MARK: - StartCallIntentHandler

/// Handles Siri's `INStartCallIntent` for the `WatchTalkIntents` extension
/// (SPEC §4.6). Owner rule: Siri may only open WatchTalk and start a call. It
/// never answers or converses itself, so `handle` always returns
/// `.continueInApp` and the app places the CallKit call. Requests WatchTalk
/// cannot serve (video, emergency, voicemail) are refused during resolution.
/// Lives in `Shared/` so the app's unit tests can exercise it.
final class StartCallIntentHandler: NSObject, INStartCallIntentHandling {

    /// The handler for `intent`, or `nil` for every other intent.
    static func handler(for intent: INIntent) -> Any? {
        intent is INStartCallIntent ? StartCallIntentHandler() : nil
    }

    // MARK: - Resolve

    /// Every request is a call to the agent, whatever contact Siri heard.
    func resolveContacts(for intent: INStartCallIntent, with completion: @escaping ([INStartCallContactResolutionResult]) -> Void) {
        completion([.success(with: Self.agent)])
    }

    func resolveCallCapability(for intent: INStartCallIntent, with completion: @escaping (INStartCallCallCapabilityResolutionResult) -> Void) {
        if intent.callCapability == .videoCall {
            completion(.unsupported(forReason: .videoCallUnsupported))
        } else {
            completion(.success(with: .audioCall))
        }
    }

    func resolveDestinationType(for intent: INStartCallIntent, with completion: @escaping (INCallDestinationTypeResolutionResult) -> Void) {
        if CallLink.accepts(capability: .audioCall, destination: intent.destinationType) {
            completion(.success(with: .normal))
        } else {
            completion(.unsupported())
        }
    }

    // MARK: - Handle

    /// Always hands off to the app; the app ignores anything `CallLink`
    /// rejects. No other response code is ever returned.
    func handle(intent: INStartCallIntent, completion: @escaping (INStartCallIntentResponse) -> Void) {
        completion(INStartCallIntentResponse(code: .continueInApp, userActivity: nil))
    }

    // MARK: - Agent

    private static var agent: INPerson {
        INPerson(
            personHandle: INPersonHandle(value: "WatchTalk", type: .unknown),
            nameComponents: nil,
            displayName: "WatchTalk",
            image: nil,
            contactIdentifier: nil,
            customIdentifier: "agent"
        )
    }
}
