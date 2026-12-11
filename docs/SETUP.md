# Setup

From a clone to WatchTalk on your wrist. The [README](../README.md#setup)
has the short version; this page has every step. The design is in
[SPEC.md](SPEC.md).

```text
[server on the Mac] -> [Simulator] -> [route to the Mac] -> [signing] -> [App Store Connect] -> [TestFlight] -> [Watch settings]
```

## Layout

```text
WatchTalk.xcodeproj   Watch-only app, widget and Siri extensions, unit tests
WatchTalk/            Watch app sources (call, audio, session, settings, voicemail)
WatchTalkIntents/     Siri INStartCallIntent extension
WatchTalkWidgets/     Complication and Smart Stack widget
Shared/               Code compiled into the app and both extensions
Config/               xcconfigs, Info.plists, entitlements, export options
server/               Pipecat voice agent server, web app, evals
docs/                 SPEC.md (design), DEVICE_TESTING.md (physical-Watch checks)
scripts/              Release and TestFlight upload scripts, Simulator capture
```

## Requirements

| Tool | Version |
| --- | --- |
| macOS | Tahoe 26.2 or later (Apple Silicon for the local models) |
| Xcode | 26.6, watchOS 26 SDK |
| Swift | 6, strict concurrency `complete` |
| Server | Python 3.13 with `uv`, Node 22 with `pnpm`, Ollama |

A physical Watch also needs the paired iPhone and a paid Apple Developer
Program membership for TestFlight.

## 1. Run the server

The Pipecat server is in [`server/`](../server/README.md): setup, provider
profiles, models, the WAV test client, and the web app.

```sh
cd server && uv sync --frozen && cp .env.example .env && uv run watchtalk-server
```

## 2. Build and test in the Simulator

Open `WatchTalk.xcodeproj` in Xcode 26.6, or from the repository root:

```sh
xcodebuild test -scheme WatchTalk \
  -destination 'platform=watchOS Simulator,name=Apple Watch Series 11 (46mm),OS=26.5'
```

Simulator builds need no signing setup. The watchOS Simulator runtime is
installed with `xcodebuild -downloadPlatform watchOS`.

The Simulator always allows low-level networking, so it cannot show whether
the app keeps to the TN3135 rule that WebSockets work only during a call.
That, echo cancellation, and latency are checked on a physical Watch
(SPEC section 11).

## 3. Reach the Mac from the Watch

The Watch needs a `wss://` URL for the server. Two routes are supported:
the tailnet through the paired iPhone (`tailscale serve`), or a Cloudflare
Tunnel behind Cloudflare Access, which also works with no phone nearby.
Setup for both is in
[server/README.md](../server/README.md#reaching-the-server-from-the-watch-spec-section-9),
and the reasoning in [SPEC section 9](SPEC.md#9-server-reachability).

```text
[Watch] -> iPhone + Tailscale -> tailscale serve -> [Mac]
[Watch] -> Cloudflare Access -> tunnel -> cloudflared -> [Mac]
```

## 4. Device signing

Copy `Config/Signing.local.xcconfig.example` to
`Config/Signing.local.xcconfig` (git-ignored) and set your team ID and a
unique bundle ID prefix. The Watch app's bundle ID is
`<prefix>.watchtalk.watchkitapp`, inside the iOS container
`<prefix>.watchtalk` that App Store Connect requires.

Running from Xcode straight onto a paired Watch (Developer Mode on, Window >
Devices and Simulators) works for checks without pushes; TestFlight is the
everyday route.

## 5. App Store Connect

One-time setup, both parts in [App Store Connect](https://appstoreconnect.apple.com).

**The app record.** Watch-only apps are listed under the iOS platform.

1. Register the bundle IDs: run `scripts/testflight-upload.sh --archive-only`
   once (automatic signing registers them), or add `<prefix>.watchtalk`
   under Certificates, Identifiers & Profiles > Identifiers.
2. In Apps, choose + > New App: platform iOS, any name and SKU, and the
   bundle ID `<prefix>.watchtalk`.

**The API key.** The upload script signs and uploads with an App Store
Connect API key, so no Apple Account needs to be signed in to Xcode. In
Users and Access > Integrations > App Store Connect API, create a Team key
with the Admin role (automatic signing creates the distribution certificate
and profiles through it), and download the `.p8` (only once). Then:

```sh
mkdir -p ~/.appstoreconnect/private_keys
mv ~/Downloads/AuthKey_<KEY_ID>.p8 ~/.appstoreconnect/private_keys/
chmod 600 ~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8
printf 'ASC_KEY_ID=%s\nASC_ISSUER_ID=%s\n' <KEY_ID> <ISSUER_ID> > ~/.appstoreconnect/asc.env
```

- `ASC_KEY_ID`, `ASC_ISSUER_ID` and `ASC_KEY_PATH` in the environment
  override the file. The key and its IDs never go in the repository.

## 6. TestFlight

Upload from the Mac with `scripts/testflight-upload.sh`. It archives the
`WatchTalk` scheme for Any watchOS Device and uploads it with the API key.
The archive is the `WatchTalkContainer` iOS stub with the Watch app inside.

```text
[xcodebuild archive] -> [xcodebuild -exportArchive + API key] -> [App Store Connect] -> [TestFlight]
```

- The build number is the commit count, so commit before uploading again:
  App Store Connect rejects a number it already has.
- `--archive <path>` uploads an existing archive; `--archive-only` archives
  without uploading. Archives and export logs go to `build/testflight/`
  (git-ignored).
- The script says whether the build carries `Server.local.xcconfig`. Install
  from the TestFlight app on the paired iPhone; the app goes to the Watch.

## 7. Server URL and token

Set the server on the Watch: on the start screen, tap the gear. Choose the
route (Tailscale or Cloudflare Tunnel), then open that route under Servers
and enter its WebSocket URL and one of the server's bearer tokens; the
Cloudflare Tunnel route also takes the Access client ID and secret. When a
text field is active, the paired iPhone offers its keyboard, so long values
can be pasted there (copied on a Mac, they arrive through Universal
Clipboard). Tokens and Access values are kept in the Watch's Keychain on
this device only; URLs and the chosen route in app preferences. Nothing is
logged, and the screen is not available during a call.

```text
[gear] -> Route: Tailscale | Cloudflare Tunnel -> Servers: URL, token (+ Access ID, secret) -> Save
```

- The URL must use `wss`; `ws` is accepted only for `localhost`,
  `127.0.0.1`, or `::1`, for a local server in the Simulator.
- The Access values are the Client ID and Client Secret of the Cloudflare
  Access service token for the tunnel. Enter both or neither.
- Without a valid server for the chosen route, Start shows "Server not
  configured" and no call is placed.

### Pre-filled builds

A build can pre-fill the settings so nothing has to be typed on the Watch.
Copy `Config/Server.local.xcconfig.example` to
`Config/Server.local.xcconfig` (git-ignored) and set the values:
`WATCHTALK_SERVER_URL` and `WATCHTALK_SERVER_TOKEN` fill the Tailscale route, and
`WATCHTALK_TUNNEL_URL` with the two Access values fills the Cloudflare Tunnel
route (with the same token). On the app's next launch each route is filled
once, unless it already has values; the active route changes only if it
had no valid server. Settings shows the app's version and build under
About.
They are compiled into the app bundle, so this is for private builds only
(TestFlight internal testing); a build made without the file carries no
server or token.

```text
WATCHTALK_SERVER_URL = wss:/$()/agent.example.com/ws
WATCHTALK_SERVER_TOKEN = <token>
// Cloudflare Tunnel route only (SPEC section 9.1); both or neither.
WATCHTALK_ACCESS_CLIENT_ID = <client id>
WATCHTALK_ACCESS_CLIENT_SECRET = <client secret>
```

- `//` starts a comment in an xcconfig, so write the URL's `//` as `/$()/`,
  for example `ws:/$()/localhost:8000/ws`. A token containing `//` needs the
  same treatment (or use a hex token, `openssl rand -hex 32`).

## Entry points

Siri ("call WatchTalk") starts a call without opening the app first, through
`Shared/CallLink.swift`, and then follows the same CallKit path as Start.
The complication and Smart Stack widget only open the app.

```text
[Siri] -> WatchTalkIntents -> INStartCallIntent activity -> CallLink -> Start
[Complication] -> app opens -> Start screen
```

Siri only opens WatchTalk and starts a call; it never answers on its own
(owner rule, SPEC section 4.6). The app has the Siri capability
(`Config/WatchTalk.entitlements`) and asks for Siri authorization once,
right after the first call ends. On a device, approve the Siri prompt once;
automatic signing registers the capability on the first device build. The
Simulator cannot drive either entry point: it has no Siri, and
`simctl openurl` is not supported for watchOS.

```text
[Start] -> CXStartCallAction -> didActivate -> engine + wss -> session.ready -> audio both ways -> End -> close wss
```

## Device testing

The physical-Watch checks, with setup, steps, pass criteria, and
results tables, are in [DEVICE_TESTING.md](DEVICE_TESTING.md).

## Watch captures

Ask an agent to `/watch-capture` (the skill in `.claude/skills/watch-capture/`)
for screenshots or video of the app in the watchOS Simulator. Runs go to
`build/recordings/` (git-ignored).
