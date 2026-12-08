import Foundation
import PushKit
import os

// MARK: - IncomingPush

/// What a VoIP push carries (SPEC §6.13): the call id the server rang, and
/// optionally what the call is about, shown as the caller.
enum IncomingPush {
    static let callIDKey = "call_id"
    static let callerKey = "caller"
    /// Longest caller shown; a longer one is ignored.
    static let maxCallerLength = 40

    /// The push's call id, or `nil` if the payload has none that is a UUID.
    static func callID(from payload: [AnyHashable: Any]) -> UUID? {
        (payload[callIDKey] as? String).flatMap(UUID.init(uuidString:))
    }

    /// The caller to show, or `nil` for none, an empty one, or a longer one.
    static func caller(from payload: [AnyHashable: Any]) -> String? {
        guard let caller = (payload[callerKey] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !caller.isEmpty, caller.count <= maxCallerLength else { return nil }
        return caller
    }
}

// MARK: - VoIPPushRegistry

/// The app's `PKPushRegistry` for `.voIP` (SPEC §4.7), created at launch so
/// a push that launched the app is delivered. Callbacks arrive on the main
/// queue. Every push goes to `onCall`, which must report it to CallKit
/// before calling the completion; the system ends apps that do not.
@MainActor
final class VoIPPushRegistry: NSObject {
    private let registry = PKPushRegistry(queue: .main)
    private let onToken: @MainActor (Data?) -> Void
    private let onCall: @MainActor (UUID?, String?, @escaping () -> Void) -> Void
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Push")

    /// `onToken` gets the current VoIP token, or `nil` once it is invalid.
    /// `onCall` gets each push's call id, its caller, and PushKit's completion.
    init(
        onToken: @escaping @MainActor (Data?) -> Void,
        onCall: @escaping @MainActor (UUID?, String?, @escaping () -> Void) -> Void
    ) {
        self.onToken = onToken
        self.onCall = onCall
        super.init()
        registry.delegate = self
        // Set last, once the delegate is in place.
        registry.desiredPushTypes = [.voIP]
    }
}

// MARK: - PKPushRegistryDelegate

/// Main-actor conformance: the registry calls its delegate on the main queue.
extension VoIPPushRegistry: @MainActor PKPushRegistryDelegate {
    func pushRegistry(_ registry: PKPushRegistry, didUpdate pushCredentials: PKPushCredentials, for type: PKPushType) {
        guard type == .voIP else { return }
        Self.logger.info("VoIP token updated")
        onToken(pushCredentials.token)
    }

    func pushRegistry(_ registry: PKPushRegistry, didInvalidatePushTokenFor type: PKPushType) {
        guard type == .voIP else { return }
        Self.logger.info("VoIP token invalidated")
        onToken(nil)
    }

    func pushRegistry(
        _ registry: PKPushRegistry,
        didReceiveIncomingPushWith payload: PKPushPayload,
        for type: PKPushType,
        completion: @escaping () -> Void
    ) {
        Self.logger.info("VoIP push received")
        let payload = payload.dictionaryPayload
        onCall(IncomingPush.callID(from: payload), IncomingPush.caller(from: payload), completion)
    }
}
