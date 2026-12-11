# Changelog

All notable changes to the WatchTalk server are recorded here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
server uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Releases are tagged `server/vX.Y.Z`; see "Releasing" in
[README.md](README.md#releasing).

A change to the Watch wire protocol (`../docs/SPEC.md` section 6) names the
Watch app build it needs. A change that needs a new setting in `.env` or a new
model pulled into Ollama says so.

## [Unreleased]

### Changed

- Dependencies: fastapi 0.165.1, langchain-ollama 1.2.0 and soxr 1.2.0.
- Web app dependencies: React 19.3, React Router 8.5.3, Vite 8.4, Kumo 2.19
  and TypeScript 7.

### Security

- filelock is 4.3.0, which fixes its lock-sharing and lock-recovery
  advisories (a dependency of the model libraries).
- A check-in that rings about the most overdue chore skips a chore whose name
  is longer than 100 characters or not printable.
- New todos are written as plain text: links, images and HTML copied from a
  tool's result are removed, so the notes app cannot load a remote image.
- The chat and call history database (`chat.sqlite3` and its WAL files) is
  owner-only (0600), like the other stores. An existing file is narrowed when
  the server next opens it.
- Removing a Watch's bearer token from `WATCHTALK_TOKENS` also removes its
  push registrations at the next start, so it gets no more rings or voicemail
  alerts. A Watch registered before this version is covered once it
  registers again (each launch).
- Scheduled calls sent in the old two-rule format get the same checks as any
  other.
- A write to the web app from a browser that sends no `Sec-Fetch-Site` is
  refused when its `Origin` is another site.
- The release workflow pins its actions to commit SHAs.
- Changing the HealthSync URL in Settings needs the token entered again, so a
  saved token is never sent to a new address.

## [0.6.0] - 2026-12-07

### Added

- First public release.

[Unreleased]: https://github.com/CollierKing/watchtalk/compare/server/v0.6.0...main
[0.6.0]: https://github.com/CollierKing/watchtalk/releases/tag/server/v0.6.0
