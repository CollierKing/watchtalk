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

### Security

- After the Wikipedia or chore-sheet tool returns, tools that change something
  are refused for the rest of that turn: the agent asks, and the user confirms
  in their next turn. Text in an article or a shared sheet can no longer
  trigger a write.
- New todos are written as plain text: links, images and HTML copied from a
  tool's result are removed, so the notes app cannot load a remote image.
- The chat and call history database (`chat.sqlite3` and its WAL files) is
  owner-only (0600), like the other stores. An existing file is narrowed on
  the server next opens it.
- Changing the HealthSync URL in Settings needs the token entered again, so a
  saved token is never sent to a new address.

## [0.6.0] - 2026-12-07

### Added

- First public release.

[Unreleased]: https://github.com/CollierKing/watchtalk/compare/server/v0.6.0...main
[0.6.0]: https://github.com/CollierKing/watchtalk/releases/tag/server/v0.6.0
