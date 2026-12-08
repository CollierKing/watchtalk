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

## [0.7.0] - 2026-12-07

### Added

- Sovereign **Eluvix** integration (`profiles/eluvix.toml`, `watchtalk_server/eluvix.py`): routes STT (`/api/v1/audio/transcriptions`), TTS (`/api/v1/audio/speech` with `soxr` 24 kHz resampling), and streaming LangChain Switchyard LLM completions (`/api/v1/chat/completions`) through the Eluvix AI OS gateway (`https://127.0.0.1:3588` default) with `PrefixRadixTree` `x-eluvix-session` KV affinity and `X-Eluvix-*` routing/cost telemetry (`cost_usd`, `kv_hit_ratio`).
- Four sovereign voice/chat tools (`remember_fact`, `recall_memory`, `ask_eluvix`, `eluvix_status`) plus automatic post-summary episodic thread sync to `/api/v1/memory`.
- Web dashboard **Eluvix Sovereign AI OS** settings panel and live `GET /api/dashboard/eluvix/status` probe (`/models`, `/route-explain`, `/memory`), with redacted `eluvix_api_key` storage in `settings.local.json`.
- Backward-compatible wire extensions: optional `options.tier` in `session.start`, `eluvix` capability block in `GET /voices`, and `agent.route` server control events carrying upstream/model/tier/local/cost metadata.
- Multi-tenant per-user workspaces (`watchtalk_server/tenants.py`, `WATCHTALK_TENANTS_DIR`) with SHA-256 hashed Watch device tokens and isolated settings, Eluvix keys, chats, voicemails, recordings, and check-ins per user.
- VoxNexus control-plane `/api/admin/*` endpoints (protected by `WATCHTALK_ADMIN_TOKEN`) and rate-limited 1-step 6-character pairing endpoint (`POST /pair`).

## [0.6.0] - 2026-12-07

### Added

- First public release.

[Unreleased]: https://github.com/CollierKing/watchtalk/compare/server/v0.7.0...main
[0.7.0]: https://github.com/CollierKing/watchtalk/releases/tag/server/v0.7.0
[0.6.0]: https://github.com/CollierKing/watchtalk/releases/tag/server/v0.6.0
