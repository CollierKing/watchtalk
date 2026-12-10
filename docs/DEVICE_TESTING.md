# Device Testing

Physical-Watch acceptance for the server and the Watch client. The Simulator cannot validate the core of the app: it always
allows low-level networking (TN3135, SPEC section 3), CallKit behaves
differently from a device, and echo cancellation needs the real microphone
and speaker (SPEC section 11).

Every check below needs a physical Apple Watch and a person. None has been
run yet; the results tables are empty until someone runs them.

```text
[Watch call] -> [paired iPhone + Tailscale] -wss-> [tailscale serve :8443] -> [watchtalk-server :8765] -> [provider]
                                                                                    |
                                                                                    +-> server log -> watchtalk-latency (D5)
```

## Prerequisites

| Need | Detail |
| --- | --- |
| Apple Watch | watchOS 26 or later, paired with an iPhone that stays nearby during every check |
| Tailscale | The Mac running the server and the paired iPhone signed in to the same tailnet, with HTTPS certificates enabled for the tailnet. The Tailscale VPN is on in the iPhone's Tailscale app |
| Xcode for the Watch's watchOS | watchOS 26.x: Xcode 26.6. watchOS 27: Xcode 27, which needs macOS 26.6 or later |
| Build | A TestFlight build of the branch under test, uploaded from the Mac ([Install](#install)). Developer Mode on the Watch only for an Xcode run |
| Signing | `Config/Signing.local.xcconfig` from the example: team ID and a unique bundle ID prefix ([README](../README.md#device-signing)) |
| Server URL and token | `Config/Server.local.xcconfig` from the example: the tailnet URL from [Endpoint](#endpoint) and one token from the server's `WATCHTALK_TOKENS` ([README](../README.md#server-url-and-token)) |
| Server | `server/.env` with `WATCHTALK_PROFILE=local` and Ollama set up ([server README](../server/README.md#local-profile)). Not `fake` for D5 to D9: it answers with a chime |
| Endpoint | `tailscale serve` in front of the server (SPEC section 9). See [Endpoint](#endpoint) |
| AirPods | Any AirPods, for D7 |
| Quiet room | For D5 and D6, so background noise does not end or start turns |

### Endpoint

Current route (owner decision 2026-10-29, SPEC section 9.2): the server is
reached at a tailnet URL from `tailscale serve`, as HealthSync does on iOS
, and the Watch reaches it through the paired iPhone running Tailscale.
The target route is the Watch straight to a public endpoint (owner decision
2026-11-08, SPEC section 9.1). Its edge side (Cloudflare Tunnel and
Access) is live, so D2 can also be run over it: check the connector is up (`watchtalk-service status`) as in the
[server README](../server/README.md#cloudflare-tunnel), set the
tunnel URL and both Access values in `Config/Server.local.xcconfig`, and
record Route as `cloudflare tunnel`. D3 and D4 need it. Tailnet
commands as in the
[server README](../server/README.md#reaching-the-server-from-the-watch-spec-section-9):

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:8765
# Watch URL (Config/Server.local.xcconfig): wss:/$()/<machine>.<tailnet>.ts.net:8443/ws
tailscale serve --https=8443 off   # after testing
```

The Watch can reach that name only through the iPhone; D2t confirms it does.
If D2t fails, stop: the remaining checks need a route to the server, and SPEC
section 9 has to be revisited.

Record the route in the results as `tailscale serve via iPhone`. Never record
the host name, URL, or token.

### Server log

Run the server in a terminal and keep its log outside the repository. One
log per profile keeps D5 simple:

```sh
cd server
mkdir -p ~/watchtalk-logs
# WATCHTALK_PROFILE in .env picks the profile; restart the server to switch.
uv run watchtalk-server 2>&1 | tee -ai ~/watchtalk-logs/local.log
```

`tee -i` ignores Ctrl-C, so the server's last lines still reach the log
while it shuts down.

At the default `INFO` level each session ends with one `session_summary`
line (session id, profile, client app and Watch model, duration, per-turn
`first_audio_ms`, interruption count, who ended it, close code). It holds no
audio, transcripts, prompts, or tokens. Do not run the checks with
`WATCHTALK_LOG_LEVEL=DEBUG`: that logs prompts and transcripts.

### Install

Device checks run on a TestFlight build of the branch under test, uploaded
from the owner's Mac. Since build 24 every row below was checked this way:
TestFlight builds register `production` push tokens, as the owner's Watch
uses every day, and need no Developer Mode or cable.

```text
[branch checkout + *.local.xcconfig] -> [scripts/testflight-upload.sh watchtalk] -> [build N processed] -> [TestFlight app on the iPhone: install N]
```

1. Check out the branch with both git-ignored files in `Config/`:
   `Signing.local.xcconfig` and `Server.local.xcconfig`. A fresh worktree
   has neither; copy them from the main checkout. Without
   `Server.local.xcconfig` the build has no server address or token, which
   is also why builds from CI cannot be used here.
2. Commit everything, then run `scripts/testflight-upload.sh watchtalk` from
   the repository root. It ends with `Uploaded WatchTalk <version> (<N>)`; N is
   the commit count.
3. Wait until App Store Connect has processed build N (a few minutes), then
   the owner installs it from the TestFlight app on the iPhone and records N
   in the row's notes.
4. Tap Start once and approve the microphone prompt. Tap End.

Running from Xcode onto the Watch (Developer Mode on, Window > Devices and
Simulators) works for checks without pushes, but registers `development`
push tokens.

Record for every row: the Watch model and watchOS version (Watch Settings >
General > About) and the Xcode version
(Xcode > About Xcode). The `session_summary` line's `device_model` (for
example `Watch7,8`) identifies the hardware too.

## Checks

Each row maps to SPEC section 11 (D-number) and to the acceptance checklist below.
"Summary" means that session's `session_summary` line in the server log;
`platform` is `watchOS` for the Watch, `macOS` for the test client.

### D1 TN3135 enforced outside a call

The shipping app never opens a socket outside a call, so this needs a
throwaway diagnostic build. Never commit it.

1. Add `WatchTalk/App/D1Probe.swift` (it joins the target automatically):

   ```swift
   import Network
   import os

   // MARK: - D1Probe

   /// D1 diagnostic only (docs/DEVICE_TESTING.md). Never commit this file.
   @MainActor
   enum D1Probe {
       private nonisolated static let logger = Logger(subsystem: "WatchTalk", category: "D1")
       private static var connection: NWConnection?

       /// Opens a TLS connection outside any call and logs every state change.
       static func run(host: String, port: NWEndpoint.Port = 443) {
           let connection = NWConnection(host: NWEndpoint.Host(host), port: port, using: .tls)
           connection.stateUpdateHandler = { state in
               logger.notice("D1 state: \(String(describing: state), privacy: .public)")
           }
           connection.start(queue: .main)
           self.connection = connection
       }
   }
   ```

2. In `WatchTalk/App/WatchTalkApp.swift`, change `ContentView(session: session)`
   to `ContentView(session: session).task { D1Probe.run(host: "<endpoint host>") }`
   with `port: 8443` for the [Endpoint](#endpoint).
3. Run on the Watch from Xcode with the iPhone nearby. Do not tap Start.
   Watch Xcode's console for `D1 state:` lines for 60 s.
4. Remove the diagnostic and confirm the tree is clean:
   `rm WatchTalk/App/D1Probe.swift && git checkout -- WatchTalk/App/WatchTalkApp.swift && git status`.

Pass: the state goes `preparing` then `waiting(...)` with
`ENETDOWN` / "Network is down" (POSIX 50), and never `ready` within 60 s.

D1b, the shipping app does not depend on it: install the normal build, open
the app, and leave it on the Start screen for 60 s. Pass: the server log
shows no new `connected` or `Rejected upgrade` line until Start is tapped.

### D2t, D2 Conversation during a call

Run D2t first; it confirms the only supported route (SPEC section 9). Both
are required.

| Row | Setup and steps | Pass |
| --- | --- | --- |
| D2t | iPhone nearby with Tailscale on, Watch URL from [Endpoint](#endpoint). Tap Start, ask one short question, wait for the reply, tap End. Then turn Tailscale off in the iPhone's Tailscale app, tap Start again, and turn Tailscale back on | First call: Listening, the reply is heard, the summary shows `"platform":"watchOS"`. Second call: ends as failed with "Server unreachable", which shows the Watch reaches the server through the iPhone's tailnet |
| D2 | As D2t, Tailscale on. Tap Start; the screen goes Starting, Connecting, Listening. Ask three short questions, waiting for each full reply. Tap End | Listening within a few seconds of Start, every reply is heard, End returns to the Start screen with no failure reason, and the summary shows `"platform":"watchOS"`, three `first_audio_ms` values, `ended_by` `client:user_hangup`, and `close_code` 1000 |

Note any choppy start of replies (the 60 ms playback hold).

D3 (iPhone Wi-Fi and Bluetooth off, Watch on its own Wi-Fi) and D4 (LTE)
need Route set to Cloudflare Tunnel: without the iPhone the Watch cannot
reach the tailnet name.

### D5 Latency, 20 turns per profile

For `local`:

1. Set `WATCHTALK_PROFILE`, start the server with its own log as in
   [Server log](#server-log).
2. Check the profile records per-turn values: from `server`,
   `uv run watchtalk-testclient --wav tests/fixtures/question.wav` prints
   `first_audio_ms` with one value, and
   `uv run watchtalk-latency ~/watchtalk-logs/<profile>.log` shows a turn
   for the `macOS` client. If it shows 0 turns, stop: the profile does not
   report end of user speech, which is a server bug.
3. On the Watch (D2 route), hold 20 turns over one or more
   calls: a short question, then silence until the reply ends. Do not talk
   over replies. A greeting is not counted.
4. Report:

   ```sh
   uv run watchtalk-latency --platform watchOS --last 20 ~/watchtalk-logs/<profile>.log
   ```

   ```text
   profile            sessions  turns  p50 ms  p90 ms  max ms  interrupts  answered  cancels  clients
   local                     2     20     ...     ...     ...           0      100%        0  Watch7,8 watchOS 26.5
   ```

   `answered` and `cancels` are the answer rate and false cancels over
   the same sessions (server README, "Session runs"). With MLflow
   configured, each session is also a run in `watchtalk-sessions`.

Pass: 20 turns per profile and p50 and p90 recorded. SPEC section 11 sets no
latency limit; the targets in "Call-quality baseline" below are judged
separately and do not fail D5. The helper prints `<profile>: N turns; D5 needs 20` until
there are enough.

What the number measures, per turn:

```text
[user stops] -> (VAD silence window) -> [server: user stopped] ==first_audio_ms==> [server sends first audio frame] -> (network) -> [Watch 60 ms hold] -> [speaker]
```

- Start: the server's end-of-user-speech decision, the first
  `UserStoppedSpeakingFrame` or `VADUserStoppedSpeakingFrame` after the
  user started (Silero VAD).
- End: the server writing that turn's first downlink audio frame to the
  socket.
- Not included: the VAD's silence window before its decision, network time
  each way, the Watch's 60 ms playback hold at the start of a turn
  (`PlaybackQueue.preroll`, SPEC section 5.4), and the Watch's audio output
  latency. What the wearer hears is longer by at least the hold plus the
  downlink network time.
- p50 and p90 are nearest-rank: of 20 sorted values, the 10th and 18th.

### D6, D7 Barge-in

| Row | Audio route |
| --- | --- |
| D6 | Watch speaker, no Bluetooth audio connected |
| D7 | AirPods connected to the Watch (Watch Settings > Bluetooth) |

1. Call A, listening only: ask "Count slowly from one to thirty." Stay
   silent until it finishes, then ask a second long question and stay
   silent again. Tap End.
2. Call B, talking over: ask the same, and about 2 s into the reply say
   "Stop, tell me a joke instead." Do this three times in the call. Tap End.

Pass: in call A both replies play to the end and the summary shows
`"interruptions":0` (the agent's own voice did not interrupt it). In call B
the agent's audio stops within about a second each time, the screen returns
to Listening, the agent answers the new request, and the summary shows
`"interruptions":3`.

### D8 Wrist down, screen off

Start a call, ask "Count slowly from one to thirty", and lower the wrist
until the screen turns off. With the wrist still down, after the reply ask
another short question. After about 2 minutes raise the wrist and tap End.

Pass: the reply keeps playing with the screen off, the second question is
answered with the wrist down, the call is still active when the wrist comes
up, and the summary shows `ended_by` `client:user_hangup`.

### D9 Ten-minute session

Charge the Watch above 80 %, take it off the charger, and note the battery
level (Watch Control Center). Start a call and keep it going for 10 minutes,
asking something about every 30 s. Tap End and note the battery level again.

Pass: the call lasts the full 10 minutes without ending on its own (summary
`duration_s` of at least 600), and the battery drop and any thermal warning
(a temperature alert on the Watch, or the Watch noticeably hot) are recorded.

### D10 Failures

| Row | Steps | Pass |
| --- | --- | --- |
| D10a Server unreachable | Stop the server (Ctrl-C) and leave `tailscale serve` pointing at the stopped port. Tap Start | Within about 5 s of Connecting, the call ends and Start shows "Server unreachable" |
| D10b Wrong token | Set `WATCHTALK_SERVER_TOKEN` to a value not in `WATCHTALK_TOKENS`, rebuild, run, tap Start. Restore the token afterwards | Start shows "Server rejected the token"; the server log shows `Rejected upgrade` |
| D10c Server killed mid-call | During a call, kill the server process: `kill -9 $(lsof -tiTCP:8765 -sTCP:LISTEN)` (use `WATCHTALK_PORT` if changed) | The call shows "Reconnecting…" (within about 15 s: 10 s ping, 5 s pong), then after 20 s ends and Start shows "Connection lost" |
| D10d Server shut down mid-call | During a call, press Ctrl-C in the server terminal | The server sends `session.end` `server_shutdown`; the call ends normally and Start shows no failure reason (SPEC sections 4.3 and 6.5: `.remoteEnded`, not failed) |

### D11 Network change mid-call

SPEC section 6.11. Each row starts during a call, after one agent reply.

| Row | Steps | Pass |
| --- | --- | --- |
| D11a Bluetooth to Wi-Fi | With the Watch and iPhone near each other on the same Wi-Fi, turn Bluetooth off on the iPhone (Settings > Bluetooth) | The call shows "Reconnecting…", then "Listening" within about 20 s. Ask "What did I just ask you?": the agent answers from the conversation. The server log shows `connection lost` then `resumed` for the same session |
| D11b Wi-Fi to Bluetooth | Turn Bluetooth back on, then turn Wi-Fi off on the Watch | Same as D11a |
| D11c Wi-Fi to LTE | Cellular Watch, public endpoint only: walk out of Wi-Fi range | Same as D11a |
| D11d No way back | Turn on Airplane Mode on the Watch | "Reconnecting…", then after 20 s Start shows "Connection lost"; the server log shows `not resumed in time` 30 s after the drop |
| D11e iPhone loses internet | Route Cloudflare Tunnel, Watch on its own Wi-Fi. Turn on Airplane Mode on the iPhone and leave its Bluetooth on | "Reconnecting…", then "Listening" within about 20 s, and the agent answers from the conversation. The summary shows `net_direct` `true` |
| D11f Start with the iPhone offline | As D11e, but with no call running. Tap Start | Listening within a few seconds, a reply is heard, and the summary shows `net_direct` `true` and `net_proxy` `false` (SPEC section 9.3) |

### D12 Voices

SPEC sections 6.5, 6.12, and 10.2. Server on the `local` profile unless
a row says otherwise. Read each call with `grep session_summary <log> | tail -1`:
`voice` is the id in use at the end. Build 21 tried previews during a call
from a button on the app's call screen; the system call screen covers the
app for the whole call, so from build 22 previews are made between calls.

| Row | Steps | Pass |
| --- | --- | --- |
| D12a Choose between calls | Make one call so the Watch loads the voices, end it. Settings (gear) > Voice: pick a British male voice, for example George (UK). Make a call and ask one short question | Settings > Voice lists the server's voices with a check on the pick. The reply is in the picked voice; the summary shows its id as `voice` and `voice_changes` 0 |
| D12b Preview between calls | No call running, Watch speaker (no Bluetooth audio connected). Settings (gear) > Voice: tap one voice, wait for the sample, tap a second voice, wait. Then make a call and ask a question | The list loads without a call; each tap shows a spinner, then plays a short sample in that voice through the Watch speaker (a second tap on the same voice plays at once); the call's reply uses the second voice and the summary shows its id as `voice`. If no sample plays, record the reason shown under the list |
| D12c No voice list | Restart the server on a profile without `voices`: an untracked copy of `local.toml` (for example `profiles/local-plain.toml`) without `default_voice` and `voices`, with `voice = "af_heart"` under `[tts.settings]`. Make a call and ask one question | The call works as before; Settings > Voice shows "Make a call to load the server's voices." |

### D13 Incoming call

SPEC sections 4.7 and 6.13. Needs the APNs key in the server's `.env`
(`server/README.md`, "Agent-initiated calls") and a TestFlight build with
Push Notifications. Ring with `uv run watchtalk-ring` in `server`;
it prints the call id and how many devices APNs accepted. Read each answered
call with `grep session_summary <log> | tail -1`: `origin` is `ring`.

| Row | Steps | Pass |
| --- | --- | --- |
| D13a Register | Open the app once after installing the build, with a server configured; then close it | The server log shows `VoIP push token registered (production)` |
| D13b Ring, iPhone nearby | Watch face showing, app closed. Run `watchtalk-ring`. Answer on the Watch and say nothing | The Watch rings with the system incoming-call screen showing "WatchTalk"; after answering, the agent speaks first within a few seconds, then answers a question. The summary shows `origin` `ring` |
| D13c Ring, iPhone out of range | iPhone Bluetooth and Wi-Fi off, Watch on its own Wi-Fi, active route Cloudflare Tunnel. Repeat D13b | Same as D13b |
| D13d Decline | Run `watchtalk-ring` and decline on the Watch | The ring stops; the app shows Start with no failure reason; no session in the server log |
| D13e Ring out | Run `watchtalk-ring` and leave it | The ring stops after about 30 s; the app shows Start with no failure reason |
| D13f During a call | Start a call from the Watch, then run `watchtalk-ring` | `watchtalk-ring` prints `HTTP 409 busy`; the call continues |

### D14 Voicemail

SPEC section 6.14. Same setup as D13. Ring with
`uv run watchtalk-ring --reason "..."`, for example `--reason "Your 3pm with
Dana moved to 4; ask whether to move the gym session"`.

| Row | Steps | Pass |
| --- | --- | --- |
| D14a Register | Open the app once after installing the build; make and end one call, and allow notifications when asked | The server log shows `Alert push token registered (production)` |
| D14b Answered ring | App closed. Ring with a reason and answer | The agent opens with the reason, not a generic greeting |
| D14c Decline | App closed. Ring with a reason and decline | Within 10 s a `Missed call` notification arrives with a one-line preview ending in `…` (or the whole transcript if short), never more than one line in the long look on the smallest Watch |
| D14d Play | Tap the D14c notification | The voicemail screen opens and plays through the Watch speaker; the transcript scrolls along with the audio, keeping the spoken words on screen. Turning the Crown stops the auto-scroll; Play again resumes it |
| D14e Call back from the screen | On the voicemail screen tap Call back, then answer "yes, do that" | The call connects; the agent opens with one short line about its message and understands the reply without restating anything. After the call the Start screen has no voicemail row |
| D14f Ring out, Call back from the notification | Ring with a reason and leave it; with the Watch locked, choose Call back on the notification | The notification arrives about 30 s after the ring stops at most; the Watch asks for its passcode, then the call starts and continues from the voicemail |
| D14g Two misses | Decline two rings with different reasons | Two notifications, one per voicemail; the Start screen row reads "2 voicemails" and opens a list, newest first, whose rows open each voicemail |
| D14h Restart | Decline a ring, restart the server, then call back from the Start screen row | The voicemail is still there and the call continues from it |
| D14i Out of range | iPhone Bluetooth and Wi-Fi off, Watch on its own Wi-Fi, active route Cloudflare Tunnel. Repeat D14c and D14d | Same as D14c and D14d |
| D14j Permission denied | Turn off WatchTalk's notifications in the Watch's Settings. Decline a ring, then open the app | No notification; the Start screen shows the voicemail row and it plays |
| D14k One of several | After D14g, open the older voicemail from the list and tap Call back; after the call, open the row and Delete the one left | The call continues from the older voicemail; afterwards the row reads "1 voicemail" and opens the newer one directly. After Delete the Start screen has no row |

### D15 Call failures

The session summary's `client_stats` carry `trail`, and after a
failed call the next call's summary carries `prev_failure`, `prev_trail`,
`prev_after`, `prev_age_s` and `prev_count` (SPEC section 6.5 lists the
trail letters).

| Row | Steps | Pass |
| --- | --- | --- |
| D15a Trail | Make and end one call | The summary's `client_stats.trail` starts with `t0` and contains `o`, `u` and `r` |
| D15b First call after idle | Leave the Watch untouched for at least an hour, then tap Start | The call connects. If the server log shows `start_timeout` for it, the same call continues on a second connection (the trail has `R`) |
| D15c Failed call reported | Stop the server on the Mac (`launchctl bootout gui/$(id -u)/local.watchtalk-server`), tap Start and wait for the failure; start it again (`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.watchtalk-server.plist`), then make and end a call. Airplane Mode does not work: watchOS refuses the call and asks to turn it off | The second call's summary has `prev_failure` and a `prev_trail` ending in `f` |
| D15d No stuck call screen | Repeat D15c | When the call fails the app shows Start with the reason within 2 s, with no system "Call failed" screen; the next call's `prev_after` has no `g` later than `g20` |

### D16 Server dot

SPEC section 6.15. Active route Cloudflare Tunnel.

| Row | Steps | Pass |
| --- | --- | --- |
| D16a Live | Open WatchTalk | Within a few seconds the dot under Start is green with "Server live" |
| D16b Tunnel down | With Start showing, stop the connector on the Mac: `launchctl bootout gui/$(id -u)/local.watchtalk-tunnel`. Wait up to 60 s. Start it again: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.watchtalk-tunnel.plist`, and wait up to 60 s | Red with "Server error (HTTP 530)", then green again without touching the Watch |
| D16c Wrist raise | Stop the connector as in D16b and wait for red. Lower the wrist, start the connector, wait 10 s, raise the wrist | Green within a few seconds of the raise, not up to 60 s later |
| D16d Stale failure | Stop the connector as in D16b, tap Start: the call fails with "Server unreachable" and "HTTP 530". Start the connector and wait up to 60 s | When the dot turns green, the red "Server unreachable" and "HTTP 530" go away; Start shows only the green dot |
| D16e No greeting without the server | Stop the connector as in D16b and wait for red. Tap Start. Then start the connector, wait for green, and tap Start again | The first call plays no "Hail, my lord" and fails with "Server unreachable"; its `prev_trail` has no `h`. The second plays the greeting within about a second of the call screen, as before (`h` before `u` in its trail) |

### D17 Scheduled calls

SPEC section 6.16. Server with the HealthSync URL and token in
Settings and APNs set up; the Watch registered for rings (D13a, D14a). Use
Settings > Scheduled calls on the server.

| Row | Steps | Pass |
| --- | --- | --- |
| D17a Ring now | Under Meals, tap Ring now and answer | The agent opens with the meal prompt; the panel's last result reads "Answered" |
| D17b Log on the call | Answer a Meals ring (D17a or a real check) and say what you ate | The agent logs it with `log_meal` and closes the check-in; the result reads "Logged on the call" |
| D17c Scheduled meal | Save the lunch window to end two minutes from now, log nothing, and wait | The Watch rings within a minute of the end; with lunch already logged it does not ring and the result reads "Nothing to ask" |
| D17d Voicemail and call back | Let a check-in ring go unanswered; call back from the voicemail and say "no workout today" | The voicemail speaks the rule's words as written; on the call back the agent closes the check-in, the result reads "Nothing to log", and the workout check does not ring for the next days |
| D17f A new reminder | New call; name it, keep Always, set a time two minutes from now, write the texts, Save; wait | The Watch rings at that time with the caller title under "WatchTalk" and opens with the prompt |
| D17g Chore due | New call; Chore due, a chore on the list that is due, a time two minutes from now; Save; answer and say you did it | The agent logs the chore with `log_chore` and the result reads "Done or logged on the call" |
| D17e Greeting at once | After one call that ends normally (the Watch then keeps the acknowledgment), tap Ring now and answer | "Hail, my lord" (the saved phrase) starts within about a second of answering, before the connection is up, and is not heard twice; the reason follows. The session summary's `trail` has `h` before `o`, and `acknowledgment_ms` is under 1000 |

### D18 Opening from the watch face

SPEC section 4.6, owner decision 2026-12-03. The WatchTalk complication on the
watch face (Edit face > Complications > WatchTalk).

| Row | Steps | Pass |
| --- | --- | --- |
| D18a Complication | Tap the WatchTalk complication | WatchTalk opens on its Start screen; no call starts |
| D18b Siri | Say "Hey Siri, call WatchTalk" | A call starts, as before |

### D19 Prepared first lines

SPEC section 6.17. Check-in rings from Settings > Scheduled calls > Ring now.

| Row | Steps | Pass |
| --- | --- | --- |
| D19a Ring | Ring now; answer after 3 rings or more | The agent's line about the check-in starts within about a second of answering, with no "Hail, my lord" before it. Trail has `p` and no `h`; the server log shows `Opening ring:<id>: ready` and `Opening for the Watch: sent (200)`, and the timeline `opening:watch` |
| D19b Call back from the app | Let a ring ring out; open WatchTalk, open the voicemail, tap Call back | As D19a: the line plays at once in place of the greeting (`p` in the trail, `opening:watch`) |
| D19c Call back from the notification | Let a ring ring out; tap Call back on the notification at once | The line plays in place of the greeting, about a second after the tap (`p` in the trail); if it came later than that, the greeting plays and the server's line follows with no pause (`opening:prepared` right after `ready`) |

## Coverage

| Acceptance checklist item | Rows |
| --- | --- |
| Outside a call, a WebSocket attempt stays `.waiting` with `ENETDOWN` | D1, D1b |
| Conversation during a call, iPhone nearby | D2t, D2 |
| ...iPhone Wi-Fi and Bluetooth off in Settings, Watch on its own Wi-Fi | D3 |
| ...on LTE, if the Watch has cellular | D4 |
| Latency p50 and p90 over 20 turns per provider config | D5 |
| Barge-in, and the agent's own voice does not interrupt; repeat with AirPods | D6, D7 |
| Continues with the wrist down and the screen off | D8 |
| 10-minute session: battery drop and thermal warnings | D9 |

| SPEC section 11 | Rows |
| --- | --- |
| D1 | D1, D1b |
| D2, D2t | D2, D2t |
| D3, D4 | D3, D4 |
| D5 | D5 |
| D6, D7 | D6, D7 |
| D8 | D8 |
| D9 | D9 |
| D10 | D10a to D10c |
| D10 note: graceful shutdown | D10d |
| D11 | D11a to D11f |
| D12 | D12a to D12c |
| D13 | D13a to D13f |
| D14 | D14a to D14k |
| Section 6.15: server dot | D16a to D16e |
| Section 6.16: scheduled calls | D17a to D17g |
| Section 4.6: opening from the watch face | D18a, D18b |
| Section 6.17: prepared first lines | D19a, D19b, D19c |
| Section 13: jitter buffer tuning | D2 and D5 notes |

## Results

Fill in one row per run. Result is `pass`, `fail`, or `not run` with the
reason in Notes. Route is `tailscale serve via iPhone` unless a row says
otherwise. Never record the server URL, host name,
or token.

| Check | Date | Watch model | watchOS | Xcode | Profile | Route | Result | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |

### D5 latency

| Profile | Date | Watch model | watchOS | Xcode | Route | Turns | p50 ms | p90 ms | Result | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `local` | | | | | | | | | | |

### Call-quality baseline

Fixture benchmark (`uv run watchtalk-benchmark --repeat 5`, server README
"Benchmark"), `local` profile on the test Mac (M1 Ultra), test client over
`localhost`, not a Watch. Server `f32ec36`; Whisper large-v3-turbo, Ollama
`qwen3.6:35b-mlx`, Kokoro `af_heart`. MLflow experiment `watchtalk-sessions`,
`tags.benchmark = '20261124T031803Z'`, 2026-11-23.

| Fixture | Sessions | Turns | Answer rate | False cancels | Cut off | p50 ms | p90 ms | Max ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `quiet-question` | 5 | 5 | 100% | 0 | 0 | 1297 | 1687 | 1687 |
| `background-voices` | 5 | 30 | 70% | 9 | 16 | 999 | 1752 | 2034 |
| `barge-in` | 5 | 10 | 100% | 0 | 5 | 1189 | 1319 | 1377 |
| `tool-question` | 5 | 5 | 100% | 0 | 0 | 1433 | 1666 | 1666 |

- p50, p90 and max are nearest-rank `first_audio_ms` over each fixture's
  pooled turns. All fixtures except `background-voices`, pooled: p50 1256 ms,
  p90 1645 ms over 20 turns.
- `background-voices` reproduces per session 50-83% answered, with
  1-3 false cancels and 2-4 replies cut off within about 0.3 s of starting.
  `barge-in`'s one cut-off reply per session is the intended barge-in.
- `tool-question` called `current_time` in 5 of 5 sessions, with no tool
  errors. No ordering violations in any session.
- Watch calls in the server log before session runs existed, 2026-11-22 to
  2026-11-24 (mixed server commits, room not recorded): 22 sessions, 71/77
  turns answered (92%), 6 false cancels, `first_audio_ms` p50 2292, p90 4796,
  max 15409 (a `list_todos` timeout), 49 of 71 turns over 2 s.
- Why those turns are slow: 16 waited about 3 s for a turn Smart Turn judged
  unfinished (p50 4726). Of the other 55, all 28 tool turns were over
  2 s (p50 2293, p90 3600) and 5 of 27 turns without a tool were
  (p50 1210, p90 2357).
- The Watch baseline is the first week with at least 20 turns in the
  `source = 'watch'` runs in `watchtalk-sessions`.

Targets and degradation thresholds (owner decision 2026-11-24). A
target is a fixed bar; a flag compares with the baseline. Nothing alerts
automatically: read the weekly numbers on the dashboard's Calls page and the
benchmark's on its Benchmark page (server README, "Web app"). MLflow's own
charts show one point per call and cannot give a week's numbers. The
dashboard's copy of these numbers is `server/watchtalk_server/targets.py`; change
both together.

| Measure | Target | Flag a degradation when |
| --- | --- | --- |
| Watch `first_audio_p90_ms`, weekly | under 2000 ms | weekly p90 up more than 500 ms on the baseline |
| Watch answer rate, quiet room, weekly | at least 95% | down more than 5 points on the baseline |
| Benchmark `quiet-question`, `tool-question`, `barge-in` | 100% answered, p90 under 2000 ms | any miss, or p90 up more than 300 ms on the baseline |
| Benchmark `background-voices` | none yet | answer rate below 70% (this baseline) |

Judge a week only when it has at least 20 turns; with fewer, p90 is close
to the single slowest turn.
