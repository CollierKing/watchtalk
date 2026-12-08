# Changelog

All notable changes to the WatchTalk Wear OS app are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2026-12-07

### Added

- Eluvix Switchyard routing tier selector under **Settings > Agent > Routing Tier** (`auto`, `eluvix/fast-local`, `eluvix/code-specialist`, `eluvix/heavy-reasoning`, `eluvix/frontier-verified`), persisted locally and sent via `session.start` `options.tier`.
- Live active-call sovereign routing badge displaying `Local · $0.00` or `Cloud · <model>` from server `agent.route` control events, plus capability sync from `GET /voices`.
- 1-step VoxNexus Watch Pairing (`Settings > Pair Watch > Pair with Code`) redeeming a 6-character code (`POST /pair`) to provision both Headscale Mesh and Axonwall WAN Edge routes directly into Keystore.
- Headscale mesh socket routing (`100.64.0.0/10`, `*.ts.net`, `*.mesh`, `*.local`) preferring the paired phone's VPN proxy before direct Wi-Fi fallback.

## [0.1.0] - 2026-12-07

### Added

- Standalone Wear OS app for low-latency, interruptible voice conversations over WatchTalk wire protocol v1 (`pcm_s16le` and 20 ms `opus`).
- Full-duplex audio engine (`VOICE_COMMUNICATION` with hardware acoustic echo cancellation and instant `playback.clear` barge-in), foreground call service, and session auto-reconnect.
- On-watch Tailscale and Cloudflare Tunnel route settings backed by Android Keystore encryption, paired-phone keyboard `RemoteInput`, voice picker with WAV previews, cached acknowledgment and opening clips, voicemail playback/callbacks, and watch-face complication.

[Unreleased]: https://github.com/CollierKing/watchtalk/compare/wearos/v0.2.0...main
[0.2.0]: https://github.com/CollierKing/watchtalk/releases/tag/wearos/v0.2.0
