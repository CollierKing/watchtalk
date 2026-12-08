# WatchTalk

A standalone Apple Watch app for low-latency voice conversations with an AI
agent that you can interrupt mid-reply, and the self-hosted server it talks
to. The Watch holds a CallKit call open and streams audio over a WebSocket to
a Pipecat server in [`server/`](server/README.md), which runs speech-to-text,
the agent and text-to-speech on local open models. The full design is in
[docs/SPEC.md](docs/SPEC.md).

```text
[Watch: CallKit call + AVAudioEngine] <-wss audio-> [Pipecat server] -> [STT -> LangChain agent + tools -> TTS]
```

## Layout

```text
WatchTalk.xcodeproj   Watch-only app, widget and Siri extensions, unit tests
WatchTalk/            Watch app sources (call, audio, session, settings, voicemail)
WatchTalkIntents/     Siri INStartCallIntent extension
WatchTalkWidgets/     Complication and Smart Stack widget
Shared/               Code compiled into the app and both extensions
Config/               xcconfigs, Info.plists, entitlements, export options
wearos/               Standalone Wear OS app (Kotlin, Compose for Wear OS)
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

## Quick start

1. Start the server (details, profiles and models in
   [server/README.md](server/README.md)):

   ```sh
   cd server && uv sync --frozen && cp .env.example .env && uv run watchtalk-server
   ```

2. Run the Watch app in the Simulator (see "Build and test"), or on a Watch
   after "Device signing".
3. On the Watch, tap the gear and enter the server's `wss://` URL and one of
   its bearer tokens (see "Server URL and token").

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
automatic signing registers the capability on the first device build. The Simulator cannot drive either entry point: it has no Siri, and
`simctl openurl` is not supported for watchOS.

```text
[Start] -> CXStartCallAction -> didActivate -> engine + wss -> session.ready -> audio both ways -> End -> close wss
```

## Build and test

Open `WatchTalk.xcodeproj` in Xcode 26.6, or from this directory:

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

## Device testing

The physical-Watch checks, with setup, steps, pass criteria, and
results tables, are in [docs/DEVICE_TESTING.md](docs/DEVICE_TESTING.md).

## Server URL and token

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

## Device signing

Copy `Config/Signing.local.xcconfig.example` to
`Config/Signing.local.xcconfig` (git-ignored) and set your team ID and a
unique bundle ID prefix. The Watch app's bundle ID is
`<prefix>.watchtalk.watchkitapp`, inside the iOS container
`<prefix>.watchtalk` that App Store Connect requires. 

## TestFlight

Upload from the Mac with `scripts/testflight-upload.sh`. It archives the
`WatchTalk` scheme for Any watchOS Device and uploads it with an App Store
Connect API key, so no Apple Account needs to be signed in to Xcode. The
archive is the `WatchTalkContainer` iOS stub with the Watch app inside.

```text
[xcodebuild archive] -> [xcodebuild -exportArchive + API key] -> [App Store Connect] -> [TestFlight]
```

One-time key setup: in App Store Connect, Users and Access > Integrations >
App Store Connect API, create a Team key with the Admin role (automatic
signing creates the distribution certificate and profiles through it), and
download the `.p8` (only once). Then:

```sh
mkdir -p ~/.appstoreconnect/private_keys
mv ~/Downloads/AuthKey_<KEY_ID>.p8 ~/.appstoreconnect/private_keys/
chmod 600 ~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8
printf 'ASC_KEY_ID=%s\nASC_ISSUER_ID=%s\n' <KEY_ID> <ISSUER_ID> > ~/.appstoreconnect/asc.env
```

- `ASC_KEY_ID`, `ASC_ISSUER_ID` and `ASC_KEY_PATH` in the environment
  override the file. The key and its IDs never go in the repository.
- The build number is the commit count, so commit before uploading again:
  App Store Connect rejects a number it already has.
- `--archive <path>` uploads an existing archive; `--archive-only` archives
  without uploading. Archives and export logs go to `build/testflight/`
  (git-ignored).
- The script says whether the build carries `Server.local.xcconfig`. Install
  from the TestFlight app on the paired iPhone; the app goes to the Watch.

## Releases

The Watch app and the server are released the same way. Ask an agent to
`/release` (the skill in `.claude/skills/release/`, linked for Codex from
`.agents/skills/`), or follow these steps.

```text
[release.py prepare] -> release PR -> merge -> [release.yml: tag <scope>/vX.Y.Z] -> publish job
```

| Scope | Version source | Changelog | Publish job |
| --- | --- | --- | --- |
| `server` | `server/pyproject.toml` | `server/CHANGELOG.md` | `server.yml` |
| `watchos` | `Config/Base.xcconfig` | `CHANGELOG.md` | `testflight.yml` |
| `wearos` | `wearos/gradle.properties` | `wearos/CHANGELOG.md` | `wearos.yml` |

- Versions follow [SemVer](https://semver.org/spec/v2.0.0.html); changelogs
  follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). A pull
  request that changes what a scope ships adds a line under its
  `## [Unreleased]` (`changelog.yml`; docs and tests need none; the label
  `no-changelog` skips it).
- `python3 scripts/release.py status` shows each scope's version, tag,
  unreleased entries and code commits since the last tag.
- `python3 scripts/release.py prepare <scope> <patch|minor|major|X.Y.Z>`
  raises the version and moves the entries into `## [X.Y.Z] - <date>`. That
  change goes through a pull request like any other.
- Merging it tags the merge commit: `release.yml` tags each scope whose
  version rose and has its changelog section, then runs that scope's publish
  job. For a version already on `main` that has no tag, run the Release
  workflow by hand with the scope. A pushed tag still runs the publish job on
  its own.
- The server is checked on Linux on every pull request that changes it, and
  again before publishing; it publishes a GitHub Release with the tarball and
  its `.sha256`. The Watch app archives on macOS only when released, uploads
  to TestFlight, and publishes a GitHub Release with the same notes.
- On the Mac, `server/bin/watchtalk-service` takes `install X.Y.Z |
  --ref <ref> | --pr <n>`, `rollback`, `status`, `restart` and `logs`. It
  restarts the launch agent, waits for `/healthz` to report the new version,
  and goes back to the previous copy when it does not.

### CI secrets

`testflight.yml` signs and uploads from a GitHub macOS runner with these
repository secrets (Settings > Secrets and variables > Actions). None of
them is in the repository, and pull requests never run the job.

| Secret | Value |
| --- | --- |
| `ASC_KEY_ID`, `ASC_ISSUER_ID` | The App Store Connect API key's IDs |
| `ASC_KEY_P8` | The `.p8` file's contents |
| `SIGNING_CERT_P12_BASE64` | A dedicated Apple Development certificate, base64 |
| `SIGNING_CERT_P12_PASSWORD` | Its export password |
| `APPLE_TEAM_ID` | Your team ID |
| `WATCHTALK_BUNDLE_ID_PREFIX` | Your bundle ID prefix |

A build from CI never has `Server.local.xcconfig`, so it carries no server
URL or token; the server is entered on the Watch. To check CI signing
without uploading, run the workflow by hand (Actions > TestFlight > Run
workflow); it archives only.

## Watch captures

Ask an agent to `/watch-capture` (the skill in `.claude/skills/watch-capture/`)
for screenshots or video of the app in the watchOS Simulator. Runs go to
`build/recordings/` (git-ignored).

## Server

The Pipecat server is in [`server/`](server/README.md): setup, provider
profiles (including local MLX/Ollama and the sovereign
[Eluvix](server/README.md#eluvix-profile) Switchyard gateway), the WAV test
client, and how Watch clients reach it over `wss://`. See
[`wearos/`](wearos/README.md) for the standalone Wear OS client.

```sh
cd server && uv sync --frozen && cp .env.example .env && uv run watchtalk-server
```

## License

[MIT](LICENSE). The bundled Inter and IBM Plex Mono fonts in
`server/web/src/design/fonts/` are under the SIL Open Font License 1.1.
