# WatchTalk — Voice Conversations with an AI Agent on Apple Watch

**Status:** Implementation specification  
**Platform:** watchOS 26+, watch-only (no iOS companion)  
**Language:** Swift 6 (Watch app), Python (server)  
**UI Framework:** SwiftUI  
**Distribution:** Xcode development builds and TestFlight internal testing  
**Backend:** Pipecat server in `server/`, reached over `wss://`  
**Primary objective:** Low-latency, interruptible spoken conversations with an AI agent from the Watch, with no iOS companion app and no iPhone in the network path. The target route is the Watch straight to the server over the internet (section 9); the paired iPhone route (section 9.2) also works.

---

## 1. Overview

WatchTalk lets the wearer tap Start on the Watch and talk to an AI agent,
including talking over it to interrupt a reply (barge-in). The Watch holds a
CallKit call open for the whole conversation, because that is the only state
in which watchOS lets a third-party app use a WebSocket (section 3). During
the call it streams microphone audio to a server and plays the agent's audio
back.

The server owns the model provider. Changing from a speech-to-speech model to
an STT -> LLM -> TTS pipeline, or between vendors, is a server configuration
change and never requires a Watch app update.

The Watch app must not require:

- An iOS companion app
- Third-party Swift dependencies
- Any provider API key on the Watch
- App Store publication or review

Non-goals for Phase 1: agent-initiated calls (section 4.7), Siri and watch-face entry
points, multi-user accounts, and production hosting of the server.

---

## 2. Architecture

```text
[Watch: CallKit call + AVAudioEngine] <-wss audio-> [Pipecat server] -> [any provider]
```

```text
WatchTalk (watchOS)
    │
    ├── CallManager            CXProvider + CXCallController (one each)
    │
    ├── AudioEngine            AVAudioSession + AVAudioEngine, voice processing
    │     ├── Mic tap -> convert to uplink format (§5.3)
    │     └── AVAudioPlayerNode <- convert from downlink format (§5.4)
    │
    ├── FailoverSocket         Opens on two paths, keeps the first to open (§9.3)
    │     ├── AgentSocket      URLSessionWebSocketTask, system path (§6)
    │     └── DirectSocket     NWConnection WebSocket, Watch Wi-Fi/LTE only
    │
    └── SessionController      Call state machine tying the three together
          │
          │ wss:// + Authorization: Bearer <token>
          ▼
Pipecat server (server/)
    │
    ├── WebSocket transport + WatchTalk serializer (§6)
    ├── VAD / turn detection / interruption handling
    └── Profile (§8): local models on the host
          └── Pipeline: STT -> LLM -> TTS
```

Responsibilities are split so that each side can be built and tested alone
against this specification:

| Concern | Owner |
| --- | --- |
| Call lifecycle, audio session, echo cancellation | Watch |
| Converting mic audio to the uplink format; resampling downlink audio for playback | Watch |
| Voice activity detection, end-of-turn detection, deciding when the user interrupted | Server |
| Model selection, prompts, voices | Server |
| Telling the Watch to drop queued agent audio | Server (`playback.clear`) |

The Watch does no voice activity detection of its own. It streams audio
continuously while unmuted and reacts to server control messages.

---

## 3. The TN3135 Networking Constraint

[TN3135: Low-level networking on watchOS](https://developer.apple.com/documentation/technotes/tn3135-low-level-networking-on-watchos)
restricts low-level networking, which includes `URLSessionWebSocketTask` and
the Network framework, to a few situations. The one WatchTalk relies on is an
app that is in an active CallKit VoIP call. Outside those situations a
connection attempt does not fail outright; it waits indefinitely (the
connection reports `.waiting` with `ENETDOWN`).

Rules that follow from this:

1. The Watch opens the WebSocket only after CallKit reports the call's audio
   session as active (`provider(_:didActivate:)`, section 4).
2. The Watch closes the WebSocket (or cancels a connection still being
   opened) when the call ends, and never attempts a
   connection outside a call, including for health checks or prefetching.
   The Start screen's server dot (section 6.15) is a data task under rule 3,
   not a WebSocket.
3. Anything the Watch needs outside a call (for example registering a VoIP
   push token) uses ordinary `URLSession` data tasks, which TN3135
   does not restrict.
4. The Watch Simulator always allows low-level networking, so it cannot
   confirm that the app obeys this rule. It is verified only on a physical
   Watch (section 11).

---

## 4. CallKit Call Lifecycle

### 4.1 Objects

- Exactly one `CXProvider` for the app's lifetime, configured with
  `supportsVideo = false`, `maximumCallGroups = 1`,
  `maximumCallsPerCallGroup = 1`, and `supportedHandleTypes = [.generic]`.
  Whether calls appear in the system Recents list (`includesCallsInRecents`)
  is decided in Phase 1 sets it to `false`.
- One `CXCallController` for requesting actions.
- The provider delegate and the call state live in `CallManager`, behind a
  protocol so the state machine is testable without CallKit.

### 4.2 Outgoing call (Phase 1)

```text
[Start] -> CXStartCallAction -> didActivate(audioSession) -> open wss -> stream PCM both ways -> end call -> close wss
```

1. Start tapped: create a call UUID and request a `CXStartCallAction` with a
   `CXHandle(type: .generic, value: "WatchTalk")`.
2. `provider(_:perform: CXStartCallAction)`: configure the audio session
   category (section 5.1), call `provider.reportOutgoingCall(with:startedConnectingAt:)`,
   then `action.fulfill()`.
3. `provider(_:didActivate:)`: the system has activated the audio session.
   Only now: start `AVAudioEngine`, open the WebSocket, and send
   `session.start` (section 6.6).
4. On `session.ready`: call `reportOutgoingCall(with:connectedAt:)` and start
   sending mic audio. The UI shows "Listening".
5. Conversation runs until the user taps End, the system ends the call, or
   either side ends the session.

### 4.3 Ending

| Trigger | Watch behavior | CallKit report |
| --- | --- | --- |
| User taps End | Request `CXEndCallAction`; `perform(CXEndCallAction)` runs the hang-up sequence below | `action.fulfill()` as the sequence's last step |
| System ends the call (another call, Siri, crown) | `perform(CXEndCallAction)` runs the hang-up sequence below | `action.fulfill()` as the sequence's last step |
| Server sends `session.end` with a non-error reason | Stop audio, close socket | `reportCall(with:endedAt:reason: .remoteEnded)` |
| Server `error` with `fatal: true`, connect or ready timeout, HTTP 401, or an unexpected close or failed ping before `session.ready` | Stop audio, close socket, show a short reason. The first connection is opened once more within the call first when it timed out, failed with no HTTP status, closed before `session.ready`, or got a fatal `start_timeout`. When the Watch refuses the socket as offline (`URLError` -1009) it is opened again every 0.75 s, up to 8 times: watchOS can let a call's socket through a moment after its audio starts (TN3135), as on a call back made just after a voicemail played | `reportCall(with:endedAt:reason: .remoteEnded)` (see below) |
| Unexpected close or failed ping during `active` | Reconnect within the call (section 6.11); end as failed ("Connection lost") only if no reconnect succeeds within 20 s, or at once if the server named no `resume_token` | none while reconnecting; `.remoteEnded` if it gives up |
| `provider(_:didDeactivate:)` while the session is still running | Treat as a failure | `reportCall(with:endedAt:reason: .remoteEnded)` |
| `providerDidReset(_:)` | Tear down audio and socket immediately | none (the system already ended the call) |

After any of these the app returns to the start screen. A failed call shows
its short reason (for example "Server unreachable", "Server rejected the
token", "Agent unavailable") until the next Start, or, for "Server
unreachable" and "Server rejected the token", until the server dot's check
answers live (section 6.15).

A failed call is reported to CallKit as `.remoteEnded`, never `.failed`:
watchOS answers `.failed` with its own "Call failed" screen, which covers
the app for about 30 s and whose call back button does nothing (device test D15d). `.remoteEnded` returns to the app at once.

**Hang-up sequence.** `perform(CXEndCallAction)` runs these steps in order
and fulfills the action only at the end, so the call is still active (and
the socket still permitted under TN3135) while the session ends:

When the sequence starts, cancel the section 4.5 timers (socket open,
`session.ready`, pong) so none of them can fail a call that is ending.

1. Stop the audio engine. No further uplink audio is sent.
2. If the socket is open, send `session.end` with `reason: "user_hangup"`.
3. Wait for the server's `session.end` or its close, whichever comes first,
   for at most 1 s.
4. Cancel the socket task: close it with code `1000` if it is open,
   otherwise call `cancel()` on it so a connection still being opened stops.
5. Call `action.fulfill()`.

The handshake is best effort. The Watch never waits longer than 1 s and
fulfills the action whatever the outcome; if the socket never opened, steps
2–3 are skipped. The server must not depend on receiving `session.end`
(section 6.10).

### 4.4 Call states

```text
idle -> starting -> connecting -> active(listening | agentSpeaking | reconnecting) -> ending -> idle
                \_____________\_______________________________________________/-> failed(reason) -> idle
idle -> ringing -> (answer) starting -> ...      ringing -> (decline, 30 s) -> idle   (section 4.7)
```

| State | Entered when | UI |
| --- | --- | --- |
| `idle` | App launch, or a call has fully ended | Start button, with a voicemail row above it while one is waiting (section 6.14) and the server dot below it (section 6.15) |
| `ringing` | A VoIP push was reported to CallKit (section 4.7) | "Incoming call…", end (the system's incoming-call screen covers it) |
| `starting` | `CXStartCallAction` requested | "Starting…" |
| `connecting` | Audio session activated; socket opening, `session.start` sent | "Connecting…" |
| `active(listening)` | `session.ready`, or `agent.speaking.stopped` | "Listening", mute, end |
| `active(agentSpeaking)` | `agent.speaking.started` | "Agent speaking", mute, end |
| `active(reconnecting)` | The connection dropped during `active` (section 6.11) | "Reconnecting…", mute, end |
| `ending` | End requested by either side | "Ending…" |
| `failed(reason)` | Any failure in section 4.3 | Short reason, voicemail row (section 6.14), Start button, server dot (section 6.15) |

Mute is a flag within `active`, not a state (section 6.4).

### 4.5 Timeouts

| Step | Limit | On expiry |
| --- | --- | --- |
| Audio session activation after `CXStartCallAction` | 10 s | End the call as failed |
| WebSocket open: from `task.resume()` until the upgrade completes (`urlSession(_:webSocketTask:didOpenWithProtocol:)`) | 5 s | Open the first connection once more (section 4.3), then end the call as failed ("Server unreachable"). This also bounds the `.waiting` state described in section 3. |
| `session.ready`: from sending `session.start` | 12 s | End the call as failed ("Agent unavailable"). Longer than the server's 10 s limit (section 6.7 rule 2), so a conforming server always fits. |
| Pong after a ping | 5 s | Before `session.ready`, end the call as failed ("Connection lost"). During `active`, reconnect (section 6.11) |
| Reconnecting: from the drop until a reopened connection's `session.ready` | 20 s | End the call as failed ("Connection lost"). Each attempt also has the socket-open and `session.ready` limits above; a failed attempt is retried after 0, 0.5, 1, 2, then every 4 s |
| Server `session.end` or close after the Watch sent `session.end` | 1 s | Close with `1000` and fulfill the end action (section 4.3) |

### 4.6 Entry points (Phase 2)

Siri starts a conversation without opening the app first: it only asks the
app to start a call, which then follows section 4.2 from step 1, exactly as
if Start were tapped. A complication and a Smart Stack widget open the app
on its Start screen and never start a call (owner decision 2026-12-03: a
call that started whenever the app was opened was unwanted).

```text
[Siri] -> Intents extension -> INStartCallIntent activity -> CallLink.startCall -> Start
[Complication / Smart Stack] -> app opens -> Start screen
```

- **No deep link.** The app handles no URL. `CallLink` in `Shared/` maps
  Siri's activity to a start and is compiled into the app and both
  extensions.
- **Siri.** watchOS has no in-app intent dispatch, so the `WatchTalkIntents`
  Intents extension handles `INStartCallIntent` (with
  `StartCallIntentHandler` in `Shared/`). It resolves any contact to the
  agent, accepts audio calls (unknown, normal, redial, or call-back
  destinations), refuses video, emergency, and voicemail during resolution,
  and answers `.continueInApp`. It never places the call. The app receives
  the `INStartCallIntent` user activity and maps it to `CallLink.startCall`.
- **Owner rule: Siri only starts a call.** Siri may open WatchTalk and start
  a call, nothing else; it must not compete with the agent. `handle` always
  returns `.continueInApp` (never a response that lets Siri complete the
  request or speak content), `IntentsSupported` lists only
  `INStartCallIntent`, and the app adds no in-app intent handling, App
  Intents, or App Shortcuts. Tests enforce all three.
- **Complication and Smart Stack.** The `WatchTalkWidgets` widget extension
  offers one static widget in the `accessoryCircular`, `accessoryCorner`,
  `accessoryInline`, and `accessoryRectangular` families. All four are
  complications; `accessoryRectangular` is the Smart Stack widget. Tapping
  it opens the app, with no URL. It shows no data and provides no
  relevance clues, so it appears in the Smart Stack where the wearer adds
  or pins it.
- **One call at a time.** An entry point starts a call only from `idle` or
  `failed`, like Start. During a call it is ignored, so no entry point ever
  starts a second call, opens a socket, or starts audio outside the CallKit
  flow (section 3).

### 4.7 Incoming calls

The agent can call the Watch, for example for a scheduled check-in. The
server sends a PushKit VoIP push through APNs (section 6.13); watchOS
delivers it to the Watch directly, without the iPhone, and the app reports
it to CallKit, which rings with the system's full-screen incoming-call UI.

```text
[server] -> APNs VoIP push -> [Watch PushKit] -> reportNewIncomingCall -> ring -> answer -> didActivate -> open wss
```

1. At launch the app creates one `PKPushRegistry` on the main queue with
   `desiredPushTypes = [.voIP]`, so a push that launched the app is
   delivered. Each new token goes to the active server (section 6.13).
2. Every push is reported to CallKit at once with
   `reportNewIncomingCall(with:update:completion:)` (handle "WatchTalk", caller
   name the push's `caller` or "WatchTalk", audio only, no hold, grouping, or
   DTMF), and PushKit's
   completion runs after CallKit answers. The system terminates an app that
   receives a VoIP push and reports no call, so there is no push that only
   carries data. The call UUID is the push's `call_id`, or a new UUID if the
   payload has none.
3. A push that arrives while a call is starting, ringing, or running, or
   while no valid server is configured, is still reported and then ended at
   once with `reportCall(with:endedAt:reason: .unanswered)`; the running
   call is untouched. The server also refuses to ring during a session
   (section 6.13).
4. `ringing` lasts until the wearer answers or declines, or 30 s pass; then
   the call ends as `.unanswered` and the app returns to `idle`. Declining
   performs `CXEndCallAction`, which runs the hang-up sequence (section 4.3)
   with no audio and no socket. A decline, a ring-out, and a ring CallKit
   refuses (for example Do Not Disturb) are each reported to the server
   that rang with `POST /calls/{call_id}/missed` (section 6.14); a push the
   Watch ends because it is busy or has no server (step 3) is not.
5. `provider(_:perform: CXAnswerCallAction)`: configure the audio session
   category (section 5.1), check microphone permission (denied ends the call
   as failed), then `action.fulfill()`. The call continues from section 4.2
   step 3 with the same timeouts: the socket opens only after
   `provider(_:didActivate:)`. `session.start` names the push's call id in
   `options.call_id` (section 6.5), so the agent speaks first. CallKit
   already counts an answered call as connected, so `session.ready` sends no
   `reportOutgoingCall(with:connectedAt:)`.
6. From then on, mute, reconnecting, and every ending in section 4.3 work as
   for an outgoing call.

---

## 5. Audio

### 5.1 Audio session

In `perform(CXStartCallAction)`, before activation:

```swift
try AVAudioSession.sharedInstance().setCategory(.playAndRecord, mode: .voiceChat)
```

CallKit activates and deactivates the session; the app never calls
`setActive(_:)` itself. This follows Apple's Speakerbox sample, which has a
watchOS target.

### 5.2 Engine and echo cancellation

In `provider(_:didActivate:)`:

1. Create the `AVAudioEngine`, then call
   `engine.inputNode.setVoiceProcessingEnabled(true)` before starting it.
   Voice processing gives acoustic echo cancellation, so the agent's voice
   from the Watch speaker does not reach the server as user speech and cause
   a false interruption. Enabling it on the input node also enables it on
   the output node, and it can only be changed while the engine is stopped.
2. Attach an `AVAudioPlayerNode`, connect it to `mainMixerNode`, and start
   the engine.
3. Install a tap on `inputNode` using its output format.

On `AVAudioEngineConfigurationChange` (a route change, or the change seen
137-554 ms into every call on the test Watch): stop the player node,
reconnect it to `mainMixerNode`, reinstall the tap, then start the engine
and the player. Calling `play()` on a player that still reports playing
does nothing; such a player can keep rendering without ever taking its
scheduled buffers, which left whole calls silent. Audio scheduled at
that moment is dropped.

Once a second during a call, if scheduled audio was waiting at the last
check and none has finished playing since, restart the graph the same way,
at most 3 times per call.

When the call ends: remove the tap, stop the player node and the engine.

### 5.3 Uplink (Watch -> server)

| Property | Value |
| --- | --- |
| Encoding | PCM, signed 16-bit integer, little-endian (`pcm_s16le`) |
| Sample rate | 16 000 Hz |
| Channels | 1 (mono) |
| Frame length | exactly 20 ms = 320 samples = 640 bytes |

The tap delivers buffers in the input node's format (typically 32-bit float
at a hardware rate). The Watch converts them with `AVAudioConverter` to the
uplink format, accumulates the result, and sends one binary WebSocket message
per complete 640-byte frame. A partial frame left at the end of the call is
discarded.

### 5.4 Downlink (server -> Watch)

| Property | Value |
| --- | --- |
| Encoding | PCM, signed 16-bit integer, little-endian (`pcm_s16le`) |
| Sample rate | 24 000 Hz |
| Channels | 1 (mono) |
| Frame length | server SHOULD send 20–40 ms (960–1 920 bytes); any valid frame up to 100 ms (4 800 bytes) is accepted |

The Watch wraps each received frame in an `AVAudioPCMBuffer` in the downlink
format, converts it with `AVAudioConverter` to the player node's output
format, and schedules it on the `AVAudioPlayerNode` in arrival order. The
Watch may hold up to 60 ms of audio before starting playback of a turn to
absorb network jitter; the exact value is tuned on real hardware.

On `playback.clear` the Watch calls `playerNode.stop()` (which drops every
scheduled buffer), discards any jitter-buffered and partially converted audio,
resets the converter, and calls `playerNode.play()` again so the next turn can
be scheduled (section 6.8).

### 5.5 Formats in code

`WatchTalk/Protocol/WireAudioFormat.swift` defines both formats and the frame
size rules, and is covered by `WatchTalkTests/WireAudioFormatTests.swift`.
Server and Watch must agree with section 6.4; the Swift type is the Watch's
copy of that table.

### 5.6 Opus

PCM costs about 256 kbit/s up and 384 kbit/s down. Opus carries the same
audio in about a tenth of that, which matters on LTE and lossy Wi-Fi
(section 9.1). It is negotiated per session; PCM stays the default and is
always supported.

```text
Watch mic -> PCM 16 kHz -> Opus 20 ms -wss-> server: decode -> PCM 16 kHz -> pipeline
pipeline -> PCM 24 kHz -> Opus 20 ms -wss-> Watch: decode -> PCM 24 kHz -> player
```

| Property | Uplink | Downlink |
| --- | --- | --- |
| Encoding | `opus` | `opus` |
| Sample rate | 16 000 Hz | 24 000 Hz |
| Packet | 20 ms, one per binary message | 20 ms, one per binary message |
| Bit rate | 24 kbit/s (Watch) | 32 kbit/s (server) |

- **Negotiation.** `session.start` still requests the PCM formats in
  `audio`, so a server without Opus answers as before, and offers Opus in
  `options.audio_codecs: ["opus"]`. A server that uses Opus answers with the
  Opus formats in `session.ready.audio`. The Watch uses whatever
  `session.ready` names; a format it did not offer is
  `incompatibleServer`. `WATCHTALK_AUDIO_CODECS` (default `opus,pcm_s16le`)
  sets the server's choice; `pcm_s16le` alone turns Opus off.
- **Packets.** Raw Opus packets (RFC 6716), no Ogg container and no length
  prefix: the WebSocket message is the packet. Section 6.3's byte limits
  still apply; Opus packets need not have an even length.
- **Watch.** `AVAudioConverter` encodes and decodes (`WatchTalk/Audio/OpusCodec.swift`).
  The Watch offers Opus only if it can create both converters. The decoder
  is reset on `playback.clear`.
- **Server.** PyAV's libopus (`server/watchtalk_server/codec.py`). Its decoder
  yields 48 kHz; since a 16 or 24 kHz stream has no content above that
  rate's Nyquist frequency, the server keeps every third or second sample.
  The last packet of a turn is padded with silence to 20 ms.
- **Resume.** A resumed session keeps its codec; both sides start new
  encoder and decoder state on the new connection (section 6.11).
- Both implementations decode each other's packets: test fixtures hold a
  tone encoded by each (`WatchTalkTests/Fixtures/`, `server/tests/fixtures/`).

---

## 6. WebSocket Wire Protocol (version 1)

This section is normative for both the server and the Watch client
. "MUST", "SHOULD", and "MAY" are used as in RFC 2119.

### 6.1 Transport

- One WebSocket connection per call. A connection carries exactly one
  session; a new call opens a new connection. After a network change the
  Watch opens another connection within the same call and resumes the
  session on it (section 6.11).
- The Watch connects to the configured server URL verbatim. It MUST use the
  `wss` scheme, except that `ws` is allowed for loopback hosts during
  Simulator development. The server serves the protocol at path `/ws`, so a
  typical URL is `wss://agent.example.com/ws`.
- No WebSocket subprotocol and no extensions (in particular no
  `permessage-deflate` requirement; PCM compresses poorly and adds latency).
- The upgrade request carries `Authorization: Bearer <token>` (section 7).
  The token is never placed in the URL.

### 6.2 Message kinds

| WebSocket frame | Meaning |
| --- | --- |
| Binary | Raw audio (section 6.4). No header, no length prefix, no timestamps. |
| Text | One JSON control message (section 6.5), UTF-8, a single JSON object. |
| Ping / pong | Keepalive (section 6.9). |
| Close | End of connection (section 6.10). |

### 6.3 Size limits

| Message | Maximum |
| --- | --- |
| Uplink binary | 3 200 bytes (100 ms at 16 kHz) |
| Downlink binary | 4 800 bytes (100 ms at 24 kHz) |
| Text, either direction | 16 384 bytes |

A receiver that gets a larger message closes with code `1009`.

### 6.4 Audio frames

- Uplink binary frames are in the section 5.3 format and downlink binary
  frames in the section 5.4 format, or both are Opus packets when the
  session negotiated Opus (section 5.6).
- Every PCM binary frame MUST hold a whole number of 16-bit samples (an
  even, non-zero byte count) within the size limit; an Opus packet MUST be
  non-empty and within the limit. A receiver drops an invalid frame and
  logs its length only; it does not close the connection.
- The Watch MUST NOT send audio before it has received `session.ready`. The
  server silently drops audio that arrives before it has sent
  `session.ready`.
- The Watch sends audio continuously while unmuted, including silence. While
  muted it sends no binary frames at all; it does not substitute silence and
  sends no message to say it is muted. The server MUST NOT treat a gap in
  uplink audio as an error or as the end of the session.
- The server MUST treat an uplink gap longer than 200 ms as silence for turn
  detection, so a mute or a network stall during user speech ends the user's
  turn as if the user had stopped talking.
- The server sends downlink audio only inside an agent turn: after
  `agent.speaking.started` and before the matching `agent.speaking.stopped`
  or `playback.clear` (section 6.8).
- The server MUST send downlink audio at about real time, never more than
  about 100 ms of audio ahead of the turn's playback position. This keeps
  `agent.speaking.stopped` close to the end of audible playback and keeps
  little audio buffered on the Watch, so `playback.clear` stays effective.

### 6.5 Control message envelope

Every text message is a JSON object with these fields:

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | string | yes | Message type, lowercase, dot-separated |
| `protocol_version` | integer | yes | `1` for this specification |

Other fields depend on `type`. Field names are `snake_case`. Timestamps,
where present, are RFC 3339 strings in UTC.

#### Client -> server

**`session.start`** — first message the Watch sends, immediately after the
socket opens.

```json
{
  "type": "session.start",
  "protocol_version": 1,
  "audio": {
    "uplink":   { "encoding": "pcm_s16le", "sample_rate": 16000, "channels": 1 },
    "downlink": { "encoding": "pcm_s16le", "sample_rate": 24000, "channels": 1 }
  },
  "client": {
    "app": "WatchTalk",
    "app_version": "0.1.0",
    "platform": "watchOS",
    "os_version": "26.5",
    "device_model": "Watch7,8"
  },
  "options": {
    "transcripts": false
  }
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `audio.uplink`, `audio.downlink` | yes | MUST equal the section 5.3 and 5.4 formats in version 1 |
| `client.*` | yes | Informational; the server may log them. No user identity. |
| `options.transcripts` | no | Default `false`. Requests `transcript` messages (section 6.5, server). |
| `options.audio_codecs` | no | Codecs the client can use besides PCM, best first; `["opus"]` today (section 5.6). At most 8 names of at most 32 characters; otherwise `invalid_message`. |
| `options.call_id` | no | The `call_id` of the VoIP push this call answers (section 4.7). A string of 1 to 64 characters; otherwise `invalid_message`. When it names a ring the server sent within the last 60 s, the agent speaks first: the acknowledgment (section 8.7 rule 9) when it is on, then, for a ring sent with a reason, the LLM's line saying why it called; without the acknowledgment the LLM's line alone, as with `greeting` (section 8.3). The session is logged with `origin: "ring"`; any other value is ignored. Each ring is answered once. |
| `options.voicemail_id` | no | The voicemail a call back continues (section 6.14). A string of 1 to 64 characters; otherwise `invalid_message`. Sent only in a call's first `session.start`, never with `resume`. When it names the waiting voicemail, the server seeds the agent's context with it and the agent speaks first with one short line acknowledging its message; any other value starts a normal session. Ignored when `options.call_id` names a ring. |
| `options.acknowledged` | no | `true` when the Watch already played the acknowledgment it keeps (section 6.12) as the call's audio started; otherwise omitted. Default `false`; a non-boolean is `invalid_message`. The server then plays no clip of its own and treats the call as acknowledged: no greeting, and a ring's or call back's opening line does not greet again (section 8.7 rule 9). Sent only in a call's first `session.start`, never with `resume`. |
| `options.opening_played` | no | `true` when the Watch played the first line the server prepared for the ring it answers or the voicemail it calls back about (section 6.17), in place of the acknowledgment; otherwise omitted. Default `false`; a non-boolean is `invalid_message`. Ignored on a call with no ring reason or voicemail. The server then speaks nothing to open the call and puts the line in the agent's context as its turn. Sent only in a call's first `session.start`, never with `resume`. |
| `options.voice` | no | A voice id from an earlier `session.ready`. A string of 1 to 64 characters; otherwise `invalid_message`. An id the server does not offer gets the default voice; the call does not fail. Ignored when the session is resumed (it keeps its voice). |
| `resume` | no | Sent only when reconnecting: `{ "session_id": ..., "token": ... }` from the latest `session.ready` (section 6.11). Each value at most 128 characters; otherwise `invalid_message`. |

**`voice.set`** — change the agent's voice during the call. Sent only
after `session.ready` with `voice_changes_in_call: true`. The Watch app does
not send it: during a call the system call screen covers the app, so its
voice choice is made between calls (section 6.12).

```json
{ "type": "voice.set", "protocol_version": 1, "voice": "bm_george", "preview": true }
```

| Field | Required | Notes |
| --- | --- | --- |
| `voice` | yes | An id from `session.ready.voices`. Any other id gets a non-fatal `invalid_message` and changes nothing. |
| `preview` | no | Default `false`. When `true`, the agent speaks a short fixed sample line in the new voice as a turn of its own: an open agent turn is interrupted first (rule 4 of section 6.7), and the preview turn is interrupted by barge-in like any other. The sample is not added to the conversation. |

Without a preview, the next sentence the agent synthesizes uses the new
voice; sentences already synthesized keep the old one. The voice stays for
the rest of the session, including after a resume (section 6.11). A
`voice.set` from a session whose server offers no voices, or does not allow
changes in a call, gets a non-fatal `unexpected_message`.

**`session.end`** — the Watch is ending the conversation.

```json
{ "type": "session.end", "protocol_version": 1, "reason": "user_hangup" }
```

`reason` is one of `user_hangup` (End tapped or the system ended the call)
or `client_error` (the Watch hit a local failure such as an audio engine
error). The Watch sends no binary frames after `session.end`.

Optional `stats`: the Watch's content-free counters for the call (section
8.4), for example `{"ready_ms": 812, "downlink_packets": 250,
"buffers_scheduled": 248, "output_route": "Speaker"}`. At most 48 entries;
each key is snake_case, at most 40 characters, and each value a number, a
boolean, or a string of at most 64 characters. A server keeps the field
only if all of it is valid, and never rejects the message because of it.

The Watch's `stats` include `trail`, the call's timeline: one letter
per event followed by tenths of a second since the call began, for example
`t0s1a8o8u14r29`, ending in `+` once 64 characters are used. The letters
are `t` tap, `i` ring, `n` answer, `s` start action, `S` start refused,
`a` audio activated, `p` prepared first line handed to the engine (section
6.17), `h` kept acknowledgment handed to the engine (section
6.12), `o` socket opened, `u` upgraded, `R` first connection
retried, `r` `session.ready`, `l` connection lost, `x` socket failed, `c`
socket closed by the server, `f` failed, `e` end action, `d` audio
deactivated, `z` provider reset, `k` CallKit action timed out, `b` and `g`
app left or returned to the foreground, `L` app launched, and `E` End
tapped in the app (an `e` without an `E` before it was ended by the system). A call that
failed cannot send its own; the Watch keeps the latest such call (across
launches) and reports it in the next `session.end` as `prev_failure` (the
failure and its detail), `prev_trail`, `prev_after` (events from the
failure until the next call began, timed from the failure), `prev_age_s`
and `prev_count` (failed calls since the last report). A start that
CallKit refuses (`S`) reports `callFailed: <error domain> <code>`.

#### Server -> client

**`session.ready`** — the provider pipeline is ready and audio may flow.

```json
{
  "type": "session.ready",
  "protocol_version": 1,
  "session_id": "4b2f8a5e-2f0e-4d8f-9a53-0d8c6c1f7e21",
  "audio": {
    "uplink":   { "encoding": "pcm_s16le", "sample_rate": 16000, "channels": 1 },
    "downlink": { "encoding": "pcm_s16le", "sample_rate": 24000, "channels": 1 }
  },
  "transcripts": false,
  "resume_token": "example-resume-token",
  "resumed": false
}
```

| Field | Notes |
| --- | --- |
| `session_id` | Server-generated UUID, used to correlate logs and to name the session in `session.start.resume`. |
| `audio` | The formats in effect: the PCM formats of the request, or the Opus formats when the client offered Opus and the server uses it (section 5.6). |
| `transcripts` | Whether `transcript` messages will be sent. `false` unless the client asked and the server allows it (section 8.4). |
| `resume_token` | Optional. A secret for resuming this session on a new connection (section 6.11), replaced by every `session.ready`. Absent from a server that cannot resume; the Watch then ends the call on a drop. Never logged by either side. |
| `resumed` | Optional, default `false`. `true` when this connection continues the session named in `session.start.resume`. |
| `voices` | Optional. The voices the client may choose from, each `{"id": ..., "name": ...}`: an opaque id of at most 64 characters and a display name of at most 64. Absent when the profile offers no voice choice (section 8.3). |
| `voice` | Present with `voices`: the id of the voice in use. |
| `voice_changes_in_call` | Present with `voices`: whether `voice.set` works in this session. `false` for a profile that fixes the voice at session start (none); the client then applies a choice on the next call. |

It never names the provider or model. Voice ids are opaque: the client
shows `name`, sends `id` back, and never interprets either, so changing the
TTS backend needs no Watch change.

**`agent.speaking.started`** — the agent starts a turn. Sent before the
turn's first downlink audio frame.

```json
{ "type": "agent.speaking.started", "protocol_version": 1 }
```

**`agent.speaking.stopped`** — the server has sent the last audio frame of
the turn. The Watch may still be playing buffered audio.

```json
{ "type": "agent.speaking.stopped", "protocol_version": 1, "reason": "completed" }
```

`reason` is `completed` (the agent finished) or `interrupted` (the user
barged in; preceded by `playback.clear` when any audio of the turn was sent,
per section 6.7 rule 4).

**`playback.clear`** — the user interrupted. The Watch MUST immediately stop
and discard all agent audio it has queued or is playing (section 5.4).

```json
{ "type": "playback.clear", "protocol_version": 1 }
```

**`transcript`** — optional, only when `session.ready.transcripts` is `true`.
The Watch MAY display it and MUST NOT log it.

```json
{ "type": "transcript", "protocol_version": 1, "role": "user", "text": "What's the weather?", "final": true }
```

`role` is `user` or `agent`. `final: false` marks an interim result that a
later message with the same role replaces.

**`session.end`** — the server is ending the session.

```json
{ "type": "session.end", "protocol_version": 1, "reason": "max_duration" }
```

| `reason` | Meaning | Watch reports call as |
| --- | --- | --- |
| `client_requested` | Reply to the Watch's `session.end` | (already ending) |
| `agent_ended` | The agent ended the conversation (for example said goodbye) | `.remoteEnded` |
| `max_duration` | Session reached the server's duration limit | `.remoteEnded` |
| `server_shutdown` | Server is stopping | `.remoteEnded` |
| `error` | Follows a fatal `error` message | failed (`.remoteEnded`, section 4.3) |

**`error`**

```json
{
  "type": "error",
  "protocol_version": 1,
  "code": "provider_unavailable",
  "message": "The speech provider did not respond.",
  "fatal": true
}
```

| `code` | `fatal` | Meaning | Close code |
| --- | --- | --- | --- |
| `invalid_message` | no | A text message was not a JSON object, lacked `type` or `protocol_version`, or had invalid fields | — |
| `unexpected_message` | no | A known message arrived in the wrong state (for example a second `session.start`) | — |
| `session_not_started` | yes | The first text message was not `session.start` | `1002` |
| `unsupported_protocol_version` | yes | `session.start.protocol_version` is not `1` | `4001` |
| `unsupported_audio_format` | yes | Requested formats differ from section 5.3 / 5.4 | `4002` |
| `start_timeout` | yes | No `session.start` within 5 s of the upgrade | `4008` |
| `provider_unavailable` | yes | The provider could not be reached or rejected the server's credentials | `1011` |
| `provider_error` | yes | The provider failed during the session | `1011` |
| `internal_error` | yes | Any other server failure | `1011` |

`message` is short, human-readable, safe to show on the Watch, and never
contains provider keys, tokens, prompts, or transcripts. A fatal `error` is
always followed by `session.end` with `reason: "error"` and then a close with
the listed code. A non-fatal `error` changes nothing else.

### 6.6 Session sequence

```text
Watch                                   Server
  | -- HTTP upgrade + Bearer token -------> |   401 here if the token is wrong (§7)
  | <------------------------- 101 -------- |
  | -- session.start ---------------------> |
  | <----------------------- session.ready  |
  | == uplink audio (640 B / 20 ms) ======> |
  | <---------------- agent.speaking.started|
  | <================= downlink audio ===== |
  | == user talks over the agent =========> |
  | <---------------------- playback.clear  |
  | <-- agent.speaking.stopped(interrupted) |
  | <---------------- agent.speaking.started|   reply to the interruption
  | <================= downlink audio ===== |
  | <-- agent.speaking.stopped(completed) - |
  | -- session.end(user_hangup) ----------> |   Watch waits at most 1 s (§4.3)
  | <-------- session.end(client_requested) |
  | <------------- close 1000 (either side) |
```

On hang-up the Watch stops its engine before sending `session.end` and
fulfills `CXEndCallAction` once the server's `session.end` or close arrives,
or after 1 s, closing with `1000` itself if the socket is still open
(section 4.3). The last two server steps may therefore never reach the
Watch; that is normal.

### 6.7 Ordering rules

1. The Watch's first text message MUST be `session.start`. Any other text
   message first is a fatal `session_not_started`.
2. The server sends `session.ready` within 10 s of receiving
   `session.start`, or a fatal `error`. It sends no other message before
   `session.ready` except `error`, the `session.end` that follows a fatal
   error, or `session.end` (`client_requested`) in reply to the Watch's
   `session.end`. In that last case the server cancels provider setup and
   closes with `1000`. (The Watch waits 12 s, section 4.5.)
3. The server MUST send `agent.speaking.started` before the first audio frame
   of every turn, and `agent.speaking.stopped` after its last frame. Turns do
   not overlap: there is at most one open turn.
4. On interruption of an open turn the server MUST send `playback.clear`
   if it has sent any audio frame of that turn, then
   `agent.speaking.stopped` with `reason: "interrupted"`, and MUST NOT send
   any further audio frame of the interrupted turn. If it has sent no audio
   of the turn, it sends only `agent.speaking.stopped` (`interrupted`).
   When no turn is open, it sends neither.
5. Whether the agent speaks first after `session.ready` is a server
   setting (sections 8.3, 8.7): the acknowledgment, a short fixed
   phrase played as an ordinary turn as soon as the session is ready, or
   the profile's `greeting`. The Watch handles either, and the wire
   protocol is the same for both: `agent.speaking.started`, audio,
   `agent.speaking.stopped`, interruptible under rule 4.
6. After either side sends `session.end` it sends no binary frames. After the
   server sends `session.end` it sends no further messages and closes.
7. A second `session.start`, or any client message after `session.end`, gets
   a non-fatal `unexpected_message` and is otherwise ignored.

### 6.8 Interruption on the Watch

The Watch keeps a `discardingAudio` flag, initially `false`:

- `playback.clear`: stop and flush playback (section 5.4) and set
  `discardingAudio = true`.
- `agent.speaking.started`: set `discardingAudio = false`.
- A downlink audio frame while `discardingAudio` is `true` is dropped.

This makes the Watch robust to audio from an interrupted turn that was
already in flight, even though rule 4 forbids the server from sending it.

### 6.9 Unknown input, versioning, and keepalive

- **Unknown `type`:** the receiver ignores the message and logs only its
  `type`. The server does not reply with an error.
- **Unknown fields:** ignored by both sides.
- **Versioning:** adding optional fields or new ignorable message types keeps
  `protocol_version` at `1`. Any change that an old receiver would
  misinterpret (new required fields, changed meanings, different audio
  formats) increments the version. The server MAY support several versions
  and selects one from `session.start`; the Watch sends exactly one.
- **`protocol_version` on later messages:** must equal the session's
  version. A mismatched message received by the server gets a non-fatal
  `invalid_message`; the Watch ignores such a message.
- **Keepalive:** the Watch sends a WebSocket ping
  (`URLSessionWebSocketTask.sendPing(pongReceiveHandler:)`) every 10 s while
  the socket is open. No pong within 5 s ends the call as failed. The server
  answers pings (WebSocket libraries do this automatically) and MAY send its
  own pings at an interval of 20 s or longer; the Watch's URLSession answers
  them automatically. Neither side uses JSON ping messages.
- **Idle limit:** none based on silence or mute. The server ends sessions
  only through `max_duration` (section 8.3), shutdown, or an error. The
  Watch ends them with `session.end` or by closing the socket (section
  6.10).

### 6.10 Closing

| Close code | Sent by | When |
| --- | --- | --- |
| `1000` | Server | After sending `session.end` (any non-error reason) |
| `1000` | Watch | At the end of the hang-up sequence (section 4.3) if the server has not closed first, at most 1 s after its `session.end` |
| `1001` | Either | Going away without a session end (server process exit; Watch app terminated) |
| `1002` | Server | Fatal protocol violation (`session_not_started`) |
| `1009` | Either | Message over the size limit |
| `1011` | Server | `provider_unavailable`, `provider_error`, `internal_error` |
| `4001` | Server | `unsupported_protocol_version` |
| `4002` | Server | `unsupported_audio_format` |
| `4008` | Server | `start_timeout` |

On the Watch, a close or socket error that was not preceded by a server
`session.end` with a non-error reason, while the call is not already ending,
ends the call as failed ("Connection lost").

That applies before `session.ready`. During an active call the Watch
reconnects instead (section 6.11).

On the server, a close or drop that was not preceded by the Watch's
`session.end`, whatever its close code (`1000`, `1001`, `1005`, or an
abnormal closure `1006` with no close frame), parks a ready session for the
resume window (section 6.11). If no resume arrives in time, the session ends
normally: the server cancels the pipeline, logs the session as ended by the
client with the close code, and does not count it as an error. A proxy in
front of the server (`tailscale serve`, the Cloudflare Tunnel) can turn the
Watch's drop into any of these codes, so the server does not tell them apart.
A drop before `session.ready` ends the session at once. The Watch's hang-up
handshake is best effort (section 4.3), so this is an expected path.

### 6.11 Resume after a dropped connection

A network change during a call (the Watch-to-iPhone link switching between
Bluetooth and Wi-Fi, or the Watch moving between Wi-Fi and LTE) drops the
WebSocket. The Watch reconnects within the same CallKit call and resumes the
same server session, so the conversation keeps its context. Section 6.1's
one-session-per-connection rule holds for new sessions; a resumed session
moves to the new connection.

```text
[drop] -> Watch: Reconnecting… -> new socket + session.start{resume} -> session.ready{resumed} -> Listening
           server: session parked, agent turn interrupted, nothing sent
```

- **Server.** A ready session whose socket drops without `session.end` is
  parked for 30 s (`WATCHTALK_RESUME_WINDOW_SECONDS`). While parked it keeps
  its pipeline and conversation, interrupts any agent turn (and any that
  starts), feeds no gap silence, and sends nothing. A user turn cut off by
  the drop continues on the resumed connection.
- **Resume.** A new connection, authenticated as in section 7, sends
  `session.start` with `resume` naming the session and its latest
  `resume_token`. If the session is running and the token matches, the
  session moves to the new connection and answers `session.ready` with
  `resumed: true`, the same `session_id`, and a new `resume_token`. A
  session the server still thinks is connected (the old socket has not
  failed on its side yet) is taken over the same way, and the old socket is
  closed with `1001`.
- **No resume.** An unknown or ended session, or a wrong token, gets a new
  session: `session.ready` with `resumed: false` and a new `session_id`.
  The Watch continues the call on it. The server does not say which case
  applied.
- **Watch.** On an unexpected close or a missing pong during `active`, and
  only if the latest `session.ready` carried a `resume_token`, the Watch
  enters `active(reconnecting)`: it closes the old socket, flushes playback
  and sets `discardingAudio` (section 6.8), sends no uplink audio, and keeps
  the CallKit call and the audio engine running. It reopens the socket with
  the same request (TN3135 still permits it during the call) and treats only
  `session.ready`, `session.end`, and `error` until `session.ready` arrives.
  A 401, 403, or 429 ends the call ("Server rejected the token"); other
  failures are retried (section 4.5). Hanging up while reconnecting sends
  `session.end` only if the reopened socket is already open (section 4.3).
- Agent audio of a turn cut off by the drop is not replayed. The user hears
  silence while reconnecting and may repeat the question.

### 6.12 Voice samples between calls

The Watch cannot open the WebSocket outside a call (section 3), and cannot
show its own screen during one, so it lists and previews voices with plain
HTTPS `GET` requests to the same host, sent from Settings between calls.
Each carries the same `Authorization: Bearer` header as the upgrade request
(and the Access headers behind Cloudflare Access, section 7); the server
checks it, and counts failures, as in section 7.

```text
[Settings > Voice] -> GET /voices -> list   [tap] -> GET /voices/{id}/sample -> WAV -> Watch speaker
```

| Request | Answer |
| --- | --- |
| `GET /voices` | `{"voices": [{"id", "name"}, ...], "voice": <default id>, "samples": <bool>}`; `{"voices": [], "samples": false}` for a profile without voices |
| `GET /voices/{id}/sample` | `audio/wav`, 24 kHz mono 16-bit: the preview line spoken in that voice by the profile's TTS, made once per voice and kept in memory. `404` for an id not offered, or when `samples` is `false` (a profile without voices) |
| `GET /voices/{id}/acknowledgment` | `audio/wav`, 24 kHz mono 16-bit: the acknowledgment clip a call in that voice plays (section 8.7 rule 9), with an `ETag`; `304` when `If-None-Match` names it. `404` when calls start without one (off, a profile without it, or an id not offered); `503` while the clip is being prepared |
| `GET /voices/{id}/opening?call_id=…` or `?voicemail_id=…` | `audio/wav`, 24 kHz mono 16-bit, `Cache-Control: no-store`: the first line prepared for that ring or voicemail in that voice (section 6.17). `202` with `Retry-After: 1` while it is being prepared, or spoken again in that voice when it was spoken in another; `404` for none (no reason, failed, used up, or a voice not offered); `400` without exactly one of the two ids |
| Either, without a valid token | `401`, or `429` after repeated failures (section 7) |

The Watch plays a sample with `AVAudioPlayer` while the app is in the
foreground (short clips need no Bluetooth route), and stops it when Settings
closes. Choosing a voice saves it for the next call's `options.voice`.

The acknowledgment. Opening the connection after the wearer answers
takes 1 to 3 s through the tunnel, so a clip the server plays after
`session.ready` comes late. The Watch keeps the clip in the voice of its next
call (in Application Support) and plays it itself as soon as CallKit
activates the call's audio, while the connection opens, then sends
`options.acknowledged: true`. The engine restarts once 0.4 to 0.75 s after
it starts, which drops what the player has scheduled, so the clip waits for
that restart, or until 1 s after the engine started.

It plays that early only when the server answered the Watch in the last
2 minutes and no request to it failed since: an acknowledgment
refresh, a prepared line's fetch (section 6.17), a server check (section
6.15), or a call's upgrade. A refresh, fetch or check that gets no answer
or an error status, and a call whose upgrade fails or gets no answer in
5 s, count as failed; a socket refused as offline (-1009) does not.
Otherwise the clip waits for the upgrade and plays just before
`session.start`, so a call that cannot reach the server plays nothing. It asks for the clip at launch, on
foreground, after each call, and when the server or the voice changes,
sending the kept `ETag`. A `404` drops the kept clip; any other failure
keeps it. A phrase changed on the settings page is heard from the call
after the next refresh.

```text
[answer] -> [audio on] -> [engine settles] -> kept clip   ...   [socket] -> session.start(acknowledged) -> session.ready -> opening line
[answer] -> [audio on] -> (no recent answer) ... [upgrade] -> kept clip -> session.start(acknowledged)
```

### 6.13 Agent-initiated calls

The Watch tells the server its PushKit VoIP token with a plain HTTPS
request between calls, like the voice requests (section 6.12), with the same
bearer and Access headers. The server rings it through APNs.

```text
[Watch] -PUT /push/voip-> [server: device store]    [POST /calls] -> APNs (voip) -> [Watch rings]
```

| Request | Answer |
| --- | --- |
| `PUT /push/voip` with `{"token": <lowercase hex>, "environment": "development" \| "production"}` | `204`, stored; `400` (`invalid_registration`) for a token that is not 64 to 200 lowercase hex digits or another environment |
| `POST /calls` with an optional `{"reason": <1 to 500 characters>}` | `400` (`invalid_reason`) for any other body; otherwise `200` `{"call_id", "delivered", "failures"}` when at least one device got the push; `502` with the same body when none did; `503` (`push_not_configured`) without APNs settings; `409` (`no_device`) with no registered token, or `busy` while a session is open (including one waiting for a resume) |
| Either, without a valid token | `401`, or `429` after repeated failures (section 7) |

- **When the Watch registers.** After each token update, at launch, when the
  app comes to the foreground, and when the server settings change; once
  per launch for each server, and again after a failed attempt. Xcode
  builds send `environment: "development"` (APNs sandbox) and TestFlight
  builds `"production"`.
- **Store.** The server keeps up to 8 tokens, newest first, in a JSON file
  outside the repository (`WATCHTALK_PUSH_STORE`, default
  `~/.local/state/watchtalk/push-devices.json`, mode 0600), each with a
  short SHA-256 of the bearer token that registered it. A token APNs
  reports as `BadDeviceToken`, `Unregistered`, `DeviceTokenNotForTopic`, or
  `410` is removed, and at start the server removes each token whose bearer
  is no longer in `WATCHTALK_TOKENS`.
- **Push.** HTTP/2 `POST https://api[.sandbox].push.apple.com/3/device/<token>`
  with `apns-push-type: voip`, `apns-topic: <watch app bundle ID>.voip`,
  `apns-priority: 10`, `apns-expiration: 0` (a late ring is worse than
  none), and a token-based provider JWT (ES256, signed with the `.p8` key,
  renewed every 40 minutes). The payload is `{"call_id": "<UUID>"}`, plus
  `"caller"` (at most 40 characters) when the ring has a title: a check-in
  ring's is "Lunch check-in" (the meal's name) or "Workout check-in".
  The incoming call screen shows the app's name above it, which watchOS
  always does, so without a title both lines read "WatchTalk". The Watch ignores
  an empty or longer `caller`.
- **Reason.** The ring keeps its `reason`. An answered ring seeds it into
  the agent's context, so the agent opens with why it called; a missed one
  becomes a voicemail (section 6.14). Without a reason, a missed ring
  leaves none. `uv run watchtalk-ring --reason "..."` sends one.
- **Trigger.** `POST /calls` is for the server host: `uv run watchtalk-ring`
  calls it on the local port. The Cloudflare Tunnel publishes
  `/push/voip` but not `/calls`.
- Device tokens and the APNs key are never logged. The server logs each
  ring's call id, delivery count, and APNs reason strings.

### 6.14 Voicemail after a missed ring

When a ring with a reason goes unanswered, the server leaves a short spoken
voicemail and sends an alert push. The wearer plays it on the Watch, then
calls back with the voicemail already in the agent's context. Up to eight
voicemails wait at once. There is no system voicemail: CallKit
offers none to VoIP apps.

```text
[POST /calls {reason}] -> [ring] -> (declined / 30 s) -> [voicemail: text + TTS] -> [alert push]
[notification] -> (tap) -> [voicemail screen] -> [Call back] -> session.start {voicemail_id}
```

| Request | Answer |
| --- | --- |
| `POST /calls/{call_id}/missed` | `204` at once for a pending ring, which a background task turns into a voicemail; `404` for an unknown, answered, or already reported ring |
| `PUT /push/alert` with `{"token", "environment"}` | As `PUT /push/voip` (section 6.13); alert tokens are kept apart, in `push-alert-devices.json` beside the VoIP store |
| `GET /voicemails` | `200` `{"voicemails": [...]}`, newest first, empty when none is waiting. Each is `{"id", "transcript", "created_at" (ISO 8601 UTC, for example `2027-01-15T08:00:00Z`), "has_audio", "duration_s" (seconds to 0.1, or `null`)}` |
| `GET /voicemail` | `200` with the newest voicemail, as one entry of `GET /voicemails`, or `404` when none is waiting. Kept for older Watch builds |
| `GET /voicemail/{id}/audio` | `audio/wav`, 24 kHz mono 16-bit, `Cache-Control: no-store`; or `404` (unknown id, or no audio) |
| `DELETE /voicemail/{id}` | `204`, or `404` |
| Any, without a valid token | `401`, or `429` after repeated failures (section 7) |

Each request carries the same bearer and Access headers as the voice
requests (section 6.12) and is sent only between calls. The Cloudflare
Tunnel must publish `/push/alert`, `/voicemail`, `/voicemails`, and only the pattern
`^/calls/[^/]+/missed$` of `/calls` (in the tunnel's
ingress rules), so `POST /calls` and the web app's
`/calls/<session_id>` pages stay off the tunnel. The web app's tunnel guard
(`DashboardAccess`) exempts that one pattern.

**Server.**

- **Missed.** A ring is missed when the Watch reports it, or when its
  pending entry expires (60 s) without an answer. Each ring becomes a
  voicemail at most once. A ring without a reason, a `502` ring (no device
  got the push), and a `409 busy` refusal leave none.
- **Text.** On a profile whose LLM is the agent (`ollama-agent`, section
  8.5), one call to its model with no tools writes a voicemail of at most 40
  words from the reason. Any other profile (a plain LLM, `fake`), or a
  failed model call, uses the reason as written.
- **Audio.** The profile's TTS, as for voice samples (section 6.12), in the
  voice of the last call or the profile's default.
- **Store.** Up to 8 voicemails, each kept for 24 h, in
  `WATCHTALK_VOICEMAIL_STORE` (default `~/.local/state/watchtalk/voicemail/`,
  directory mode 0700, files 0600) as `<id>.json` and `<id>.wav`, so they
  survive a restart. A 9th deletes the oldest. The one-slot files of
  earlier servers (`voicemail.json`, `voicemail.wav`) are renamed to the
  voicemail's id on start.
- **Alert push.** `apns-push-type: alert`, `apns-topic: <watch app bundle
  ID>`, `apns-priority: 10`, `apns-expiration` at the voicemail's expiry,
  and `apns-collapse-id: watchtalk-voicemail-<id>`, one per voicemail, so a
  newer voicemail's notification no longer replaces the older one.
  Payload:
  `{"aps": {"alert": {"title": "Missed call", "body": <preview>}, "category": "voicemail", "sound": "default"}, "voicemail_id": "<UUID>"}`.
  The preview is the transcript cut at a word boundary to at most 40
  characters, plus `…`; a shorter transcript is sent whole. The full text
  never goes through APNs.
- **Call back.** `session.start` with `options.voicemail_id` (section 6.5)
  naming the waiting voicemail seeds the session's context before the
  first turn: a system note with the reason, saying the wearer missed the
  call and is calling back, and an assistant message with the transcript.
  A call back, like an answered ring, plays the acknowledgment clip
  when it is on and then speaks its own opening line, which the model
  writes while the clip plays; its instruction says the user was greeted
  already (`pipelines.GREETED_NOTE`), since the clip is not in the context. That voicemail, and only that one, is
  deleted once `session.ready` is sent, so a call back that fails before
  it keeps it.
- Transcripts, reasons, and tokens are never logged; voicemail ids, call
  ids, and counts are.

**Watch.**

- **Tokens.** `WKApplication.registerForRemoteNotifications()` gives an
  APNs alert token, separate from the PushKit VoIP token, sent with
  `PUT /push/alert` at the same moments as the VoIP token (section 6.13).
  `aps-environment` already allows it.
- **Permission.** Alert and sound, asked once right after a call ends,
  like the Siri prompt and after it (section 10.4). Without permission,
  voicemails still show on the Start screen.
- **Notification.** Category `voicemail` with `Play` and `Call back`, both
  opening the app. Tapping the notification or `Play` opens that
  voicemail's screen (the list when it is gone and others wait); `Call
  back` starts the call at once. Dismissing it keeps the voicemail.
- **Refresh.** `GET /voicemails` at launch, on foreground, when the server
  settings change, when a voicemail notification arrives in the
  foreground, and after each call. A `404` (an older server) falls
  back to `GET /voicemail`.
- **Start screen.** A "1 voicemail" or "N voicemails" row above Start
  while any wait. With one, it opens the voicemail screen; with more, a
  list, newest first, whose rows show the transcript's first line and its
  age and open that voicemail's screen. Start still opens a session
  without voicemail context.
- **Voicemail screen.** Plays the audio on open with `AVAudioPlayer`
  through the Watch speaker (short clips need no Bluetooth route), with
  play/pause, a progress bar, and the duration. The whole transcript
  scrolls along with playback, in proportion to its length (the TTS gives
  no word timings), keeping the estimated spoken line in the middle of the
  screen. Turning the Crown or swiping takes over until the next play. A
  text-only voicemail scrolls only with the Crown. The bottom bar has
  `Delete` (`DELETE /voicemail/{id}`) and `Call back`. After Delete, the
  list shows what is left, or the Start screen when none is.
- **Call back.** Stops playback and starts the outgoing call of section
  4.2; its first `session.start` carries `options.voicemail_id`. The socket
  still waits for `provider(_:didActivate:)`.
- The Watch never logs the transcript.

### 6.15 Server dot on the Start screen

Under Start, a dot says whether the active route's server answers, so a
broken route shows before a call fails. It is the same authenticated
`GET /voices` as section 6.12: a plain HTTPS data task (section 3 rule 3),
through the same tunnel and Access headers as a call, so green means the
route, the server and the token all work. No WebSocket is opened.

```text
[Start shows, app active] -> GET /voices -> 200: green "Server live" | error: red, short reason | no server: grey
                             (again every 60 s, after each call, and when the route or its settings change)
```

| Status | Dot | Line |
| --- | --- | --- |
| Not checked yet | grey | "Checking server…" |
| No valid server | grey | "Server not configured" (no request) |
| `200` with a voice list | green | "Server live" |
| Any other answer or no answer | red | The section 10.2 Voice reason, for example "Server error (HTTP 530)" |

- It checks only while Start shows (`idle` or `failed`) and the app is
  active; leaving Start or lowering the wrist cancels the check, and a
  cancelled check leaves the last status.
- A failed check is not a call failure: Start still works, and the next
  check replaces the dot.
- A check that answers live clears a "Server unreachable" or "Server
  rejected the token" call failure: Start goes back to idle, so the red
  reason never shows above a green dot. Other call failures stay
  until the next Start.

### 6.16 Scheduled calls

The server rings the Watch on its own: at set times, when a condition holds
in the owner's data. A scheduled call is a ring with a reason (section 6.13)
and, when missed, a voicemail (section 6.14); nothing new crosses the wire,
and the Watch needs no change. The owner builds any number of them on the
settings page; the first two, Meals and Workouts, ask HealthSync for
missing data.

```text
[scheduler, every 30 s] -> check due, not run today? -> condition (in code) -> ring {prompt, voicemail, check, caller}
[answered / call back] -> agent asks -> log_meal / log_workout / log_chore (closes as logged) | close_check_in(logged | none | later)
```

| Condition | Checks | Rings when |
| --- | --- | --- |
| Always | At each of its times | Every time: a plain reminder |
| Meal not logged | At the end of each meal window (breakfast, lunch, dinner, snack); default breakfast 07:00-10:00, lunch 11:30-14:00, dinner 17:30-20:30 | No meal of that type that day, nothing eaten inside the window, and the window not closed that day |
| No workout in N days | At each of its times; default once, 18:00, N = 3 | No workout logged and no check of the call closed in the last N days, counting the check's day |
| Chore due | At each of its times | The named chore, or with none named the most overdue chore, is due by its cadence on the chore sheet (section 8.5); a chore never logged is due |

- **Calls.** Managed on the settings page (section 8.7): each call's name,
  switch, weekdays, condition and its fields (times; meal windows; N; the
  chore), caller title, prompt and voicemail; at most 20 calls and 6 times
  a call. Stored in `check-ins.local.json` beside `settings.local.json`
  (mode 0600, git-ignored) as `{"version": 2, "calls": [...]}`; the file
  of older versions (`{"meals": ..., "workouts": ...}`) is read as the calls `meals`
  and `workouts`; the defaults until saved. A new call gets an 8-character
  id. In the texts, `{meal}` becomes the meal, `{days}` N and `{chore}`
  the due chore's name; the caller title's first letter is capitalized.
- **Time.** Local times in the settings page's time zone. A check runs at
  most once per day, also across a restart; one found up to 30 minutes
  late (the server was down) still runs, a later one is skipped. A check is
  named by its meal, or by its time (`t0900`).
- **Condition.** Decided in code, never by the model: meals and workouts
  from HealthSync's lists, with the settings page's URL and token; chores
  from the chore sheet. A source not set up or not answering rings nobody,
  and the reason is the result (`healthsync`, `chores`). A named chore not
  on the list, or one without a cadence, is such a result too.
- **Ring.** The prompt is the ring's reason, so an answered ring opens
  with it; the caller title is the push's `caller` (section 6.13). A
  missed ring leaves the call's voicemail spoken as written (no model
  rewrite). A ring refused as `busy` (a call is open) is tried every 10
  minutes, at most 3 more times; `no_device`, `push_not_configured` and an
  undelivered ring are not retried.
- **Closing.** The ring and its voicemail carry the check
  (`meals/lunch/2027-01-18`, `pills/t0900/2027-01-18`). A session that
  answers that ring or calls back about that voicemail starts with a note
  that it is a scheduled check-in and how to close it with `close_check_in`
  (section 8.5). Every call lists that tool, which refuses outside a
  check-in, so a check-in starts with the same prompt and tools as any call
  and reuses the prompt Ollama cached. In such a session a successful
  `log_meal` (a Meal not logged call), `log_workout` (No workout) or
  `log_chore` (Chore due) closes it as `logged` itself, and says so in its
  result, so the close never depends on the model. `logged` and `none`
  close that check for its day, and restart a workout count from the
  check's day; `later` changes nothing. Logging a meal, workout or chore
  satisfies the condition by itself. A check of a call deleted since it
  rang can still be closed.
- **State.** Each check's last day, each close and the last 20 results, in
  `WATCHTALK_CHECK_IN_STATE` (default `~/.local/state/watchtalk/check-ins.json`,
  mode 0600).
- **Only a running server.** The scheduler starts with the server process,
  not with an app made in a test.
- Logs carry rule and check names, call ids and results; never the prompt,
  the voicemail, or meal and workout contents (section 8.4).

### 6.17 Prepared first lines

A ring with a reason, or a voicemail, already says what the call will be
about, so the server writes the agent's first line before the call
connects. Written after the connection, the line took about 2 s more (the
model's first token, then the TTS), heard as silence after the
acknowledgment.

```text
[ring sent / voicemail left] -> write (agent model, no tools) -> speak (TTS, next call's voice) -> keep
[Watch, while ringing / when listing voicemails] -> GET /voices/{id}/opening -> WAV -> kept for the call
[audio on] -> line (else acknowledgment) ... [session.ready] -> line, if the Watch did not play it
```

- **Writing.** The ring's or call back's opening (sections 6.13, 6.14)
  goes to the agent's model with the profile's system prompt and no
  tools, with the instruction not to greet; at most 40 words. Then the
  profile's TTS speaks it in the voice of the last call (the next
  voicemail's voice, section 6.14), or before any call since a restart the
  voice whose acknowledgment the Watch last fetched (section 6.12). Asked
  for in another voice, the server speaks the same words again in it. One line at a time. Only a profile
  that plays prepared audio (`acknowledgment`, section 8.3) prepares
  lines.
- **When.** A ring's line from the moment its call id exists, before the
  push leaves, so the Watch never asks about a ring the server does not
  know. A missed ring's line is dropped and its voicemail's call back line
  prepared once the voicemail is stored. A ring's line is kept 2 minutes,
  a voicemail's as long as the voicemail; deleting the voicemail drops
  it; at most 12 are kept. In memory only: after a restart, calls open as
  before.
- **The call.** A session that answers the ring or calls back takes the
  line, waiting up to 6 s for one still being prepared. It puts the
  opening's notes and then the line in the context as the agent's turn,
  and plays the line's audio at once after the acknowledgment, as an
  ordinary turn with no model call. A line in another voice than the
  call's is spoken by the call's TTS. Without a line in time the model
  writes the opening as before.
- **The Watch.** It asks for a ring's line as soon as the ring is
  reported to CallKit, every 0.5 s while the answer is `202`, for at most
  about 30 s; and for each waiting voicemail's line whenever it lists the
  voicemails, and again on Call back. When CallKit activates the call's
  audio and the line is kept, the Watch plays it in place of the
  acknowledgment (the same engine path, section 6.12) and sends
  `options.opening_played: true` with `options.acknowledged: true`; the
  server then plays neither. A line still being fetched when the audio
  starts (a call back from the notification's Call back, which starts the
  fetch with the call) gets up to 1 s, or until the connection opens, before
  the Watch plays the acknowledgment instead; the acknowledgment waits about
  0.5 s for the engine anyway. Otherwise it plays the acknowledgment and the
  server plays the line. Without a recent answer from the server (section
  6.12) the line, like the acknowledgment, waits for the upgrade. Lines live in memory and are dropped after the
  call or the ring.
- Logs carry keys (`ring:<call id>`, `voicemail:<id>`), outcomes and
  times; never the reason or the line (section 8.4).

---

## 7. Server Authentication

- The server is configured with one or more bearer tokens in its git-ignored
  `.env` (`WATCHTALK_TOKENS`, comma-separated). Each is a random string of at
  least 32 bytes of entropy (for example `openssl rand -base64 32`).
- The Watch sends `Authorization: Bearer <token>` on the upgrade request.
  `URLSessionWebSocketTask` is created from a `URLRequest`, so the header is
  set with `setValue(_:forHTTPHeaderField:)`.
- The server checks the header before accepting the upgrade and compares
  tokens in constant time. A missing, malformed, or unknown token gets an
  HTTP `401` response with no upgrade and no WebSocket session. (With
  Starlette/FastAPI this is `websocket.send_denial_response(...)`; with the
  `websockets` library, `process_request` returning a 401 response.)
- The Watch reads the status code from `task.response` when the task fails.
  `401`, `403`, or `429` ends the call as failed with "Server rejected the
  token"; any other non-`101` status or a connection failure gives "Server
  unreachable".
- Failed-attempt limit: after `WATCHTALK_AUTH_FAILURE_LIMIT` failed
  token checks (default 5) from one client within
  `WATCHTALK_AUTH_FAILURE_WINDOW_SECONDS` (default 60), the server answers
  every upgrade from that client with `429` and `Retry-After`, valid token or
  not, until the failures age out. A client is keyed by `CF-Connecting-IP`
  through the Cloudflare Tunnel, else by the socket peer.
- Behind Cloudflare Access (section 9.1) the Watch also sends
  `CF-Access-Client-Id` and `CF-Access-Client-Secret` (a service token) on
  the upgrade request. Access rejects a request without them at the edge with
  `401`. The bearer token stays as the server's own check.
- Tokens are never logged by either side, never put in URLs, and never sent
  in control messages.
- TLS is terminated by the server or by a tunnel in front of it (section 9).
  The Watch uses default certificate validation; no pinning in Phase 1.

---

## 8. Provider Configuration (server)

### 8.1 Principle

The provider is a server-only concern. Nothing in the wire protocol names or
depends on a provider or model (voices appear only as opaque ids and
display names from the profile, section 6.5), and changing the provider never
requires a Watch app change. Every model runs on the host: profiles
take no provider keys. Secrets the server does need live only in its
git-ignored `.env`; a tracked `.env.example` lists the variable names with
empty values.

### 8.2 Profile selection

The server loads one **profile** at startup, named by `WATCHTALK_PROFILE` in
`.env`, from `server/profiles/<name>.toml`. Restarting the server with a
different value switches profile. The hosted-provider profiles of phase 1
(`openai-realtime`, `cascade`) were removed.

| Profile | Kind | Pipeline |
| --- | --- | --- |
| `local` | `pipeline` | audio -> MLX Whisper STT -> Ollama agent with tools (section 8.5) -> Kokoro TTS -> audio, all self-hosted |
| `fake` | `fake` | Test tones, no models; development and tests only |

```text
Pipeline: [audio] -> [STT] -> [LLM] -> [TTS] -> [audio]
```

### 8.3 Profile contents

Each profile defines at least:

| Key | Meaning |
| --- | --- |
| `kind` | `pipeline` (or `fake` for tests) |
| model, voice, and service settings | Per Pipecat service; names are the server's choice |
| `system_prompt_file` | Path to the agent's instructions, relative to `server/` |
| `greeting` | `true` if the agent speaks first after `session.ready`; default `false`. A call that plays the acknowledgment has no greeting, except the opening line of an answered ring with a reason or a call back (section 6.14) |
| `acknowledgment` | `true` if calls start with the settings page's acknowledgment (section 8.7); default `false`. The clip is synthesized ahead of time by the profile's own TTS |
| `max_duration_seconds` | Session limit before `session.end` (`max_duration`); default 1800 |
| `allow_transcripts` | Whether `options.transcripts` may be honored; default `false` |
| `voices`, `default_voice` | Optional, both or neither: up to 40 offered voices, each `{id, name}` with unique ids of at most 64 characters, and the id used when the client names none or one not offered. The id is passed to the TTS service as its `voice`. Without them the service settings' own voice is used and `session.ready` offers no choice |

Profiles hold no keys. The server resamples between the wire formats
(section 6.4) and whatever each service uses.

### 8.4 Turn detection, interruption, and logging

- The server runs voice activity detection and end-of-turn detection on the
  uplink (Pipecat VAD / turn analyzers).
- When user speech is detected while the agent's turn is open, the server
  stops the agent's output, cancels the in-progress response, and sends
  `playback.clear` and `agent.speaking.stopped` (`interrupted`) as section
  6.7 rule 4 describes.
- Uplink gaps (mute, network stalls) count as silence for turn detection,
  including for provider-side VAD (section 6.4).
- A user turn whose speech gives no transcript (a short reply speech-to-text
  dropped) ends 3 s after the user's last speech, not Pipecat's 5 s (the settings page's no-transcript timeout, section 8.7 rule 10).
  If the agent was idle, the server answers it with the fixed line "Sorry, I
  didn't catch that." without a model call, once in a row; if it cut the
  agent off, Pipecat's own prompt has the agent ask the user to repeat. Each
  segment speech-to-text dropped adds a content-free timeline event
  `stt_empty:<no_segments|no_speech|hallucination|blank>:<p>`, where `p` is
  Whisper's highest no-speech probability for the segment, and the fixed line
  adds `unheard_turn`. `hallucination` means the segment's compression ratio
  is above 2.4, Whisper repeating itself.
- Each end-of-turn decision of Smart Turn (Pipecat's default turn stop
  strategy, `smart_turn.SmartTurn`) adds a content-free timeline event
  when the user stops speaking: `smart_turn:<complete|incomplete>:<p>:<ms>ms`,
  where `p` is the model's probability that the turn is finished and `ms` its
  inference time. An incomplete turn waits for Smart Turn's `stop_secs` of
  silence (the settings page's end-of-turn wait, default 2 s, section 8.7
  rule 10); a turn that wait ends adds `smart_turn:timeout`.
- Per session the server logs: `session_id`, profile name, client info,
  the call timing in effect (`timing`: `turn_wait_ms`, `unheard_timeout_ms`
  and, with an agent, `cue_after_ms`; section 8.7 rule 10),
  duration, time from end of user speech to first agent audio per turn, and
  interruption count, `origin` (`ring` for a session that answered the
  server's VoIP push, else `watch`, section 6.13), the voice id in use at the end and the number of
  `voice.set` changes, a timeline of turn events in ms since connect, the
  route the connection came in on (`cloudflare_tunnel`, `tailscale_serve`,
  `proxy` or `direct`, from the proxy's headers), the counts of model-turn
  outcomes (`quality`, section 8.8), and the
  Watch's `session.end` `stats` (what it received, decoded, and played, its
  output route, and whether the app was in the foreground). It never logs
  audio, transcripts, prompts, or tokens by default. A debug option to log transcripts, if added, is off by default
  and documented in `server/README.md`.
- Opt-in traces (section 8.6) are a separate store, not the log: when the
  owner turns them on, a local MLflow server receives each agent turn's
  conversation content. The log above stays content-free either way.
- Opt-in voice recordings (section 8.10) are another separate store: audio
  and transcripts of the calls the owner asks for, in a folder on the Mac.
  The log only counts the segments.
- Chat in the web app (section 8.11) keeps its threads: written messages,
  and what was said on each Watch call and each voicemail, with
  tool arguments and results and thread summaries, in a database on the Mac,
  shown only by the web app (owner decision 2026-12-04). The log holds none
  of it.
- Agent profiles (section 8.5) add content-free timeline events:
  `agent_first_text` when the turn's first spoken text arrives,
  `tool:<name>:<ok|invalid_args|input_error|error|timeout>:<ms>ms` per tool call (a name the model made
  up is logged as `unknown`), and `agent_error:<type>` when a turn fails. Tool
  arguments and results are never logged.
- Where each model turn's time went: the summary's `stages` holds
  one record per model turn (one `llm_started` to the next, up to 200), and
  `models` names each service's model (section 8.8 rule 3). A record has
  `reply_ms`, from the moment the user fell silent (VAD stop less its
  silence window) to the first audio frame, and its `parts`, from Pipecat's
  `UserBotLatencyObserver` with `enable_metrics` on: Pipecat's own keys
  (`endpointing_wait`, `transcription`, `turn_detection`, `llm_inference`,
  `sentence_aggregation`, `speech_synthesis`, `output_transport`, `pipeline`,
  ...), which add up to `reply_ms`. A turn without a reply, or a greeting,
  has no `reply_ms`. Agent profiles add `calls`, one per model call of the
  agent's own (not a tool's): `call_ms`, `ttft_ms` (to the first stream
  chunk, text or tool call), `tool_calls`, `input_tokens`, `output_tokens`,
  and Ollama's `load_ms`, `prompt_eval_ms` and `eval_ms`; and `tool_ms`, the
  sum of the turn's tool times. Numbers and part keys only.

```text
[user silent] -> endpointing_wait -> transcription -> turn_detection -> llm_inference -> speech_synthesis -> [first audio]
                                                                         +- calls: model -> tool -> model
```

### 8.5 Agent and tools

A `pipeline` profile can replace its LLM with an agent that calls tools:
`[llm] service = "ollama-agent"`. The agent is a LangChain `create_agent`
running on Ollama's native API (`ChatOllama`), inside a Pipecat LLM stage, so
the wire protocol and the Watch are unchanged.

```text
[user agg] -> [agent: model <-> tools] -> spoken text -> [TTS]
                         |
                 timeline events (8.4), never arguments or results
```

| Key in `[llm]` | Meaning |
| --- | --- |
| `tools` | Names of registered tools to enable (`server/watchtalk_server/tools.py`); unknown or repeated names stop startup |
| `tool_timeout_seconds` | Limit per tool call, above 0 and at most 60; default 10 |
| `max_model_calls` | Model calls per turn, 1 to 10 (each tool round is one more); default 4 |
| `tool_cue_after_ms` | Wait from the start of a turn before "One sec." (section 8.5 rule 27), 0 to 10000; 0 turns off every tool cue; default 1500. The settings page's slow-turn line overrides it (section 8.7 rule 10) |
| `[llm.params]` | `ChatOllama` arguments; `model` is required |

`[tts] opening_clauses` (default `false`, `true` in `local`) lets the pieces of
a reply's opening end at a clause (rule 29).

Rules:

1. In a call, Pipecat's conversation context is the only history; the agent keeps no
   state between turns. A call reads a chat thread only when "Call me" rang
   it from that thread (section 8.11 rule 7), and writes each turn to its
   own thread (rule 6). A turn's tool calls and results stay in the context
   so the model sees them next turn; they are not spoken. A turn cut off by
   barge-in keeps the calls whose tools finished, with their results, so the
   next turn does not run them again; a call still running is
   cancelled and left out.
2. Only the text the model streams as its answer is spoken. A turn that ends
   without an answer (model call limit, failed model call) speaks a short
   fixed apology, and the call goes on.
3. A tool that fails or exceeds its time limit gives the model an error
   result that names only the exception type. Barge-in cancels the turn,
   including a tool still running, so tools are async.
4. With tools enabled, the system prompt gains a fixed tool instruction and a
   one-line hint for each enabled tool that needs more than its description
   says (hints that repeated descriptions are gone; the prompt went
   from about 4,950 to 3,300 characters). The model is shown each tool's
   schema without patterns, length and range limits, and with an optional
   field written as its own type (`toolkit.model_tool`); LangChain still
   checks arguments against the full schema. The first model call went from
   about 5,370 to 4,570 tokens. The instruction also says that when the
   user names only what they want to do ("I want to log a meal"), the agent
   asks one short question ("What did you have?") and explains nothing about
   what to provide, and that the agent never says it did, logged,
   changed or removed something unless a tool did it in that turn without
   an error, nor that it will do something without calling the tool in the
   same turn; when no tool can, it says so. The same rule sits next
   to every tool result: a successful result's hint opens with "Say only
   what this result says was done", an error result ends with "Nothing was
   done"; in the system prompt alone the model still claimed a
   removal right after a result that said nothing changed. A per-call note
   after the messages saying what the tools had changed was removed
: it broke Ollama's prompt cache for every second model call of a
   tool turn, and with it the model invented todos for "add a to-do" and
   dropped amounts more often; the regression suite (`watchtalk-eval`) checks
   the false-claim cases instead. The time each user turn was said goes
   in a note just before it, "(Time: Sunday 06 December 2026, 14:05.)", in
   the owner's time zone: added once to the call's context (or, in
   chat, from each message's time) and kept, so the prompt Ollama cached
   stays the same; the time in the system prompt would void the whole
   cache every minute. The model answers time questions and works out
   "yesterday" from it; the `current_time` tool is gone. A call back says
   when the missed call rang, so a call back after midnight logs last
   night's dinner on its day. Every tool takes at least one argument:
   with none, `qwen3.6` on Ollama writes tool calls that Ollama cannot parse.

Structured output and retries (`server/watchtalk_server/toolkit.py`):

```text
agent --args (Pydantic schema)--> tool --structured(model, Schema)--> ToolStrategy, retried until valid
  ^                                 |
  +--- validation error or ToolInputError text: the model fixes the call
```

5. The agent's own answer is speech, never a `response_format`: with one,
   the model's final answer is a structured object and nothing is spoken.
   Structured input is a tool's arguments, a Pydantic schema LangChain checks
   before the tool runs. Arguments that fail it go back to the model with the
   validation error (`invalid_args`); the model's corrections count towards
   `max_model_calls`.
6. A tool raises `ToolInputError` for valid arguments that do not fit (for
   example a section that does not exist); its text, which should say what
   to do instead, goes to the model (`input_error`). Other failures still
   name only the exception type.
7. A tool that needs the model to decide something from data it read calls
   `structured(model, Schema, instructions, text)`, with the agent's model
   from `ToolRuntime.context`. It answers through `ToolStrategy` and sends an
   invalid answer back with its error, at most 3 model calls, then raises.
   Its model calls are never spoken.
8. A failed model call is tried once more after 0.25 s, only if it had
   spoken nothing yet, so no words are repeated. A tool in
   `tools.READ_ONLY` that raises (other than `ToolInputError` or
   `ToolUnavailableError`) runs once more; tools that write are not retried,
   so nothing is saved twice.
9. A tool raises `ToolUnavailableError` when a service it needs is not set
   up or not answering (`unavailable`); its text, which says what failed,
   goes to the model so it can tell the caller, and the call goes on.
10. Text that people other than the owner can write (a Wikipedia article,
    a chore sheet the owner may share, a geocoder's place name) can read
    like an instruction. Once `wikipedia`, `chore_status`, `weather`,
    `log_chore` or `change_chore` returns in a turn, with a result or an
    error, a tool that changes something is refused for the rest of that
    turn (`input_error`): the model says what it would change, and the user
    confirms in their next turn. A turn that the user's words did not start
    (a call's opening line, or speech that was not heard) changes nothing
    either. A check-in that rings about the most overdue chore names only a
    chore whose name is one printable line of at most 100 characters.

| Tool | Does |
| --- | --- |
| `log_meal(items, description?, meal_type?, day_offset, time?)` | Stores a meal in HealthSync, each item with the model's calorie estimate |
| `list_meals(day_offset)` | Meals on one day, with estimated calories |
| `delete_meal(meal_id)` | Marks a meal deleted ("scratch that") |
| `move_meal(meal_id, day_offset, time?, meal_type?)` | Moves a logged meal to the day it was really eaten, keeping its time unless one is said |
| `meal_summary(period, days?, foods?)` | Counts and estimated kcal over a period, optionally for some foods |
| `log_workout(exercises, description?, day_offset, start?, end?, duration_minutes?)` | Stores one workout session in HealthSync: each exercise with optional sets, reps and detail, and its time range |
| `list_workouts(day_offset)` | Workouts on one day, with their exercises and times |
| `delete_workout(workout_id)` | Marks a workout deleted ("scratch that") |
| `workout_summary(period, days?, exercises?)` | Workouts, minutes, sets and reps over a period, optionally for some exercises |
| `add_todo(text, under?)` | Adds `- [ ] text` to the owner's todo file under the heading or item it belongs to, else at the top; the text is stored plain, without links, images or HTML |
| `complete_todo(task, done=true, whole_item=false)` | Checks off the matching item (with `whole_item`, its open sub-items too), or marks it not done |
| `list_todos(section?)` | Open items in the todo file, or under one heading or item |
| `weather(days, place?)` | Forecast for today, the next 3 days, both, or one of those days |
| `wikipedia(topic, question?)` | The lead of the English Wikipedia article that best matches the topic, or the paragraphs that answer a question about it |
| `log_chore(chore, date?)` | Adds a dated entry for a household chore to the owner's chore sheet |
| `change_chore(chore, date?, new_date?, remove?)` | Moves a logged chore entry to another day, or removes it |
| `chore_status(chore?)` | When a chore was last done and whether it is due, or which chores are overdue |
| `check_domains(names)` | Whether domain names are available to register on Namecheap, and a premium name's price; a name without an ending is tried with the usual ones. Never buys |
| `close_check_in(outcome)` | Closes the check-in a call is about (section 6.16): `logged`, `none` or `later`; refuses in any other call. Not in a profile's list; every call adds it, and the check-in's own note says when to call it. `log_meal` and `log_workout` close the check-in as `logged` themselves |

Meal tools (`server/watchtalk_server/meals.py`):

10. They call HealthSync's meal API (through `healthsync.py`, shared with the
    workout tools) with the URL and token from the settings
    page (section 8.7), never its database file. Without them, or when
    HealthSync refuses the token or does not answer, the tool says the meal
    was not saved (`unavailable`).
11. `log_meal` makes one `meal_id` (a UUID) per call. A request that fails on
    the network or with a 5xx is tried once more with the same ID, so
    HealthSync keeps one meal.
    `move_meal` finds the meal by its `meal_id` among the last 30
    days and saves it again under the same ID with a new `eaten_at` on the
    new day: the said `HH:MM`, else its old clock time when that fits the
    meal type, else the type's usual time (a dinner logged at 00:35 moves to
    19:00), never later than now. Its items, description and trace link stay; the meal type changes
    only when given. HealthSync updates the meal in place.
12. Times are in the owner's time zone: `day_offset` picks the day (0 today,
    -1 yesterday); a said `HH:MM` wins, else the meal's usual time
    (breakfast 08:00, lunch 12:30, dinner 19:00), else now (today) or noon,
    never later than now. Without a meal type, the time decides it.
13. `kcal` is the model's estimate for the whole quantity of each item;
    replies call totals estimates. Its hint tells the model to call
    `log_meal` once with every item, right away (a typical portion for vague
    amounts), to say a meal is logged only after the tool returned, and
    never to read a `meal_id` aloud.
15. The model gives a `description` only when the user named the meal in
    words its items do not show. One that is missing, only meal words
    ("Breakfast") or names none of the items is replaced with the item names
    ("breakfast burrito and latte"). With tracing on, `log_meal` sends
    the turn's trace link as `trace_url`, which the HealthSync dashboard links
    from each meal.
14. `meal_summary` answers questions over a period with numbers the
    code computed: one HealthSync request for the range, then counting and
    summing in the tool. Periods are `today`, `yesterday`, `this_week` and
    `last_week` (weeks start on Monday), `this_month`, `last_month` and
    `last_n_days` (1-366), in the owner's time zone. `foods` (up to 5 words
    or phrases, synonyms included by the model) match item names by whole
    word, ignoring case and plurals; a stated numeric quantity counts as that
    many. Its hint tells the model to give the tool's numbers and not count
    meals itself.

Todo tools (`server/watchtalk_server/todos.py`):

16. They edit the one `.md` file set on the settings page (section 8.7).
    Without one, or when it is missing, unreadable, not UTF-8 or over 1 MB,
    the tool says so (`unavailable`) and writes nothing.
17. The file carries no markers for WatchTalk. Structure comes only from
    headings (nested by level), indentation (tabs or spaces) and `- [ ]` /
    `- [x]` lines; lines in code fences, empty items and every other line
    (`repo: …`, `---`, prose) are kept but never read for meaning. Item text
    is compared without `<sup>` blocks, link URLs, HTML tags, `~~` or `**`.
18. The model never sees the file, so the list cannot surface in unrelated
    answers. It passes the user's own words, and code matches them to lines
    by words: case, punctuation, word order, filler ("my", "the", "list")
    and simple endings ("errands", "transferred") aside. A word that does not
    match by spelling matches by sound (Metaphone, words of 4 letters or
    more), because speech-to-text mishears words ("rights" for "writes");
    spelled matches rank first. `add_todo(under)`
    takes the line with the same words, else the lines with all of them; a
    name with no word the user said is ignored, because the model sometimes
    invents one. With no usable name, a section (heading or item with
    sub-items) whose words all appear in the todo text is used, else the top
    of the file. `complete_todo` takes the item sharing the most words with
    the task, at least 60% of them, counting its parents' words. Of several
    equal matches, the one whose parents share the most words with what the
    user said this session wins ("test" after "syncing of fitness
    sessions"); still several change nothing and are named, so the agent
    asks which one; `Parent > Item` then picks one. Checking off an item whose sub-items are
    still open changes nothing and names them, so the agent asks whether one
    of them was meant; `whole_item=true`, after the user confirms,
    checks the item and every open sub-item under it, the way the
    agent offers it ("the entire task, including those sub-items"). `list_todos` lists every open item, including those under
    a done item, which is shown marked "(done)". The new item goes last under its parent,
    after the parent's sub-items and before trailing blank lines and `---`,
    with its siblings' indentation (else the file's usual step). With no
    parent it goes first in the file, after leading blank lines and YAML
    front matter, with the bullet of the first top-level item: after
    the last line it would read as part of the last section.
19. Each change is one inserted line, one changed checkbox, or (for
    `whole_item`) the checkboxes of one item and its open sub-items; every other
    byte is kept, line endings included. The file is written atomically (a
    temporary file beside it, then a rename, keeping its mode), and read
    again just before the rename: if it changed, the change is redone on the
    new text, up to 3 times, so an edit saved meanwhile is kept. Logs carry
    the size written, never item text.
20. With tracing on, a line WatchTalk adds or changes gets a link to the turn's
    trace: `<sup><a href="<trace>" target="_blank" title="watchtalk · added
    2026-11-22 14:05">v1</a></sup>`, numbered up on each later change, the
    newest 3 kept. It goes before a trailing block of other links, such as
    Herdr Queue's `or1` block, which must stay last on its line.

Workout tools (`server/watchtalk_server/workouts.py`):

21. They call HealthSync's workout API through the same client, settings,
    retry and `unavailable` rules as the meal tools (rules 10 and 11), with
    one `workout_id` per `log_workout` call. One call is one session.
22. Each exercise is `name|sets|reps|detail` (rule 30); `detail` holds
    weight, distance, time or reps that change by set, as said. No calories.
23. Times are in the owner's time zone; the model passes what was said and
    code resolves it. A said `start` wins; the end is a said `end`, else
    start plus `duration_minutes`; with only an end, the start is end minus
    the length; with only a length, the session ends now (today) or starts
    at noon (an earlier day); with nothing said it starts now or at noon and
    has no end. A start later today that is after noon is read 12 hours
    earlier ("6 to 7" given as 18:00 at 9 am); nothing is later than now.
24. A description that is empty or only generic words ("workout", "morning
    session") is replaced with the exercise names. With tracing on,
    `log_workout` sends the turn's trace link as `trace_url`.
25. Its hint tells the model to call `log_workout` once for the whole session
    right away, without asking for details not given, to say a workout is
    logged only after the tool returned, and never to read a `workout_id`.
26. `workout_summary` counts in code from one range request, with the
    periods of rule 14: with no `exercises`, workouts, days, minutes (of
    sessions with an end) and the most logged exercises; with `exercises`
    (up to 5 names or synonyms, matched like foods), workouts, days, sets
    and reps (sets times reps per exercise) where said.

Weather tool (`server/watchtalk_server/weather.py`):

```text
[place name] -> Open-Meteo geocoding (kept in memory) -> [coordinates] -> Open-Meteo forecast -> one line a day
```

33. Forecasts come from Open-Meteo, which needs no key. It receives the
    place's name and coordinates (the one the caller named, else the settings
    page's) and nothing else. Without either, the agent asks for a city.
34. `days` is what the caller asked for: `today`, `tomorrow`, `next_3_days`,
    `today_and_next_3_days` or a weekday, which code matches to one of the
    four days. `usual`, when no day was named, is the settings page's choice
    (default `today_and_next_3_days`). A weekday past the forecast is an
    `input_error`. Days are the place's own calendar days.
35. Each day is one line: sky, high and low, "dry" or the chance of rain, and
    wind from 20 mph (32 km/h); today's also has the temperature now.
    Open-Meteo's daily weather code is the day's most severe hour, so a rain
    or snow code with no measurable amount and under 20% chance is replaced
    with the day's cloud cover.
36. A multi-day result ends by asking for one sentence for each day, naming
    the first and last, and the tool has its own reply hint (`tools.REPLY_HINTS`) in
    place of rule 31's: asked for two sentences, the model merges the days.
37. A request that fails on the network or with a 5xx is tried once more; then,
    or when the request limit is reached, the tool is `unavailable`.

Wikipedia tool (`server/watchtalk_server/wikipedia.py`):

```text
wikipedia(topic)            -> saved this call? -no-> rate guard -> en.wikipedia.org/w/api.php -> save -> lead, sections
wikipedia(topic, question)  -> saved this call? -yes-> names a section? -yes-> that section, whole paragraphs
                                                                       -no--> best paragraphs
```

38. One request to Wikipedia's public API (no key) searches for the topic
    and returns the top article's plain text. Only the topic is sent. The
    User-Agent names WatchTalk and, when `WATCHTALK_WIKIPEDIA_CONTACT` is set in
    `.env`, the owner's contact (a URL or an email), which Wikimedia asks
    of API clients. When the top hit's title shares no word with the topic,
    or there is none, and the search suggests other words, those are
    looked up instead with one more request: a misheard "Dario
    Amadei" found "1950 FIFA World Cup Group 3", and the agent said there
    was no article. No match is an `input_error`, so the model can try
    other words.
39. The article is kept for the rest of the call, in memory only
    (`AgentContext.memory`), under the topic's words and its title, at most
    8 articles. A later call with either sends no request.
40. Without `question`, the result is the article's lead, cut to 1,200
    characters at a sentence end. When the article goes on (it has sections,
    or the lead was cut), a line follows: this is only the opening, the
    sections (top-level names with their subsections in brackets, top-level
    names alone past 400 characters), and to call again with the same topic
    and the caller's question for a section or anything the opening does not
    say. Without it, the model answered "read the early life section" from
    the lead, saying the article had no such section.
    A question whose words, less ones such as "read", "section" and "rest",
    are a section's heading ("read the early life section", "tell me about
    his personal life") gets that section's paragraphs whole and in order,
    each subsection's after its heading on a line of its own, within 1,600
    characters (what one reply speaks within the local profile's 512
    tokens). A paragraph that does not fit is cut at a sentence end, and a
    note says the section goes on and to ask for "the rest of" it. Asking
    for the rest ("read the rest of the career section", or "keep reading"
    alone) goes on from where the last read of that section stopped in
    this call; once it was read to the end, the result says so. A question
    with any of those reading words ("read", "section", "hear", "rest")
    marks the section to read out: a 700-character cap on each
    paragraph once dropped the end of Early life without a note, and a hint
    letting the model choose between reading and answering was often taken
    as a choice to sum the section up. A question with other words, or
    asking for the latest, is ranked instead: code picks up to 3 paragraphs
    (1,500 characters, 700 each at most) by BM25 over each paragraph and its
    headings, counted twice, leaving out stop words, the article's own name
    and sections such as References. A few related words count as one
    ("wife" and "married"). A question asking for the latest ("recently",
    "now") also ranks paragraphs by how recent a year they are about. They
    come in article order, each with its headings; when none matches, the
    lead comes with a line saying so and naming the sections. Formula markup
    the plain text keeps (`{\displaystyle ...}`) is removed.
41. A disambiguation page gives its first 8 meanings and asks the model to
    have the caller pick one, whatever `question` was.
42. The tool has its own reply hint (`tools.REPLY_HINTS`) in place of rule
    31's, chosen from the result: after a lead that goes on, two or three
    sentences from the opening, else call again with the caller's question,
    and never say the article lacks something before that call; after a
    section marked to read out, read it word for word, adding and leaving
    out nothing, then ask whether to keep reading when it goes on; after
    anything else, two or three sentences from the text, or say it does not
    answer the question. The system prompt's "one to three short sentences"
    gives way when the user asks to be read something a tool found.
43. Rate guard, shared by all calls: at most 10 requests a minute (100 with
    a contact; Wikimedia allows 10 for clients it cannot identify and 200
    for identified ones) and 3 at once. A 429 or 503 is not retried and
    pauses requests for its `Retry-After`, else 5 s doubling to at most
    5 minutes; a success resets the doubling. A request over the budget or
    during a pause is not sent: the tool is `unavailable` and says when
    lookups resume, while saved articles still answer. A network failure
    or another 5xx is tried once more.

Chore tools (`server/watchtalk_server/chores.py`, `sheets.py`):

```text
log_chore(chore, date?)          -> list + log -> match -> append [Chore, Date] after the log's last row (one batchUpdate)
change_chore(chore, date?, ...)  -> list + log -> match -> the entry's date set, or its cells removed
chore_status(chore?)             -> list + log (+ cadence) -> last done, days since, due or overdue
```

44. Chores are recurring household tasks in a Google Sheet, not todos. The
    settings page (section 8.7) names the spreadsheet and three A1 ranges,
    each starting with its header row: the chore list (one column), the log
    (Chore and Date) and, optionally, the cadence in days (one column,
    row-aligned with the list). Without them, or without the Google sign-in,
    the tools are `unavailable`.
45. Sign-in goes through `fusetools`: a service account key read from AWS
    Secrets Manager, delegated to the owner's Workspace account, scope
    `spreadsheets` only. The secret's name and region, the AWS key pair and
    the account are in `.env` (`WATCHTALK_GSUITE_*`) and never in the settings
    or the logs. The signed-in client is kept for the process; Google
    refusing access signs in again on the next call. Requests run in a
    worker thread, one at a time, 5 s each.
46. Each call reads the list, the log and the cadences in one request. The
    spoken name is matched to the list the way todo text is (rule 18): word
    roots, filler and sound-alikes; most of its words must match, then the
    chore with the fewest words of its own left over wins. Several equal
    matches change nothing and are named so the agent asks. No match gives
    the model the whole list (at most 1,500 characters), so it can map a
    synonym ("fridge") to a chore and call again, or tell the caller. No
    tool adds a chore to the list (the owner does that on the sheet): the
    answer and `log_chore`'s hint tell the agent to offer the item as a todo
    instead.
47. `log_chore` writes the list's exact name, so the log's dropdown accepts
    it. The entry is appended in the first row after the log's last filled
    one; the owner's summary takes the latest date per chore
    (`MAXIFS`), so order does not matter. One `batchUpdate` adds grid rows
    when the tab has none left, copies the row above's format
    (`PASTE_FORMAT`) and dropdown (`PASTE_DATA_VALIDATION`; `PASTE_FORMAT`
    leaves validation out), or sets a date format when the log was empty,
    and fills the row. A log range with a last row refuses an entry past
    it. The day is `date` as the user said it, parsed in code: a written
    date with or without a year (without one, the latest such day not
    after today), "yesterday", "3 days ago", a weekday; none is today in
    the owner's time zone. The model does not know today's date, so it
    passes the user's words and never computes a day. A future day or one
    more than 366 days back is refused. The same chore already logged for
    that day is not written again. It is never retried (rule 8).
48. Last dates, day counts and due dates are computed in code from the log
    (the latest entry per chore), never read from the sheet's formulas.
    `chore_status` with a chore gives its last date, days since, times
    logged and, with a cadence, when it is or was due. Without one (or with
    only words such as "which are overdue"), it gives the most overdue
    chores (never logged counts as overdue by its cadence), else those
    coming due first, else, without cadences, those undone longest; at
    most 3. It has its own reply hint (rule 31).
49. `change_chore` acts on one entry of a chore: the one logged for `date`,
    else its latest. With `new_date` it sets that entry's date cell (a day
    the chore is already logged for is refused); with `remove` it deletes
    the entry's cells in the log's columns and moves the log's rows under
    it up. One of the two is given; with both, the entry is moved (the
    model sends both for a move). It answers with the chore's
    last date and next due date after the change, and is never retried.

Domain tool (`server/watchtalk_server/domains.py`):

```text
names -> normalize, add endings -> api.namecheap.com/xml.response (namecheap.domains.check) -> available / premium / taken / not checked
```

50. One `namecheap.domains.check` request answers every name, at most 50
    domains. Names are written as domains in code: lower case, "dot" said
    as a period, spaces, a scheme, `www.` and a path dropped, non-ASCII
    names in their `xn--` form. A name that is still not a domain is an
    `input_error`. A name without an ending is tried with `.com`, `.net`,
    `.org`, `.io`, `.ai`, `.co`, `.dev` and `.app`.
51. The request carries the owner's API user (also the `UserName`), API key
    and the server's public IPv4 address from `.env`
    (`WATCHTALK_NAMECHEAP_*`); Namecheap refuses an address missing from the
    account's API whitelist. `WATCHTALK_NAMECHEAP_SANDBOX=1` uses the sandbox
    API. Only the names leave the host. Without the three values, or with
    an address that is not IPv4, the tool is `unavailable` and sends nothing.
52. The result is one sentence per domain, written as it is spoken
: "bluequokka dot io is available.", then premium or early-access
    names with their registration and renewal price and early access fee in
    dollars ("... is available as a premium name, 2,488 dollars to
    register."), then "bluequokka dot si is not available.", then "... could
    not be checked.". Its reply hint (`tools.REPLY_HINTS`) has the agent say
    those sentences word for word and add nothing. The TTS says "dot" for a
    period inside a domain name the agent writes anyway (`pipelines.spoken_domains`):
    espeak-ng would read "bluequokka.si" as "bluequokka, see".
53. A request that fails on the network or with a 5xx is tried once more;
    then, on a 429, another HTTP error, an unreadable answer, or an
    `ERROR` answer (whose message and number are passed on), the tool is
    `unavailable`. It only reads: it registers and buys nothing.

Tool cue (`agent.ToolCue`):

```text
turn starts --> first tool starts (no answer text yet) --> tool's line --> answer after it
           \--> tool_cue_after_ms, no answer text, no tool --> "One sec."
                (prepared clip, else TTSSpeakFrame; one line per turn)
```

27. When the turn's first tool starts (the agent's own tool calls, as
    `ToolGuard` sees them, not a call nested in a tool) and no answer text
    has streamed, the stage speaks that tool's line from `tools.CUES` ("On
    it." for tools that write, "Checking." for those that read) at once
. Ollama sends a tool call only once it is fully written, so the
    tool starting is the earliest sign of one. A timer also starts with
    each agent turn, because most of a tool turn's wait is the model
    writing the call: if neither answer text nor a tool has come after
    `tool_cue_after_ms`, the line is "One sec.". Neither makes the model or
    the tools wait. At most one line per turn; answer text, the end of the
    turn or barge-in cancels a line not yet spoken. Answer text, not audio,
    is the cut-off: a line queued after it would play behind the answer.
    The default leaves turns without a tool alone: in recorded `local`
    calls their text came by 1.21 s at most. `tool_cue_after_ms` 0 turns
    both lines off. No line is spoken for the agent's opening line (a
    ring's reason, a call back), a turn with no user message yet: there is
    no question to acknowledge, and the line would only come before the
    reason. From 0.4.0 a timer that fired after the turn's tools had
    finished skipped the line; with tools that finish in tens of
    milliseconds that silenced nearly every tool turn, while the answer's
    audio still came 0.6 to 2.1 s after the tool.
28. The line is spoken as its own utterance and kept out of the context, so
    the model never sees it. Lines are one or two words, so an answer that
    arrives meanwhile waits at most about half a second. A spoken line is the
    timeline event `tool_cue:<tool>` (`none` before any tool started,
    `unknown` for a made-up name), and it
    is the turn's first audio in `first_audio_ms`. On the wire the line and
    the answer are two agent turns (section 6.7 rule 3), back to back when
    the answer is ready as the line ends; the Watch needs no change. With
    the acknowledgment player in the pipeline (section 8.7 rule 9), each
    line is synthesized ahead of time in every voice, after the
    acknowledgment, and plays from memory with no TTS wait; a line whose
    clip is not ready yet goes through the TTS.

Reply speed: a tool turn's reply should start within 2 s of the end
of speech (`first_audio_ms`).

```text
[user stopped] -0.3 s-> [model writes the call] -> [tool] -> [model opens the answer] -> [first piece -> TTS] -> audio
                         ~9 ms a token (30)         5-60 ms   0.3 s                       grows with length (29, 31)
```

29. With `[tts] opening_clauses`, the pieces sent to the TTS may end at a
    comma, semicolon, colon or dash followed by a space (the first at 12
    characters or more, later ones at 24) until 60 characters of the reply
    have been sent; after that every piece is a sentence. Kokoro returns
    audio only once a whole piece is synthesized, in time that grows with its
    length (about 0.2 s for one word, 0.9 s for 93 characters). Cutting more
    than the first piece keeps a long sentence after a short opening from
    leaving a silence. The text in the context and in transcripts is the same.
30. Arguments with several parts per item are written as one string, so the
    model generates no keys or brackets: a meal item is
    `name|kcal|quantity`, an exercise is `name|sets|reps|detail`, and parts
    left off at the end are empty. Code parses them into the same objects as
    before, and an object is still accepted. An item that does not parse is
    `invalid_args` (rule 5). A said time without its leading zero ("7:30") is
    read as "07:30". The tool instruction tells the model to leave
    out arguments whose default fits.
31. A successful tool result ends with a fixed line (`agent.OPENING_HINT`)
    asking for two short sentences, the first of at most four words ("Lunch
    is logged."); a tool in `tools.REPLY_HINTS` has its own line instead,
    fixed or chosen from the result. In the system prompt the model mostly ignored it. The line
    stays in the context, so the next turn's prompt starts with this one's
    and Ollama reuses what it has read. Error results carry no such line.
32. At startup a `local` server has Ollama read the agent's prompt and tool
    schemas (about 2 600 tokens, about 2.3 s when cold) with two one-token
    turns, so the first call does not wait for it.

### 8.6 Agent traces

The owner can trace agent turns (section 8.5) to their own MLflow server, to
inspect what the agent saw and did. Tracing is off unless
`WATCHTALK_MLFLOW_TRACKING_URI` is set, and then MLflow's LangChain autolog
records every turn.

```text
[agent turn] -> span "turn" (session, profile, turn n, outcome)
                  +- model call (prompt, reply, tokens) -> tool (args, result) -> model call
             -> async export -> [owner's MLflow server]
```

| Setting | Meaning |
| --- | --- |
| `WATCHTALK_MLFLOW_TRACKING_URI` | MLflow server URL (http or https); empty turns tracing off |
| `WATCHTALK_MLFLOW_EXPERIMENT` | Experiment name; default `watchtalk` |
| `WATCHTALK_MLFLOW_UI_URL` | Base of trace links (rule 5); default the tracking URI |

Rules:

1. Each agent turn is one trace. Its `turn` span carries
   `mlflow.trace.session` (the session id, so a call's turns group as one
   MLflow session), `watchtalk.profile`, `watchtalk.turn` (1, 2, ... per session)
   and `watchtalk.outcome`: `answered`, `no_answer`, `error:<type>` or
   `interrupted`, and the turn's model-call numbers as `watchtalk.stage.<name>`
   (`llm_ttft_ms`, `model_calls`, `model_ms`, `input_tokens`,
   `output_tokens`, `load_ms`, `prompt_eval_ms`, `eval_ms`, `tokens_per_s`;
   section 8.4). Errors and barge-in mark the trace failed. Its input is
   the user's words and its output the answer text. `interrupted` means
   barge-in while the agent was still running; a barge-in during playback
   of a finished answer leaves `answered`, with the full text.
2. Traces hold conversation content: the system prompt, history, model
   replies, token counts, and tool arguments and results. They go only to
   the configured server, which should be the owner's own. The session log
   (section 8.4) is unchanged.
3. Tracing never delays or fails a turn. Traces are sent in the background.
   If the server is unreachable at startup the server logs one warning and
   runs untraced, then retries in the background at a session start, at most
   once a minute. A trace lost later costs one warning.
4. MLflow's vendor telemetry is switched off (`MLFLOW_DISABLE_TELEMETRY`,
   `DO_NOT_TRACK`) before MLflow is imported. With tracing off, MLflow is
   never imported.
5. A tool can read `trace_link()` from `ToolRuntime.context`: a link to the
   running turn's trace in the MLflow UI, for example to save next to a
   record it writes. It is `None` when tracing is off. The trace reaches the
   server just after the turn ends.

### 8.7 Settings page

The owner changes the host settings tools need from a browser, at
`/settings` on the server, instead of editing `.env` and restarting. It is
not on the Watch. It is one page of the web app (section 8.9).

```text
[browser on tailnet] -> [/settings] -PUT /api/dashboard/settings-> check -> [settings.local.json]
[session start] -> snapshot -> ToolRuntime.context.settings -> [tools]
```

| Field | Used by |
| --- | --- |
| Todo file: the path of any existing `.md` file on the host | Todo tools |
| HealthSync URL, and its token (write-only) | Meal tools |
| Weather: place, days said when none is named, units (default Fahrenheit, mph) | `weather` |
| Chores: spreadsheet (link or ID), chore list, log and cadence (optional) ranges; whether `.env` has the Google sign-in | Chore tools |
| Time zone (IANA), default the server's | The time note before each user turn; meal times |
| Tools: the profile's tools, each on or off | The agent (section 8.5) |
| Acknowledgment: on or off (default on), and its phrase (default "Hail, my lord", at most 60 characters) | The session's first turn (rule 9) |
| Timing, in seconds: end-of-turn wait (0.5-3, default 2), slow-turn line (0 off, or 0.5-5, default the profile's `tool_cue_after_ms`), no-transcript timeout (2-5, default 3, at least the end-of-turn wait) | Turn detection and the agent (rule 10) |
| Scheduled calls, a panel of its own saved apart from the form (`GET`/`PUT /api/dashboard/check-ins`): each call's name, switch, weekdays, condition and its fields, caller title, prompt and voicemail, one line saying when and why it rings, its last result and next check; New call, Edit, Delete (on save) and Ring now (`POST /api/dashboard/check-ins/{id}/ring`), which rings with the call's texts without its condition | Scheduled calls (section 6.16) |

Rules:

1. There is no login (owner decision, 2026-11-24). The server listens on
   loopback and only the tailnet reaches it, through `tailscale serve`, so
   anyone on the tailnet can read and change the settings. It is never served
   through the Cloudflare Tunnel: Cloudflare's edge sets `CF-Connecting-IP` on
   every request it forwards, and those get 404.
2. Other websites cannot use it through the owner's browser. A request whose
   `Host` is not loopback or a `*.ts.net` name gets 421 (DNS rebinding). A
   write sent from another site (`Sec-Fetch-Site: cross-site` or `same-site`,
   or, without that header, an `Origin` whose host is not the request's)
   gets 403, and settings are accepted as JSON only. Rules 1 and 2 cover every
   path of the web app (section 8.9).
3. Settings are stored in `settings.local.json` next to `.env`
   (git-ignored, owner-only file mode), written atomically. The whole form
   is checked before anything is written; a value that fails leaves the
   saved settings unchanged and the page says why.
4. Each call takes a snapshot of the settings when its session starts, so a
   change applies from the next call, with no restart. Tools read it from
   `ToolRuntime.context.settings`.
5. The notes file lives on the server's own disk; the browser only sends
   its path. The owner types an absolute path (`~` allowed) to an existing
   `.md` file the server can read and write (owner decision, 2026-11-22).
   It is stored resolved, so a symlink is followed once, when it is saved.
6. The HealthSync token is never sent to the browser; an empty field keeps
   the saved one, but only while the URL is unchanged: a new URL needs the
   token entered again, so a saved token never goes to a new address. Logs
   name the fields that changed, never their values.
7. At startup, a saved value that no longer passes its check (for example a
   file since removed) is ignored with a warning naming the field.
8. Layout: on windows wider than 900 px a contents list on the left
   names each panel, marks the one in view, and scrolls to a panel when
   clicked (no animation with reduced motion; the URL gets its `#id`).
   "Save settings" comes last, below the voice recordings panel (section
   8.10), pinned to the bottom of the window. It saves the form only; the
   recordings panel's buttons apply at once.
9. The acknowledgment. With a profile whose `acknowledgment` is
   `true` (section 8.3), the server synthesizes the phrase with the
   profile's TTS in every offered voice (default voice first) once it is
   listening, and again as soon as a new phrase is saved, and keeps the
   clips in memory. A call the wearer starts plays the clip in its voice
   right after `session.ready`, as an ordinary agent turn (section 6.7
   rule 5): no model call, and the phrase never enters the agent's
   context. A call whose clip is not ready yet starts silently and has its
   voice prepared next. A Watch that keeps the clip (section 6.12) plays it
   itself before the connection is up and says so in `session.start`
   (`options.acknowledged`); the server then plays none. A call that answers a ring (section 6.13) or calls
   back about a voicemail (section 6.14) plays the clip too, then the
   opening line about its reason: the one prepared before the call
   (section 6.17), else one the model writes meanwhile; a ring
   without a reason plays the clip alone and waits for the wearer. The clip is not a reply in the
   latency or answer counts (section 8.4). A failed synthesis is logged with
   the error type only, never the phrase. The tool cue lines (section 8.5
   rule 28) are prepared the same way after the phrase, also with the
   acknowledgment off.
10. Timing (owner decision 2026-12-02: on this page, not on the
    Watch). The end-of-turn wait is Smart Turn's `stop_secs`: how long a
    turn it judged unfinished waits for more speech before it ends anyway
    (section 8.4, `smart_turn:*`). Pipecat's default is 3 s; the default here
    is 2 s, from 314 Watch turns in which 70 waited about 3 s and 12 of 286
    pauses the owner spoke on after were longer than 2 s. The slow-turn line
    is section 8.5 rule 27's delay. The no-transcript timeout ends an open
    turn that has no stop decision (section 8.4); at least the
    end-of-turn wait, so it never ends an unfinished turn first. The page
    takes seconds and stores whole milliseconds; an empty field is the
    default. A profile without turn detection shows no timing fields. The
    session summary records the values a call used (`timing`, section 8.4).

### 8.8 Session runs

With `WATCHTALK_MLFLOW_TRACKING_URI` set, every session's summary (section 8.4)
also becomes one MLflow run, so call quality can be followed over time and a
drop tied to the change behind it.

```text
[session ends] -> session_summary -> background task -> MLflow run in WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT
```

| Setting | Meaning |
| --- | --- |
| `WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT` | Experiment for session runs; default `watchtalk-sessions` |

Rules:

1. A model turn runs from one `llm_started` to the next. It is answered
   when `bot_started` comes before any `interrupted`, a false cancel when
   `interrupted` comes first, and unfinished when neither came and the
   session ended less than 2 s after it started (a hang-up; not counted).
   Any other turn is unanswered. An answered turn later interrupted while
   playing is also counted as cut off. Answer rate and false-cancel rate
   are over answered, false-cancelled and unanswered turns. The server
   counts every turn, also past the timeline's cap, into the summary's
   `quality` field; readers of older summaries replay the timeline.
2. Run metrics: the turn counts and rates, `first_audio_ms` p50, p90 and
   max, every reply's `first_audio_ms` as one metric with a step per reply
   from 1 (older runs lack it), duration, close code, interruptions, resumes, voice changes, tool
   calls and errors, agent errors, and every number or boolean in the
   Watch's `stats` as `watch_<key>`. Rates are left out of a session
   without model turns. Stage values (section 8.4) as `stage/<name>`
   with a step per model turn from 1, and `stage/<name>/p50` and `/p90` over
   the session: `reply_ms`, `<part>_ms` for each part any of the session's
   turns had (0 in a turn that did not), `llm_ttft_ms` (the first model
   call's), `model_calls`, `model_ms`, `tool_ms`, `input_tokens`,
   `output_tokens`, `load_ms`, `prompt_eval_ms`, `eval_ms` (summed over the
   turn's calls) and `tokens_per_s` (output tokens over `eval_ms`).
3. Run tags: profile, kind and each service's model (`stt`, `llm`, `tts`),
   the server's commit (`server_sha`, with `-dirty` when the
   server's files differ from it; an installed copy outside git reads it
   from the `commit.json` that `watchtalk-stamp` wrote, else it is `unknown`),
   the client fields of `session.start`,
   the route, origin, codec, voice, who ended the session and why, the
   Watch's string `stats` as `watch_<key>`, and `source` (`watch`,
   `testclient`, or `benchmark` once the benchmark tags the run).
4. A run holds only the content-free summary: no audio, transcripts,
   prompts, or tokens.
5. A run is logged after the session has ended, in the background, with one
   short HTTP attempt per request. A slow or unreachable MLflow server never
   delays or fails a call; a lost run costs one warning.
6. `watchtalk-import-sessions` adds sessions from a saved server log as runs with
   their original times, once per `session_id`. Their `server_sha` is
   `unknown`, they have no model or (before 2026-11-24) route tags, and
   `imported` is `true`.

### 8.9 Web app: call quality, benchmark, settings

One React app, built ahead of time and served by this server, on the address
of the settings page. It shows call quality against the owner's targets
(`DEVICE_TESTING.md`, "Call-quality baseline") and holds the settings page.

```text
[MLflow watchtalk-sessions] -REST-> [FastAPI /api/dashboard/*] -> [React app: Calls | Benchmark | Settings]
```

| Path | Shows |
| --- | --- |
| `/` | Weeks of Watch calls: answer rate, first-audio p50 and p90, targets and flags; the calls, with filters for profile, server commit, model and route |
| `/calls/<session_id>` | One session: each reply's first-audio time, where the time went (p50 and p90 of each stage value), turn counts, tool errors, end reason, the Watch's counters |
| `/benchmark` | Each batch's fixtures, with targets and flags, by commit and model, and where each fixture's time went |
| `/settings` | Section 8.7 |
| `/chat`, `/chat/<id>` | Section 8.11 |
| `/api/dashboard/weeks`, `/calls`, `/calls/<session_id>`, `/benchmark` | The same data as JSON |
| `/api/dashboard/recordings` | Section 8.10: GET what is stored, PUT the calls to record, DELETE every recording |

Rules:

1. Section 8.7 rules 1 and 2 apply to every method on every one of these
   paths and on the static files, in one check in front of the routes. Pages
   and files carry a policy that allows scripts and requests to this server
   only, and no framing.
2. A week runs Monday to Sunday in the owner's time zone (section 8.7). Its
   numbers pool its Watch calls' turns and replies, with the rules of section
   8.8 and nearest rank, so they equal `watchtalk-latency` over the same
   sessions. A call's own percentiles are never averaged.
3. The targets and thresholds are in `watchtalk_server/targets.py` only. A
   week's answer rate is judged with at least 20 model turns and its p90 with
   at least 20 reply times; below that it shows the numbers, not judged. The
   baseline is the first such week of all Watch calls; filters do not move it.
   A release is the first Watch call on another server commit or Watch app
   version than the call before it, and is dated by that call. Calls without
   a recorded commit change nothing. Releases are marked on the weekly charts,
   the weeks and the calls, whatever the filters; benchmark batches are marked
   when their commit differs from the batch before. Commit titles are put in
   the build from git, so a build from outside git shows hashes only.
4. A benchmark fixture's stage values pool its sessions' turns (the
   `stage/<name>` steps), with nearest rank, like its reply times. The
   bar adds up each part's p50, so it shows where time typically goes, not
   one reply. Older sessions have no stage values.
5. A run without its reply times (section 8.8 rule 2) with at most two
   replies still gives them: they are its p50 and p90. With more, its replies
   are left out of the pool and the page says how many are missing.
6. The call-quality API returns named run tags and metrics only: no audio,
   transcripts, prompts, or tokens (section 8.4). Only the chat API (section
   8.11) returns conversation content: the chat threads', calls' included.
7. When MLflow is off or not answering, the call-quality API answers 503
   with a plain message, which the pages show; settings and calls go on.
   Requests never hold the event loop for MLflow.
8. No Node process runs with the server. Without a build the pages answer
   503 and the API works.

### 8.10 Voice recordings

To test an owner voice check on real Watch audio, the owner can have
the next N Watch calls record each stretch of speech the voice detector
cuts. It is off by default and set on the settings page, in its own panel.

```text
[transport input] -> SegmentRecorder -> [STT] -> TranscriptTap -> [user aggregator: VAD]
                        ^ audio down                                 | VAD start/stop, broadcast up
                        '-----------------------------------------------'
SegmentRecorder -> <recordings>/<yyyymmdd-hhmmss-id8>/<nnn>-<start_ms>ms.wav
session end     -> <recordings>/<yyyymmdd-hhmmss-id8>/manifest.json
```

Rules:

1. Only Watch calls (`client.platform` `watchOS`) on a pipeline profile
   record. The test client and the benchmark never do, and never use up a
   call.
2. The count is `record_calls` in `settings.local.json`, 0 to 50, set with
   `PUT /api/dashboard/recordings`. Each recording call takes one when its
   session starts, under the same lock as settings saves, so neither undoes
   the other. Saving the settings form keeps the count as it is.
3. A segment runs from 0.5 s before the VAD's start to its stop, as the
   pipeline heard it: 16 kHz mono PCM16, after the Opus decode, with the gap
   filler's silence (section 6.4). A segment over 30 s is saved and a new
   one begun. A call ending mid-speech saves what it has.
4. Each call's `manifest.json` lists the segments (`file`, `start_ms`,
   `end_ms` on the session clock of `timeline`), the final transcripts as
   `[ms, text]` (read right after STT, since the user aggregator consumes
   them), and the summary's `profile`, `client`, `route`,
   `duration_s`, `ended_by`, `quality` and `timeline`.
5. The folder is `WATCHTALK_RECORDINGS_DIR`, default
   `~/.local/state/watchtalk/recordings`: outside the repo and the installed
   copy, which a deploy replaces. Folders are `0700` and files `0600`.
6. `DELETE` removes every finished call's folder, and nothing else in the
   folder; a call still recording keeps its own. The page asks first.
7. Files are written off the event loop. A failed write logs its error type
   and the call goes on.

### 8.11 Chat

A page of the web app, `/chat`, where the owner writes to the same agent a
Watch call talks to: the profile's model and tools (section 8.5), with the
settings page's tools and settings (section 8.7). Conversations are
threads: each written chat, and each Watch call and each
voicemail. `/chat` opens the thread with the latest message; `/chat/new`
starts one; `/chat/<id>?at=<message>` opens a thread at a message.

```text
[/chat/<id>] -POST /messages {text, thread_id}-> [turn task: agent, tools] -SSE: user, step, text, done-> [/chat/<id>]
[Watch call] -> AgentLLMService -> CallLog -> its thread: spoken words, steps, call started / ended
[missed ring] -> voicemail -> new thread -> the call back goes on in it
["Call me"] -> ring (caller: thread title) -> answered: the thread's turns seed the call; missed: a note
[chat.sqlite3: threads, messages, turns, steps, search] <- summarizer (quiet thread, no call, no turn) -> title + one sentence
```

| Path under `/api/dashboard/chat` | Does |
| --- | --- |
| `GET` (no path) | Whether chat is available, the running turn and its thread, the newest thread, calls ringing or going on by thread, whether "Call me" can ring, the owner's zone; primes the model (rule 10) |
| `GET /status` | The same, without priming; the open page asks every 3 s |
| `GET /threads?q=` | Threads by month and week of their last message; with `q`, the ids whose title or summary match |
| `GET /threads/{id}` | One thread as the list shows it; `404` for none |
| `GET /threads/{id}/messages?before= or after= or around=<id>&limit=` | A run of its messages in order, each reply with its turn and steps; `has_older`, `has_newer` |
| `POST /threads/{id}/call` | "Call me" (rule 7): `200` `{"result": "ringing"}`, else `404`, `409` (`busy`, `no_device`), `502` (`not_delivered`) or `503` (`push_off`) with a message |
| `POST /messages` `{"text", "thread_id"?}` | Saves the message, in the thread or a new one, and runs its turn; the answer streams the turn's events. `409` while a turn runs or the thread's call rings or is open, `404` for an unknown thread |
| `GET /live` | The running turn's events from its start; `204` when none runs |
| `POST /stop` | Stops the running turn |
| `GET /search?q=` | Messages of every thread that hold every word (as word starts), newest first, with a snippet and the thread |
| `GET /calls/{session_id}` | The thread a call wrote to; `404` for none |

Rules:

1. The agent is built as for a call (`agent.build_agent`): the same limits,
   retries, notes and model settings, so Ollama never reloads the model
   between chat and a call. The system prompt is `prompts/chat.md`, for
   written replies, and a tool result's hint asks only that the reply say
   what the result says was done; the voice hints that ask for short spoken
   sentences are not used.
2. A written turn gets the thread's newest finished turns that fit 24,000
   characters and 40 turns, each as the user's words, its tool calls and
   results, and the reply, then the new message. A line WatchTalk said with no
   one asking (a call's opening, a voicemail) counts as a turn of its own.
3. One written turn runs at a time; a message sent meanwhile gets `409`. A
   turn runs as a server task: a page that closes does not stop it, and its
   reply is saved. Any page can follow the running turn (`/live`). Stop
   keeps the tool calls that finished, as barge-in does (section 8.5 rule
   1); the turn is saved as `stopped`. A restart saves a running turn as
   `interrupted`.
4. The turn's events are server-sent events: `user` (the saved message,
   with its thread), `step` (a model call or a tool call, when it starts and
   again when it ends), `text` (a piece of the reply) and `done` (the saved
   reply with its turn). A tool step carries its arguments and its result
   as the tool gave it, without the hint, cut to 20,000 characters. A model
   step carries its numbers (section 8.4). The turn carries its
   totals: time to the first reply text, total time, model calls, tool
   calls, tokens in and out, tokens per second, and its trace link when
   tracing is on (section 8.6, session id `chat`, or the call's).
5. A thread starts with a written message (`chat`), a Watch call (`watch`),
   an answered ring (`ring`, named by its `caller`), or a missed ring's
   voicemail (`voicemail`). Besides the words, a thread holds events the
   page shows between them and the model never sees: `call_started` (the
   session id, how the call started: `watch`, `ring`, `callback` or
   `thread`, and the ring's title), `call_ended` (the session id, its
   length and who ended it) and `missed_call`.
6. A Watch call (a session from `platform: watchOS`; test client and
   benchmark sessions write none) writes to a thread: the one "Call me"
   rang from, the voicemail's it calls back about, else a new one made
   with the call's first words, so a call where nothing was said leaves
   none. Each agent turn saves the user's words since the last turn, the
   steps, the turn's totals and what WatchTalk said, marked `spoken`; a turn
   the user spoke over keeps what was said and the tools that finished, as
   `barge_in`. A prepared opening line (section 6.17) is saved as said. The
   writes go through one chain per call, off the event loop; a failed write
   is logged by its type and the call goes on. A missed ring with a reason
   leaves its voicemail as a thread: a `missed_call` event and the
   voicemail's words, marked `voicemail`. A voicemail an older server left gets
   its thread when it is called back.
7. "Call me" rings the Watch (section 6.13) with the thread's title as the
   `caller`, while no call is open, no written turn runs, push is set up
   and a Watch registered. The call starts with the thread's newest turns
   that fit 8,000 characters and 12 turns, then a note that the user asked
   to go on by voice; its opening line, prepared as a ring's (section
   6.17), picks up where the chat left off without greeting again. Its
   turns go into that thread. Unanswered, it leaves no voicemail, only a
   `missed_call` event. While it rings or the call is open, the thread
   takes no written message; the page polls `/status` and, while the
   thread's call is open, its newest messages every 2 s.
8. Once a thread has been quiet for 15 minutes it gets a title of at most
   six words and a one-sentence summary from the agent's model, with one
   structured call, only while no Watch call is open, no written turn runs
   and its own call is not ringing. A thread that goes on is summarized
   again once it is quiet; its earlier title stays meanwhile. A failed
   summary is tried again, three times in all. The list groups threads by
   month and by week (Monday to Sunday) of their last message in the
   owner's zone, newest first; a thread without a title shows its ring's
   title or its first words.
9. The threads are in `WATCHTALK_CHAT_DB`, default
   `~/.local/state/watchtalk/chat.sqlite3`, outside the installed copy. It is
   made on first use. It holds conversation content, calls' included, by
   owner decision (2026-12-04); the log holds none of it
   (section 8.4). Every database call runs off the event loop. A database
   from older versions (one thread cut into segments) becomes one written thread per
   segment when it is first opened.
10. Ollama keeps only a few prompts cached, and reading the whole prompt
    again costs about a second. Opening the page primes chat's prompt
    (`warmup.prime_agent`) unless chat used the model in the last 5
    minutes; once chat has been quiet for 60 s and no call is open, the
    call's prompt is primed again, so a Watch call's first reply does not
    pay for chat. Ollama's MLX runner also drops cached prompts on its own
    while idle (seen after 20 minutes to several hours), so every call
    primes its prompt in the background as its connection opens
    (`warmup.CallPrimer`), one prime at a time; the first model call
    comes 4 to 12 s later, after the wearer's first sentence. The log notes
    the time it took, or a failure, which changes nothing for the call.
11. Chat writes no session runs, so call quality (section 8.9) counts Watch
    calls only; a call's page links to its thread. A profile without the
    agent has chat off: the page says so, and `POST /messages` answers
    `503`.
12. Every path is behind the web app's check (section 8.9 rule 1).

---

## 9. Server Reachability

### 9.1 Target route (owner decision 2026-11-08)

The Watch reaches the server directly over the internet, on its own Wi-Fi
or LTE, with no iPhone acting as a proxy. The server gets a public `wss`
address from a Cloudflare Tunnel. Section 9.2, the tailnet route through
the paired iPhone, remains supported.

```text
[Watch: own Wi-Fi or LTE] -wss-> [Cloudflare Tunnel] -> [server :8765]
```

- The Watch app changes only in configuration (the server URL). Network
  changes along this route drop the connection; the Watch reconnects and
  resumes the session (section 6.11).
- watchOS chooses the network path. With the iPhone nearby the system may
  still relay traffic through it; the public address works on every path.
- Internet exposure needs stronger server authentication than one
  compiled-in bearer token.
- LTE needs a cellular Watch with a carrier plan; a GPS Watch works on Wi-Fi
  networks it already knows.

Transport decision (2026-11-08): WebSocket, not WebRTC. watchOS has no
supported WebRTC stack, so Cloudflare Realtime (WebRTC SFU) and an
iPhone-side WebRTC fallback were rejected; a fallback would also need an iOS
companion app and still leave the Watch-to-iPhone hop off WebRTC. The
WebSocket weaknesses on lossy links (head-of-line blocking, raw PCM
bandwidth, a dropped connection on a network change) are addressed
with compressed audio and reconnecting on a path change.

```text
[lost packet] -> TCP waits for resend -> stall -> burst   (mitigate: Opus, reconnect)
```

### 9.2 Current route (owner decision 2026-10-29)

The server is not published to the internet. It is reached at a tailnet URL
from `tailscale serve`, as HealthSync does on iOS, and the Watch
reaches it through its paired iPhone running Tailscale.

```text
[Watch] -Bluetooth/Wi-Fi-> [paired iPhone + Tailscale] -tailnet-> [tailscale serve :8443] -> [server :8765]
```

- Supported route: `wss://<machine>.<tailnet>.ts.net:8443/ws` from
  `tailscale serve`, with the Watch's paired iPhone nearby and connected to
  the tailnet. Setup is in `server/README.md`.
- Facts verified from a Mac in `tailscale serve` gives the server a
  `wss://` address with a publicly trusted certificate and passes the bearer
  header, the 401, and the 101 upgrade through. The `*.ts.net` name has no
  public DNS record, and there is no Tailscale client on watchOS.
- Not yet verified: that the Watch, routing through the paired iPhone,
  resolves and reaches the tailnet name. This is device check D2t
  (section 11). If D2t fails, server reachability must be revisited.
- Not covered by this route: Watch use with the iPhone out of range, on the
  Watch's own Wi-Fi, or on LTE. Without a public endpoint the Watch cannot
  resolve or reach the tailnet name on its own. Section 9.1 covers
  these.
- During Simulator development the Watch may use `ws://localhost:<port>/ws`.
  An `NSAppTransportSecurity` exception for local networking, if needed, is
  added in `Config/Info.plist`.

### 9.3 Path failover on the Watch

With the paired iPhone in Bluetooth range, watchOS sends the Watch's
URLSession traffic through the iPhone and does not fall back to the Watch's
own Wi-Fi when the iPhone has no internet (for example iPhone Airplane Mode
with Bluetooth left on). The request fails, typically with `-1200`, however
often it is retried (Apple Developer Forums thread 831294, FB23469093). The
Watch therefore opens every connection, including each reconnect attempt
(section 6.11), on two paths and keeps the first whose upgrade completes:

```text
open -> [AgentSocket: system path, may go via iPhone] -----> first open wins
     -> after 1 s, or at once if it fails -> [DirectSocket: Wi-Fi/LTE] ^
```

- `DirectSocket` is a Network framework WebSocket with
  `prohibitedInterfaceTypes = [.other]`, which excludes the tunnel to the
  iPhone, and `preferNoProxies`. It sends the same upgrade headers. TN3135
  allows it only during the call, which is when every connection opens.
- The losing path is cancelled. With a working iPhone path the direct path
  usually never starts; when both open, the server sees one extra connection
  that closes before `session.start`.
- An HTTP status on either path (for example 401) ends the attempt at once.
  The attempt fails only when both paths fail, reporting the system path's
  error, and is bounded by the socket-open limit (section 4.5).
- The direct path cannot resolve a tailnet name, so it does not help on
  the Tailscale route (section 9.2). It matters on the Cloudflare Tunnel
  route (section 9.1).
- A call carried by the direct path reports `net_direct: true` in its
  `session.end` stats.

---

## 10. Watch App Structure and Configuration

### 10.1 Layout

```text

  WatchTalk.xcodeproj     Watch-only app target, unit-test target, two extensions,
                          iOS stub container for App Store Connect
  WatchTalk/              App sources (App/, Protocol/, ...; synchronized folder)
  WatchTalkWidgets/       Complication and Smart Stack widget extension (§4.6)
  WatchTalkIntents/       Siri Intents extension for INStartCallIntent (§4.6)
  Shared/                 CallLink, compiled into the app and both extensions
  WatchTalkTests/         Unit tests (Swift Testing)
  Config/                 Base.xcconfig, Signing.local.xcconfig(.example), Info.plists
  docs/SPEC.md
  docs/DEVICE_TESTING.md  Physical-Watch checks
  server/                 Pipecat server
```

Phase 1 adds `Call/` (CallManager), `Audio/` (AudioEngine), and `Session/`
(SessionController, AgentSocket) under `WatchTalk/`, each behind a protocol
so tests can substitute fakes for CallKit, the socket, and the audio engine. `Push/` holds VoIPPushRegistry and PushRegistration.

### 10.2 Server configuration

The server is set on the Watch, in a settings screen reached from the start
screen while no call is running.

```text
[Settings] -> route: Tailscale | Cloudflare Tunnel -> URL, token, Access ID/secret -> Keychain -> next call
```

- Two routes, each with its own details: Tailscale (section 9.2: URL and
  bearer token) and Cloudflare Tunnel (section 9.1: URL, bearer token, and
  the Access service token's client ID and secret). The active route decides
  the next call's server; nothing else in the app depends on the route.
- Saving validates with the section 6.1 and 7 rules (`wss`, or `ws` to a
  loopback host; a token; both Access values or neither) and shows a short
  reason instead of saving. Saving all-empty fields clears the route. A
  missing or invalid server is "Server not configured" at Start.
- Tokens and Access values are stored in the Keychain, readable after first
  unlock on this device only; the URLs and the active route in
  `UserDefaults`. None of them is logged.
- Nothing is checked over the network from the settings screen (section 3).
- A private build may carry servers from the git-ignored
  `Config/Server.local.xcconfig` (where `//` starts a comment, so a URL is
  written `wss:/$()/host/ws`): the Tailscale URL and token, and optionally
  the tunnel URL (`WATCHTALK_TUNNEL_URL`) with the Access values, using the
  same token. At launch, each new set of values fills its route once,
  unless that route already has values; a filled route becomes active only
  if the active route has no valid server. The values are compiled into the
  app bundle; a build without the file carries none.
- Settings shows the app's version and build number under About.
- Voice: Settings > Voice loads the active route's voice list
  (`GET /voices`, section 6.12; the last list and the choice are kept in
  `UserDefaults`, and every `session.ready` refreshes them) and checks the
  chosen voice, or the server's voice if nothing was chosen. Tapping a voice
  chooses it and plays its sample; the list stays open for comparing. The
  choice is sent as `options.voice` in every `session.start`. A server that
  offers no voices empties the list but keeps the choice for a server that
  does. Request failures show a short reason (HTTP status or error code).

### 10.3 Logging and privacy

- `Logger` (OSLog) only. Log state transitions, close codes, and error codes
  as `.public`; error text as `.private`. Never log audio, transcripts, the
  server URL, or the token.
- The microphone is used only during a call (`NSMicrophoneUsageDescription`
  in `Config/Info.plist`).

### 10.4 Capabilities

| Item | Where | Why |
| --- | --- | --- |
| `UIBackgroundModes` `audio` | `Config/Info.plist` | Keeps audio running with the wrist down and screen off |
| `UIBackgroundModes` `voip` | `Config/Info.plist` | CallKit VoIP calls and PushKit VoIP pushes |
| `NSMicrophoneUsageDescription` | `Config/Info.plist` | Microphone permission |
| `NSSiriUsageDescription` | `Config/Info.plist` | Shown in the Siri authorization prompt (section 4.6) |
| `WKApplication`, `WKWatchOnly` | Generated Info.plist keys | Single-target, watch-only app |
| `watchapp2-container` target `WatchTalkContainer` | `WatchTalk.xcodeproj` | Code-free iOS stub that embeds the watch app; App Store Connect accepts watch apps only inside one. `ITSAppUsesNonExemptEncryption` = NO (TLS only) |
| `NSExtension` (`com.apple.widgetkit-extension`) | `Config/WatchTalkWidgets-Info.plist` | Complication and Smart Stack widget (section 4.6) |
| `NSExtension` (`com.apple.intents-service`, `IntentsSupported`: `INStartCallIntent`) | `Config/WatchTalkIntents-Info.plist` | Siri start-call requests (section 4.6) |
| Siri capability (`com.apple.developer.siri`) | `Config/WatchTalk.entitlements` (app target `CODE_SIGN_ENTITLEMENTS`) | Required for an app with an Intents extension. Approved by the owner on 2026-10-29, limited to starting a call (section 4.6) |
| Push Notifications (`aps-environment`) | `Config/WatchTalk.entitlements` | PushKit VoIP pushes for incoming calls (section 4.7), and alert pushes for voicemail notifications (section 6.14). Approved by the owner on 2026-11-20. `development` in the file; the App Store Connect export signs TestFlight builds with `production` |

Siri authorization: right after a call ends (the phase returns to `idle`
or `failed` from `ending` or `active`), the app calls
`INPreferences.requestSiriAuthorization(_:)` if
`INPreferences.siriAuthorizationStatus()` is `.notDetermined`. It never asks
on app activation, where Siri may be about to start a
call, so the prompt never interrupts or precedes a conversation.
`SiriAuthorizing` keeps this testable. What stays manual: the
wearer approves the Siri prompt once on the device, and automatic signing
registers the Siri capability on the App ID on the first device build.

Notification authorization (section 6.14) follows the same rule: right
after a call ends, the app asks for alert and sound permission if it was
never asked, but not after a call whose end shows the Siri prompt, so the
two system prompts never stack.

---

## 11. Device Test Plan

The Simulator cannot validate the core of this app: it always allows
low-level networking (section 3), CallKit behaves differently from a device,
and echo cancellation needs the real microphone and speaker. Record each
check in `docs/DEVICE_TESTING.md` with the Watch model, watchOS version,
Xcode version, and pass or fail, and leaves out the server URL and token.

| # | Check | Expected |
| --- | --- | --- |
| D1 | WebSocket attempt outside a call (diagnostic build only) | Stays `.waiting` with `ENETDOWN`; the shipping app never makes this attempt |
| D2 | Conversation during a call, iPhone nearby | Works end to end |
| D2t | D2 over the supported route: tailnet URL from `tailscale serve`, Watch through its paired iPhone running Tailscale (section 9.2). Required | Works end to end. If it fails, section 9 is revisited |
| D3 | Same with iPhone Wi-Fi and Bluetooth turned off in Settings, Watch on its own Wi-Fi. Needs the public endpoint (section 9.1) | Needs the tunnel |
| D4 | Same on LTE, if the Watch has cellular. Needs the public endpoint (section 9.1) | Needs the tunnel |
| D5 | End of user speech to first agent audio, 20 turns per profile | p50 and p90 recorded per profile |
| D6 | Barge-in from the Watch speaker | Talking over the agent stops its audio; the agent's own voice does not cause an interruption |
| D7 | Barge-in with AirPods | Same as D6 |
| D8 | Wrist down, screen off | Conversation continues |
| D9 | 10-minute session | Battery drop and any thermal warnings recorded |
| D10 | Server unreachable, wrong token, server killed mid-call (no `session.end`) | Call ends as failed with the matching short reason (section 4.3); a server killed mid-call shows "Reconnecting…" first |
| D11 | Network change mid-call: the Watch-to-iPhone link switches between Bluetooth and Wi-Fi; Wi-Fi to LTE on a cellular Watch | "Reconnecting…", then the conversation continues and the agent still has its context (section 6.11) |
| D12 | Voices, `local` profile: pick a voice between calls; preview voices between calls; a profile without voices | The next call uses the picked voice; a tap plays the sample in that voice through the Watch speaker; without voices, calls work as before |
| D13 | Incoming call: `watchtalk-ring` with the app closed, once with the iPhone nearby and once out of range; decline one; let one ring out; ring during a call | Rings with the system incoming-call screen; answering starts a conversation and the agent speaks first; decline and ring-out end cleanly; a ring during a call gets `409 busy` |
| D14 | Voicemail: `watchtalk-ring --reason "..."` with the app closed; answer one; decline one; let one ring out; two missed rings in a row; restart the server between a miss and the call back; once with the iPhone out of range; once with notification permission denied | An answered ring opens with the reason; a missed one gives a one-line `Missed call` notification within 10 s; Play speaks through the Watch speaker and the transcript follows the audio until the Crown turns; Call back (from the screen and from the notification, also with the Watch locked) continues from the voicemail; only the newer of two voicemails remains; the voicemail survives the restart; without permission the Start-screen row still appears |

A graceful server shutdown is not a D10 failure: the server sends
`session.end` (`server_shutdown`) and the call ends as `.remoteEnded` with
no reason shown (sections 4.3 and 6.5).

---
