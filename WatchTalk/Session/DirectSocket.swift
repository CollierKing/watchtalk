import Foundation
import Network
import os

// MARK: - DirectSocket

/// Wire protocol v1 (SPEC §6) over a Network framework WebSocket that may
/// use only the Watch's own Wi-Fi or cellular (SPEC §9.3). Interfaces of
/// type `.other`, which include the tunnel to the paired iPhone, are
/// prohibited, so a reachable iPhone without internet cannot capture the
/// connection. TN3135 allows this only during an active CallKit call; the
/// caller opens it only then. Handlers run on the main queue. Events from a
/// connection that was closed, cancelled, or replaced are dropped.
final class DirectSocket: AgentSocketing {
    var onEvent: (@MainActor (AgentSocketEvent) -> Void)?

    private var connection: NWConnection?
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Socket")

    // MARK: - AgentSocketing

    func open(_ request: URLRequest) {
        cancel()
        guard let url = request.url else {
            onEvent?(.failed(upgradeStatusCode: nil))
            return
        }
        let webSocket = NWProtocolWebSocket.Options()
        webSocket.autoReplyPing = true
        // The largest message protocol v1 allows (SPEC §6.3).
        webSocket.maximumMessageSize = WireProtocol.maxTextByteCount
        webSocket.setAdditionalHeaders((request.allHTTPHeaderFields ?? [:]).map { (name: $0.key, value: $0.value) })
        let parameters: NWParameters = url.scheme?.lowercased() == "wss" ? .tls : .tcp
        parameters.defaultProtocolStack.applicationProtocols.insert(webSocket, at: 0)
        parameters.prohibitedInterfaceTypes = [.other]
        parameters.preferNoProxies = true

        let connection = NWConnection(to: .url(url), using: parameters)
        self.connection = connection
        connection.stateUpdateHandler = { [weak self] state in
            MainActor.assumeIsolated {
                self?.stateChanged(state, on: connection)
            }
        }
        connection.start(queue: .main)
    }

    func send(text: String) {
        send(Data(text.utf8), opcode: .text)
    }

    func send(audio: Data) {
        send(audio, opcode: .binary)
    }

    private func send(_ data: Data, opcode: NWProtocolWebSocket.Opcode) {
        guard let connection else { return }
        let metadata = NWProtocolWebSocket.Metadata(opcode: opcode)
        let context = NWConnection.ContentContext(identifier: "message", metadata: [metadata])
        connection.send(content: data, contentContext: context, isComplete: true, completion: .contentProcessed { error in
            if let error {
                Self.logger.error("Send failed: \(error.localizedDescription, privacy: .private)")
            }
        })
    }

    func sendPing() {
        guard let connection else { return }
        let metadata = NWProtocolWebSocket.Metadata(opcode: .ping)
        metadata.setPongHandler(.main) { [weak self] error in
            MainActor.assumeIsolated {
                guard let self, self.connection === connection else { return }
                if let error {
                    Self.logger.error("Ping failed: \(error.localizedDescription, privacy: .private)")
                    // The state handler reports the failure.
                } else {
                    self.onEvent?(.pong)
                }
            }
        }
        let context = NWConnection.ContentContext(identifier: "ping", metadata: [metadata])
        connection.send(content: Data(), contentContext: context, isComplete: true, completion: .idempotent)
    }

    func close(code: Int) {
        guard let connection else { return }
        let metadata = NWProtocolWebSocket.Metadata(opcode: .close)
        metadata.closeCode = UInt16(exactly: code).flatMap { try? NWProtocolWebSocket.CloseCode(rawValue: $0) }
            ?? .protocolCode(.normalClosure)
        let context = NWConnection.ContentContext(identifier: "close", metadata: [metadata])
        connection.send(content: nil, contentContext: context, isComplete: true, completion: .contentProcessed { _ in
            connection.cancel()
        })
        detach()
    }

    func cancel() {
        connection?.cancel()
        detach()
    }

    private func detach() {
        connection?.stateUpdateHandler = nil
        connection = nil
    }

    // MARK: - Connection events

    private func stateChanged(_ state: NWConnection.State, on connection: NWConnection) {
        guard self.connection === connection else { return }
        switch state {
        case .ready:
            receiveNext(on: connection)
            onEvent?(.opened)
            if let path = connection.currentPath {
                onEvent?(.path(NetworkPath(direct: path)))
            }
        case let .waiting(error):
            // Wi-Fi or cellular is not usable yet; the caller's open timeout
            // bounds the wait.
            Self.logger.info("Direct path waiting: \(Self.code(of: error), privacy: .public)")
        case let .failed(error):
            Self.logger.error("Direct path failed: \(Self.code(of: error), privacy: .public) \(error.localizedDescription, privacy: .private)")
            connection.cancel()
            detach()
            onEvent?(.failed(upgradeStatusCode: nil, errorCode: Self.code(of: error)))
        case .setup, .preparing, .cancelled:
            break
        @unknown default:
            break
        }
    }

    private func receiveNext(on connection: NWConnection) {
        connection.receiveMessage { [weak self] content, context, _, error in
            MainActor.assumeIsolated {
                self?.received(content, context, error, on: connection)
            }
        }
    }

    private func received(_ content: Data?, _ context: NWConnection.ContentContext?, _ error: NWError?, on connection: NWConnection) {
        guard self.connection === connection else { return }
        if let error {
            Self.logger.error("Receive failed: \(Self.code(of: error), privacy: .public)")
            connection.cancel()
            detach()
            onEvent?(.failed(upgradeStatusCode: nil, errorCode: Self.code(of: error)))
            return
        }
        let metadata = context?.protocolMetadata(definition: NWProtocolWebSocket.definition) as? NWProtocolWebSocket.Metadata
        switch metadata?.opcode {
        case .text:
            onEvent?(.text(String(decoding: content ?? Data(), as: UTF8.self)))
        case .binary:
            onEvent?(.binary(content ?? Data()))
        case .close:
            let code = metadata.map { Self.rawValue(of: $0.closeCode) } ?? 1005
            connection.cancel()
            detach()
            onEvent?(.closed(code: code))
            return
        default:
            break
        }
        // An earlier event may have closed or replaced the connection.
        guard self.connection === connection else { return }
        receiveNext(on: connection)
    }

    // MARK: - Codes

    private static func code(of error: NWError) -> Int {
        switch error {
        case let .posix(code): Int(code.rawValue)
        case let .dns(code): Int(code)
        case let .tls(status): Int(status)
        default: 0
        }
    }

    private static func rawValue(of code: NWProtocolWebSocket.CloseCode) -> Int {
        switch code {
        case let .protocolCode(defined): Int(defined.rawValue)
        case let .applicationCode(value), let .privateCode(value): Int(value)
        @unknown default: 1005
        }
    }
}
