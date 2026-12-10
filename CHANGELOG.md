# Changelog

All notable changes to the WatchTalk Watch app are recorded here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the app
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Releases are
tagged `watchos/vX.Y.Z` and uploaded to TestFlight; see "Releases" in
[README.md](README.md#releases). The server has its own
[changelog](server/CHANGELOG.md).

A change to the wire protocol (`docs/SPEC.md` section 6) names the server
version it needs.

## [Unreleased]

### Security

- A server URL saved with an upper-case scheme (`WSS://`) is lowercased, so
  the direct Wi-Fi or cellular connection always uses TLS.
- Siri cannot start a call while the Watch is locked, and Play and Call back
  on a voicemail notification ask for the passcode first.

## [0.4.0] - 2026-12-07

### Added

- First public release.

[Unreleased]: https://github.com/CollierKing/watchtalk/compare/watchos/v0.4.0...main
[0.4.0]: https://github.com/CollierKing/watchtalk/releases/tag/watchos/v0.4.0
