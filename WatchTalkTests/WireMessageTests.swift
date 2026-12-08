import Foundation
import Testing
@testable import WatchTalk

// MARK: - Helpers

private func object(_ json: String) throws -> NSDictionary {
    try #require(JSONSerialization.jsonObject(with: Data(json.utf8)) as? NSDictionary)
}

private var formats: NSDictionary {[
    "uplink": ["encoding": "pcm_s16le", "sample_rate": 16_000, "channels": 1],
    "downlink": ["encoding": "pcm_s16le", "sample_rate": 24_000, "channels": 1],
]}

// MARK: - Client messages

@Suite("Wire: client messages (SPEC 6.5)")
struct ClientMessageTests {
    @Test func sessionStartMatchesTheSpec() throws {
        let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")
        let json = ClientMessage.sessionStart(client: client, transcripts: false).encoded()
        let expected: NSDictionary = [
            "type": "session.start",
            "protocol_version": 1,
            "audio": formats,
            "client": [
                "app": "WatchTalk",
                "app_version": "0.1.0",
                "platform": "watchOS",
                "os_version": "26.5",
                "device_model": "Watch7,8",
            ],
            "options": ["transcripts": false],
        ]
        #expect(try object(json) == expected)
        #expect(json.utf8.count <= WireProtocol.maxTextByteCount)
    }

    @Test func sessionStartCarriesResumeOnlyWhenReconnecting() throws {
        let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")
        let fresh = try object(ClientMessage.sessionStart(client: client, transcripts: false).encoded())
        #expect(fresh["resume"] == nil)
        let resume = ResumeInfo(sessionId: "4b2f8a5e", token: "t0k")
        let resumed = try object(ClientMessage.sessionStart(client: client, transcripts: false, resume: resume).encoded())
        #expect(resumed["resume"] as? NSDictionary == ["session_id": "4b2f8a5e", "token": "t0k"])
    }

    @Test func sessionStartOffersCodecsInOptions() throws {
        let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")
        let start = try object(ClientMessage.sessionStart(client: client, transcripts: false, audioCodecs: ["opus"]).encoded())
        #expect(start["options"] as? NSDictionary == ["transcripts": false, "audio_codecs": ["opus"]])
        #expect(start["audio"] as? NSDictionary == formats)
    }

    @Test func sessionStartNamesAnAnsweredCall() throws {
        let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")
        let start = try object(ClientMessage.sessionStart(client: client, transcripts: false, callID: "C0FFEE").encoded())
        #expect(start["options"] as? NSDictionary == ["transcripts": false, "call_id": "C0FFEE"])
    }

    @Test(arguments: [
        (ClientMessage.SessionEndReason.userHangup, "user_hangup"),
        (.clientError, "client_error"),
    ])
    func sessionEndMatchesTheSpec(reason: ClientMessage.SessionEndReason, raw: String) throws {
        let json = ClientMessage.sessionEnd(reason: reason).encoded()
        let expected: NSDictionary = ["type": "session.end", "protocol_version": 1, "reason": raw]
        #expect(try object(json) == expected)
    }

    @Test func sessionEndCarriesCallStatsInSnakeCase() throws {
        var stats = CallStats()
        stats.readyMs = 812
        stats.downlinkPackets = 3
        stats.outputRoute = "Speaker"
        stats.firstConfigurationChangeMs = 40
        let end = try object(ClientMessage.sessionEnd(reason: .userHangup, stats: stats).encoded())
        let sent = try #require(end["stats"] as? [String: Any])
        #expect(sent["ready_ms"] as? Int == 812)
        #expect(sent["downlink_packets"] as? Int == 3)
        #expect(sent["output_route"] as? String == "Speaker")
        #expect(sent["app_active_at_end"] as? Bool == true)
        #expect(sent["first_configuration_change_ms"] as? Int == 40)
        #expect(sent.count == 36)
    }

    @Test func sessionStartNamesTheChosenVoiceInOptions() throws {
        let client = ClientInfo(app: "WatchTalk", appVersion: "0.1.0", platform: "watchOS", osVersion: "26.5", deviceModel: "Watch7,8")
        let start = try object(ClientMessage.sessionStart(client: client, transcripts: false, voice: "bm_george").encoded())
        #expect(start["options"] as? NSDictionary == ["transcripts": false, "voice": "bm_george"])
    }
}

// MARK: - Server messages

@Suite("Wire: server messages (SPEC 6.5, 6.9)")
struct ServerMessageTests {
    @Test func sessionReady() throws {
        let json = #"""
        {"type":"session.ready","protocol_version":1,"session_id":"4b2f8a5e-2f0e-4d8f-9a53-0d8c6c1f7e21",
         "audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},
                  "downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},
         "transcripts":false}
        """#
        #expect(try ServerMessage.decode(json) == .sessionReady(
            sessionID: "4b2f8a5e-2f0e-4d8f-9a53-0d8c6c1f7e21",
            audio: .version1,
            transcripts: false
        ))
    }

    @Test func sessionReadyTranscriptsDefaultToFalse() throws {
        let json = #"{"type":"session.ready","protocol_version":1,"session_id":"x","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}}}"#
        #expect(try ServerMessage.decode(json) == .sessionReady(sessionID: "x", audio: .version1, transcripts: false))
    }

    @Test func sessionReadyResumeFields() throws {
        let json = #"{"type":"session.ready","protocol_version":1,"session_id":"x","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false,"resume_token":"t0k","resumed":true}"#
        #expect(try ServerMessage.decode(json) == .sessionReady(
            sessionID: "x", audio: .version1, transcripts: false, resumeToken: "t0k", resumed: true
        ))
    }

    @Test func sessionReadyVoices() throws {
        let json = #"{"type":"session.ready","protocol_version":1,"session_id":"x","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}},"transcripts":false,"voices":[{"id":"af_heart","name":"Heart (US)"},{"id":"bm_george","name":"George (UK)"}],"voice":"bm_george","voice_changes_in_call":true}"#
        let catalog = VoiceCatalog(
            voices: [VoiceOption(id: "af_heart", name: "Heart (US)"), VoiceOption(id: "bm_george", name: "George (UK)")],
            current: "bm_george"
        )
        #expect(try ServerMessage.decode(json) == .sessionReady(sessionID: "x", audio: .version1, transcripts: false, voices: catalog))
    }

    @Test(arguments: [
        #","voices":[],"voice":"a""#,
        #","voices":[{"id":"a","name":"A"}]"#,
        #","voice":"a""#,
    ])
    func sessionReadyWithoutAUsableVoiceListHasNoChoice(fields: String) throws {
        let json = #"{"type":"session.ready","protocol_version":1,"session_id":"x","audio":{"uplink":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1},"downlink":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}}"# + fields + "}"
        #expect(try ServerMessage.decode(json) == .sessionReady(sessionID: "x", audio: .version1, transcripts: false))
    }

    @Test func agentSpeaking() throws {
        #expect(try ServerMessage.decode(#"{"type":"agent.speaking.started","protocol_version":1}"#) == .agentSpeakingStarted)
        #expect(try ServerMessage.decode(#"{"type":"agent.speaking.stopped","protocol_version":1,"reason":"completed"}"#)
            == .agentSpeakingStopped(reason: "completed"))
        #expect(try ServerMessage.decode(#"{"type":"agent.speaking.stopped","protocol_version":1,"reason":"interrupted"}"#)
            == .agentSpeakingStopped(reason: "interrupted"))
    }

    @Test func playbackClear() throws {
        #expect(try ServerMessage.decode(#"{"type":"playback.clear","protocol_version":1}"#) == .playbackClear)
    }

    @Test func transcript() throws {
        let json = #"{"type":"transcript","protocol_version":1,"role":"user","text":"What's the weather?","final":true}"#
        #expect(try ServerMessage.decode(json) == .transcript(role: "user", text: "What's the weather?", isFinal: true))
    }

    @Test(arguments: [
        ("client_requested", ServerMessage.SessionEndReason.clientRequested),
        ("agent_ended", .agentEnded),
        ("max_duration", .maxDuration),
        ("server_shutdown", .serverShutdown),
        ("error", .error),
        ("later_reason", .other("later_reason")),
    ])
    func sessionEnd(raw: String, reason: ServerMessage.SessionEndReason) throws {
        let json = #"{"type":"session.end","protocol_version":1,"reason":"\#(raw)"}"#
        #expect(try ServerMessage.decode(json) == .sessionEnd(reason: reason))
    }

    @Test func error() throws {
        let json = #"{"type":"error","protocol_version":1,"code":"provider_unavailable","message":"The speech provider did not respond.","fatal":true}"#
        #expect(try ServerMessage.decode(json)
            == .error(code: "provider_unavailable", message: "The speech provider did not respond.", fatal: true))
    }

    @Test func unknownTypeIsIgnorable() throws {
        #expect(try ServerMessage.decode(#"{"type":"agent.thinking","protocol_version":1,"x":2}"#) == .unknown(type: "agent.thinking"))
    }

    @Test func unknownFieldsAreIgnored() throws {
        #expect(try ServerMessage.decode(#"{"type":"playback.clear","protocol_version":1,"turn_id":7,"extra":{"a":[1]}}"#) == .playbackClear)
    }

    @Test(arguments: [
        "not json",
        "[1, 2]",
        #""session.ready""#,
        #"{"protocol_version":1}"#,
        #"{"type":"playback.clear"}"#,
        #"{"type":7,"protocol_version":1}"#,
    ])
    func invalidEnvelope(json: String) {
        #expect(throws: ServerMessage.DecodingError.invalidEnvelope) { try ServerMessage.decode(json) }
    }

    @Test func otherProtocolVersionIsRejected() {
        #expect(throws: ServerMessage.DecodingError.versionMismatch(2)) {
            try ServerMessage.decode(#"{"type":"playback.clear","protocol_version":2}"#)
        }
    }

    @Test(arguments: [
        #"{"type":"session.end","protocol_version":1}"#,
        #"{"type":"error","protocol_version":1,"code":"x","message":"y"}"#,
        #"{"type":"session.ready","protocol_version":1,"session_id":"x"}"#,
    ])
    func missingFieldsAreInvalid(json: String) throws {
        let type = try #require(try object(json)["type"] as? String)
        #expect(throws: ServerMessage.DecodingError.invalidFields(type: type)) { try ServerMessage.decode(json) }
    }

    @Test func sizeLimitIs16KiB() throws {
        let prefix = #"{"type":"playback.clear","protocol_version":1,"pad":""#
        let suffix = #""}"#
        let fill = WireProtocol.maxTextByteCount - prefix.utf8.count - suffix.utf8.count
        let atLimit = prefix + String(repeating: "a", count: fill) + suffix
        #expect(atLimit.utf8.count == 16_384)
        #expect(try ServerMessage.decode(atLimit) == .playbackClear)

        let overLimit = prefix + String(repeating: "a", count: fill + 1) + suffix
        #expect(throws: ServerMessage.DecodingError.tooLarge(byteCount: 16_385)) { try ServerMessage.decode(overLimit) }
    }
}

// MARK: - Failure reasons

@Suite("Call failure reasons (SPEC 4.3, 7)")
struct CallFailureTests {
    @Test func shortReasonsFromTheSpec() {
        #expect(CallFailure.serverUnreachable.message == "Server unreachable")
        #expect(CallFailure.tokenRejected.message == "Server rejected the token")
        #expect(CallFailure.agentUnavailable.message == "Agent unavailable")
        #expect(CallFailure.connectionLost.message == "Connection lost")
    }

    @Test func upgradeStatusCodes() {
        #expect(CallFailure(upgradeStatusCode: 401) == .tokenRejected)
        #expect(CallFailure(upgradeStatusCode: 403) == .tokenRejected)
        #expect(CallFailure(upgradeStatusCode: 429) == .tokenRejected)
        #expect(CallFailure(upgradeStatusCode: 502) == .serverUnreachable)
        #expect(CallFailure(upgradeStatusCode: nil) == .serverUnreachable)
    }

    @Test(arguments: [
        ("provider_unavailable", CallFailure.agentUnavailable),
        ("provider_error", .agentUnavailable),
        ("session_not_started", .incompatibleServer),
        ("unsupported_protocol_version", .incompatibleServer),
        ("unsupported_audio_format", .incompatibleServer),
        ("start_timeout", .serverError),
        ("internal_error", .serverError),
        ("future_code", .serverError),
    ])
    func serverErrorCodes(code: String, failure: CallFailure) {
        #expect(CallFailure(serverErrorCode: code) == failure)
    }
}

// MARK: - Network path

@Suite("Network path")
struct NetworkPathTests {
    @Test func callStatsCarryTheInterfaceButNoAddress() throws {
        var stats = CallStats()
        stats.record(NetworkPath(interface: "en0", addressFamily: "ipv4", interfaces: "en0,ipsec2"))
        let end = try object(ClientMessage.sessionEnd(reason: .userHangup, stats: stats).encoded())
        let sent = try #require(end["stats"] as? [String: Any])
        #expect(sent["net_interface"] as? String == "en0")
        #expect(sent["net_family"] as? String == "ipv4")
        #expect(sent["net_interfaces"] as? String == "en0,ipsec2")
        #expect(sent["net_proxy"] as? Bool == false)
    }

    @Test func anUnknownInterfaceIsSaidToBeUnknown() {
        var stats = CallStats()
        stats.record(NetworkPath(interface: nil, addressFamily: nil))
        #expect(stats.netInterface == "unknown")
    }

    @Test func loopbackOwnsTheLoopbackAddress() {
        #expect(NetworkInterfaces.name(owning: "127.0.0.1") == "lo0")
        #expect(!NetworkInterfaces.namesWithAddresses().contains("lo0"))
    }
}
