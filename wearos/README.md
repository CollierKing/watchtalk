# WatchTalk for Wear OS

Standalone Wear OS 3+ (`minSdk 30`) client for WatchTalk, built with Kotlin and Compose for Wear OS. Speaks WatchTalk wire protocol v1 (`pcm_s16le` and 20 ms `opus`) directly to [`../server/`](../server/README.md) with zero phone companion app required.

## Features

- **Low-latency full-duplex voice calls:** `AudioRecord` (`VOICE_COMMUNICATION`, 16 kHz mono + hardware `AcousticEchoCanceler` / `NoiseSuppressor`) and `AudioTrack` (`USAGE_VOICE_COMMUNICATION`, 24 kHz mono) with instant `flush()` on `playback.clear` barge-in.
- **20 ms Opus & PCM negotiation:** Offers `opus` in `session.start` and automatically falls back to `pcm_s16le` if the server selects PCM.
- **Direct Wi-Fi/LTE network preference & mid-call auto-reconnect:** Binds WebSockets to validated Wi-Fi/Cellular interfaces on the watch when available (falling back to Bluetooth companion proxy), and resumes dropped connections within 20 s via `resume_token`.
- **Foreground call service:** Holds wake and low-latency Wi-Fi locks with an ongoing call notification offering Mute/Unmute and End actions.
- **Encrypted settings & paired-phone input:** Tailscale and Cloudflare Tunnel routes stored in Android Keystore (`AES/GCM/NoPadding`), editable via Wear OS `RemoteInput` (paired phone keyboard or on-watch keyboard), plus optional `server.local.properties` pre-fill for private builds.
- **Voice picker, acknowledgments, openings & voicemails:** Preview server voices (`GET /voices/{id}/sample`), cache instant call-start acknowledgment clips (`ETag` / `304`), play voicemail audio, delete voicemails, and place contextual callbacks (`voicemail_id`).
- **Eluvix Switchyard routing:** Choose a Switchyard routing tier (`auto`, `eluvix/fast-local`, `eluvix/code-specialist`, `eluvix/heavy-reasoning`, `eluvix/frontier-verified`) under **Settings > Agent > Routing Tier** (`options.tier` in `session.start`), and view the live `Local · $0.00` or `Cloud · <model>` pill badge driven by server `agent.route` events.
- **1-step VoxNexus pairing & Headscale routing:** Pair the watch with a 6-character code from **Settings > Pair Watch > Pair with Code** (`POST /pair`) to populate both Headscale Mesh (`*.ts.net` / `100.64.0.0/10`) and WAN Edge routes; mesh targets prefer the phone's Headscale tunnel first without waiting on direct Wi-Fi timeouts.
- **Watch-face complication:** `SHORT_TEXT`, `MONOCHROMATIC_IMAGE`, and `SMALL_IMAGE` complication data source opening the Start screen.

## Build & Test

Requires JDK 17 and Android SDK Platform 35.

```sh
cd wearos
./gradlew testDebugUnitTest assembleRelease
```

The signed APK is written to `wearos/app/build/outputs/apk/release/app-release.apk`.

### Install over ADB (physical watch or Wear OS emulator)

```sh
adb install -r wearos/app/build/outputs/apk/release/app-release.apk
```

### Pre-filled private builds

Copy `server.local.properties.example` to `server.local.properties` (git-ignored) before building to pre-populate Tailscale and/or Cloudflare Tunnel routes on first launch.
