import Foundation
import os

// MARK: - AgentSocket

/// `URLSessionWebSocketTask` client for wire protocol v1 (SPEC §6). The
/// session delivers delegate callbacks on the main queue. Events from a task
/// that was closed, cancelled, or replaced are dropped.
final class AgentSocket: NSObject, AgentSocketing {
    var onEvent: (@MainActor (AgentSocketEvent) -> Void)?

    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private var receiveLoop: Task<Void, Never>?
    private var request: URLRequest?
    private var probe: URLSessionTask?
    private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "Socket")

    // MARK: - AgentSocketing

    func open(_ request: URLRequest) {
        cancel()
        let session = self.session ?? URLSession(
            configuration: .ephemeral,
            delegate: self,
            delegateQueue: .main
        )
        self.session = session
        let task = session.webSocketTask(with: request)
        // The largest message protocol v1 allows (SPEC §6.3); anything
        // bigger fails the task.
        task.maximumMessageSize = WireProtocol.maxTextByteCount
        self.task = task
        self.request = request
        task.resume()
    }

    /// `GET /healthz` on the same server and session, so its metrics show
    /// which network the call is using (`path`).
    private func probePath() {
        guard let request, let url = request.url,
              var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return }
        components.scheme = components.scheme == "ws" ? "http" : "https"
        components.path = "/healthz"
        components.query = nil
        guard let probeURL = components.url, let session else { return }
        var probeRequest = request
        probeRequest.url = probeURL
        probeRequest.httpMethod = "GET"
        let probe = session.dataTask(with: probeRequest)
        self.probe = probe
        probe.resume()
    }

    func send(text: String) {
        send(.string(text))
    }

    func send(audio: Data) {
        send(.data(audio))
    }

    private func send(_ message: URLSessionWebSocketTask.Message) {
        task?.send(message) { error in
            if let error {
                Self.logger.error("Send failed: \(error.localizedDescription, privacy: .private)")
            }
        }
    }

    func sendPing() {
        guard let task else { return }
        task.sendPing { [weak self] error in
            Task { @MainActor in
                guard let self, self.task === task else { return }
                if let error {
                    Self.logger.error("Ping failed: \(error.localizedDescription, privacy: .private)")
                    // The task's completion reports the failure.
                } else {
                    self.onEvent?(.pong)
                }
            }
        }
    }

    func close(code: Int) {
        let closeCode = URLSessionWebSocketTask.CloseCode(rawValue: code) ?? .normalClosure
        task?.cancel(with: closeCode, reason: nil)
        detach()
    }

    func cancel() {
        task?.cancel()
        detach()
    }

    private func detach() {
        task = nil
        probe?.cancel()
        probe = nil
        receiveLoop?.cancel()
        receiveLoop = nil
    }

    // MARK: - Receiving

    private func startReceiving(on task: URLSessionWebSocketTask) {
        receiveLoop = Task { [weak self] in
            while !Task.isCancelled {
                let message: URLSessionWebSocketTask.Message
                do {
                    message = try await task.receive()
                } catch {
                    // The delegate reports the close or failure.
                    return
                }
                guard let self, self.task === task else { return }
                switch message {
                case let .string(text): onEvent?(.text(text))
                case let .data(data): onEvent?(.binary(data))
                @unknown default: break
                }
            }
        }
    }

    // MARK: - Delegate events

    private func taskOpened(_ task: URLSessionWebSocketTask) {
        guard self.task === task else { return }
        startReceiving(on: task)
        onEvent?(.opened)
        probePath()
    }

    private func taskMetrics(_ task: URLSessionTask, _ metrics: URLSessionTaskMetrics) {
        guard let probe, probe === task, self.task != nil else { return }
        self.probe = nil
        onEvent?(.path(NetworkPath(metrics)))
    }

    private func taskClosed(_ task: URLSessionWebSocketTask, code: Int) {
        guard self.task === task else { return }
        detach()
        onEvent?(.closed(code: code))
    }

    private func taskFailed(_ task: URLSessionTask, errorCode: Int?) {
        guard self.task === task else { return }
        let statusCode = (task.response as? HTTPURLResponse)?.statusCode
        detach()
        onEvent?(.failed(upgradeStatusCode: statusCode, errorCode: errorCode))
    }
}

// MARK: - URLSessionWebSocketDelegate

/// URLSession delegates must be `Sendable`, so the conformance is
/// nonisolated; the session's delegate queue is `.main`.
extension AgentSocket: URLSessionWebSocketDelegate {
    nonisolated func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        MainActor.assumeIsolated {
            taskOpened(webSocketTask)
        }
    }

    nonisolated func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        MainActor.assumeIsolated {
            taskClosed(webSocketTask, code: closeCode.rawValue)
        }
    }

    nonisolated func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
        MainActor.assumeIsolated {
            taskMetrics(task, metrics)
        }
    }

    nonisolated func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: (any Error)?) {
        let code = (error as NSError?)?.code
        if let error {
            let nsError = error as NSError
            Self.logger.error("Socket task failed: \(nsError.domain, privacy: .public) \(nsError.code, privacy: .public) \(error.localizedDescription, privacy: .private)")
        }
        MainActor.assumeIsolated {
            taskFailed(task, errorCode: code)
        }
    }
}
