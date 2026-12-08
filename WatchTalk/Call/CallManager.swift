import AVFAudio
import CallKit
import os

// MARK: - CallManager

/// The app's one `CXProvider` and one `CXCallController` (SPEC §4.1). The
/// provider delivers its callbacks on the main queue.
final class CallManager: NSObject, CallProviding {
    weak var delegate: (any CallProviderDelegate)?

    private let provider: CXProvider
    private let controller = CXCallController()
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Call")

    override init() {
        let configuration = CXProviderConfiguration()
        configuration.supportsVideo = false
        configuration.maximumCallGroups = 1
        configuration.maximumCallsPerCallGroup = 1
        configuration.supportedHandleTypes = [.generic]
        // Recents visibility is not decided yet.
        configuration.includesCallsInRecents = false
        provider = CXProvider(configuration: configuration)
        super.init()
        provider.setDelegate(self, queue: nil)
    }

    // MARK: - Requests

    func requestStart(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void) {
        let handle = CXHandle(type: .generic, value: "WatchTalk")
        request(CXStartCallAction(call: callID, handle: handle), completion: completion)
    }

    func requestEnd(callID: UUID, completion: @escaping @MainActor ((any Error)?) -> Void) {
        request(CXEndCallAction(call: callID), completion: completion)
    }

    func requestSetMuted(callID: UUID, muted: Bool, completion: @escaping @MainActor ((any Error)?) -> Void) {
        request(CXSetMutedCallAction(call: callID, muted: muted), completion: completion)
    }

    private func request(_ action: CXAction, completion: @escaping @MainActor ((any Error)?) -> Void) {
        controller.requestTransaction(with: action) { @Sendable error in
            // Not annotated Sendable in the SDK; may run off the main queue.
            Task { @MainActor in completion(error) }
        }
    }

    // MARK: - Reports

    func reportIncoming(callID: UUID, caller: String?, completion: @escaping @MainActor ((any Error)?) -> Void) {
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: "WatchTalk")
        // Under the app's name, which watchOS shows above it.
        update.localizedCallerName = caller ?? "WatchTalk"
        update.hasVideo = false
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = false
        provider.reportNewIncomingCall(with: callID, update: update) { @Sendable error in
            // Not annotated Sendable in the SDK; may run off the main queue.
            Task { @MainActor in completion(error) }
        }
    }

    func reportConnected(callID: UUID) {
        provider.reportOutgoingCall(with: callID, connectedAt: nil)
    }

    func reportEnded(callID: UUID, reason: CallEndReason) {
        let endedReason: CXCallEndedReason = switch reason {
        case .remoteEnded: .remoteEnded
        case .unanswered: .unanswered
        }
        provider.reportCall(with: callID, endedAt: nil, reason: endedReason)
    }
}

// MARK: - CXProviderDelegate

/// Main-actor conformance: the provider calls its delegate on the main queue
/// (`setDelegate(_:queue: nil)`).
extension CallManager: @MainActor CXProviderDelegate {
    func providerDidReset(_ provider: CXProvider) {
        delegate?.callProviderDidReset()
    }

    /// SPEC §4.2 step 2: set the audio category, report connecting, fulfill.
    func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        guard delegate?.callProviderShouldStartCall(callID: action.callUUID) == true else {
            action.fail()
            return
        }
        provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: nil)
        action.fulfill()
    }

    /// SPEC §4.7: set the audio category and fulfill; the audio session
    /// activates next, as for an outgoing call.
    func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        guard delegate?.callProviderShouldAnswerCall(callID: action.callUUID) == true else {
            action.fail()
            return
        }
        action.fulfill()
    }

    /// Fulfilled only after the hang-up sequence, so the call stays active
    /// while the session ends (SPEC §4.3).
    func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        guard let delegate else {
            action.fulfill()
            return
        }
        delegate.callProviderPerformEndCall(callID: action.callUUID) {
            action.fulfill()
        }
    }

    func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        delegate?.callProviderSetMuted(callID: action.callUUID, muted: action.isMuted)
        action.fulfill()
    }

    func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
        Self.logger.error("CallKit action timed out: \(String(describing: type(of: action)), privacy: .public)")
        delegate?.callProviderTimedOut()
    }

    func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        delegate?.callProviderDidActivateAudioSession()
    }

    func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        delegate?.callProviderDidDeactivateAudioSession()
    }
}
