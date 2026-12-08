import Foundation

// MARK: - CallEndReason

/// How the Watch reports a call that it ends itself (SPEC §4.3). A failed
/// call is reported as `remoteEnded` too: watchOS answers `.failed` with its
/// own "Call failed" screen, which stays up for about 30 s and whose call
/// back button does nothing. The app shows the reason instead.
enum CallEndReason: Equatable, Sendable {
    case remoteEnded
    /// An incoming call (SPEC §4.7) that rang out or could not be taken.
    case unanswered
}

// MARK: - CallProviding

/// The app's single CallKit provider and call controller (SPEC §4.1),
/// behind a protocol so the call state machine is testable without CallKit.
@MainActor
protocol CallProviding: AnyObject {
    var delegate: (any CallProviderDelegate)? { get set }

    /// Requests a `CXStartCallAction`. `completion` gets the transaction
    /// error, if any.
    func requestStart(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void)
    /// Requests a `CXEndCallAction`.
    func requestEnd(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void)
    /// Requests a `CXSetMutedCallAction`.
    func requestSetMuted(callID: UUID, muted: Bool, completion: @escaping @MainActor ((any Error)?) -> Void)

    /// `reportNewIncomingCall(with:update:completion:)` for a VoIP push
    /// (SPEC §4.7), showing `caller` under the app's name, or "WatchTalk".
    /// `completion` gets CallKit's error, if it refused the call.
    func reportIncoming(callID: UUID, caller: String?, completion: @escaping @MainActor ((any Error)?) -> Void)

    /// `reportOutgoingCall(with:connectedAt:)`.
    func reportConnected(callID: UUID)
    /// `reportCall(with:endedAt:reason:)` for a call the Watch ends itself.
    func reportEnded(callID: UUID, reason: CallEndReason)
}

// MARK: - CallProviderDelegate

/// CallKit provider callbacks, translated to CallKit-free calls.
@MainActor
protocol CallProviderDelegate: AnyObject {
    /// `perform(CXStartCallAction)`: configure the audio session category.
    /// Returning `false` fails the action.
    func callProviderShouldStartCall(callID: UUID) -> Bool
    /// `perform(CXAnswerCallAction)`: configure the audio session category
    /// for an incoming call (SPEC §4.7). Returning `false` fails the action.
    func callProviderShouldAnswerCall(callID: UUID) -> Bool
    /// `provider(_:didActivate:)`.
    func callProviderDidActivateAudioSession()
    /// `provider(_:didDeactivate:)`.
    func callProviderDidDeactivateAudioSession()
    /// `perform(CXEndCallAction)`: run the hang-up sequence, then call
    /// `completion`, which fulfills the action (SPEC §4.3).
    func callProviderPerformEndCall(callID: UUID, completion: @escaping @MainActor () -> Void)
    /// `perform(CXSetMutedCallAction)`.
    func callProviderSetMuted(callID: UUID, muted: Bool)
    /// `providerDidReset(_:)`: tear everything down; no actions to fulfill.
    func callProviderDidReset()
    /// `provider(_:timedOutPerforming:)`: recorded in the call's trail.
    func callProviderTimedOut()
}
