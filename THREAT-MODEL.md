# Threat model: WatchTalk
<!-- threat-model-format: 1 -->

## System
WatchTalk is a voice agent for one owner. It has two parts:
- A watchOS app (`WatchTalk/`, with Siri intents and widgets).
- A Python Pipecat/LangChain server (`server/`). It has a Watch API, a web app with no login (dashboard, settings, chat,
  check-ins) and agent tools: todos, meals, workouts, chores, Wikipedia, weather and domains.

The server runs as a launch agent on the owner's Mac, installed by `server/bin/watchtalk-service`. GitHub Actions publish
the server tarball and TestFlight builds. Not shipped: tests (`server/tests`, `WatchTalkTests`), `profiles/fake.toml` and
the evals.

Deployment facts:
- The server binds 127.0.0.1 by default (`WATCHTALK_HOST`).
- The web app and the Watch API reach the tailnet through `tailscale serve` (server/README.md).
- The Watch API can also be on the internet through a Cloudflare Tunnel, behind Cloudflare Access (server/README.md). The
  tunnel and Access are configured outside this repository.
- Tailnet members are the owner's own devices (assumed).
- GitHub: one maintainer, `main` protected, and pull requests from forks get no secrets (assumed).

## Principals
- P1 Internet client: anyone who reaches the tunnel hostname. Controls: HTTP and WebSocket requests, every header including
  `Host`, `CF-Connecting-IP` and `Authorization`. Trusted for: nothing.
- P2 Third-party content authors: Wikipedia editors, editors of the shared chore sheet, and the weather and domain API
  responses. Controls: text that reaches the model's context as tool results. Trusted for: nothing.
- P3 Web page in a tailnet browser: any site the owner visits. Controls: cross-site requests, DNS rebinding of its own
  name, framing. Trusted for: nothing.
- P4 LLM output: the agent. Controls: tool calls and their arguments, todo text, reply text. Trusted for: the agent's own
  read and write tools (see N2).
- P5 Watch: holds a configured bearer token. Controls: WebSocket frames and audio, push registrations, call reasons.
  Trusted for: the whole Watch API.
- P6 Tailnet member or local process with an allowed `Host`. Controls: every web-app request and every setting (notes
  file path, HealthSync URL and token, check-ins). Trusted for: changing the settings (by design, see N1).
- P7 Pull-request authors. Controls: PR code and changelog text, which run in the check jobs. Trusted for: nothing beyond a
  read-only token.
- P8 Owner and maintainer: merges to `main`, release tags, `workflow_dispatch`, a shell on the Mac (`install --ref/--pr`).
  Trusted for: everything.

## Assets
- A1 Conversations: chat threads with tool arguments and results, call transcripts, voicemail audio and recordings.
- A2 Credentials: Watch bearer tokens, the HealthSync token the server holds, the Cloudflare tunnel token and APNs keys.
- A3 The owner's Mac account: the notes and todo `.md` file, settings, databases and the launch agent.
- A4 Acting as the owner: ringing the Watch, sending voicemail alerts, logging meals and workouts, writing todos and chores.
- A5 Release integrity: GitHub Release tarballs, TestFlight builds, CI signing secrets.

## Wanted
- W1 A request from outside the tailnet and loopback (P1 through the tunnel, or P3 through cross-site requests, rebinding or
  framing) reads or changes data in the web app. Where: S2.
- W2 A request without a valid token reaches the Watch API, or defeats its limit on failed token checks. Where: S1.
- W3 Model-written or third-party text becomes active content: markup, a link or an image in the todo file. Where: S3.
- W4 Pull-request code, a tag that is not on `main` or a manual run reaches signing secrets, a write token, a published
  release or the owner's Mac. Where: S5.
- W5 The Watch app sends a token over cleartext or to an address the owner did not enter. A locked Watch places a call or
  shows a voicemail through a notification action (Siri: N3). Where: S4.

## Not wanted
- N1 There is no login or per-user authorization on the web app for a tailnet or loopback requester whose `Host` is
  allowed. Reason: trusted principal (P6), by design. Source: server/README.md "Web app".
- N2 The agent can run a write tool (todos, meals, workouts, chores) after it reads text that others can write: Wikipedia,
  the chore sheet, the weather's place name, or a check-in's or voicemail's text.
  Reason: owner decision, 2026-12-10. A guard that refused writes after such text made the agent unusable, so the owner
  accepts the risk of prompt injection. Each write is visible to the owner and can be undone.
- N3 Siri can start a call while the Watch is locked (`IntentsRestrictedWhileLocked` is empty). Reason: owner decision,
  2026-12-10: "call WatchTalk" must work before the Watch is unlocked, and it needs the Watch in hand.

## Validation
- V1 A finding names the principal (P-id), the exact request or input, and each step from entry to sink, with file and symbol.
- V2 An S2 finding states the `Host`, `Sec-Fetch-Site`, `Origin` and `CF-Connecting-IP` values involved, and shows that a
  browser (P3) or a tunnel client (P1) can send them. A finding that needs a tailnet client falls under N1.
- V3 Checks: `uv run pytest -q` in `server/` (`tests/test_dashboard.py`, `tests/test_chat.py`, `tests/test_push.py`,
  `tests/test_todos.py`, `tests/test_check_ins.py`), and `xcodebuild test` on the `WatchTalk` scheme.

## Surfaces
### S1 Watch API (bearer; internet through the tunnel)
- paths: `server/watchtalk_server/app.py`, `server/watchtalk_server/auth.py`, `server/watchtalk_server/session.py`,
  `server/watchtalk_server/protocol.py`, `server/watchtalk_server/push.py`, `server/watchtalk_server/voicemail.py`,
  `server/watchtalk_server/ring.py`, `server/watchtalk_server/config.py`
- reached by: P1 (after Cloudflare Access), P5
- input: `Authorization`, `CF-Connecting-IP`, WebSocket JSON and audio, push tokens, call reasons
- invariants:
  - I1 The `/ws` upgrade and every Watch HTTP route call `denial` before anything else. It answers 429 while
    `FailureLimiter` blocks the client, and 401 unless the bearer token matches a configured token. Each configured token
    is compared in constant time. Enforced: `app.py` `create_app` (`denial`); `auth.py` `authorized`, `FailureLimiter`.
  - I2 A push registration records a short SHA-256 of the bearer token that sent it. At start, the server drops each
    registration whose bearer token is no longer configured. Enforced: `push.py` `owner_id`, `DeviceStore.keep_owners`;
    `app.py` `create_app`.
- sinks: APNs pushes to the Watch, voicemail audio, agent runs (S3)

### S2 Web app (dashboard, settings, chat, check-ins)
- paths: `server/watchtalk_server/dashboard.py`, `server/watchtalk_server/chat_api.py`,
  `server/watchtalk_server/tool_settings.py`, `server/watchtalk_server/check_ins.py`, `server/web/src/**`
- reached by: P6, P3 (through the browser), P1 (refused)
- input: `Host`, `CF-Connecting-IP`, `Sec-Fetch-Site`, `Origin`, settings JSON, chat messages, check-in rules
- invariants:
  - I3 Every web-app path answers 404 when `CF-Connecting-IP` is present, and 421 unless `Host` is loopback or a `*.ts.net`
    name. A request other than GET or HEAD gets 403 in two cases:
    - its `Sec-Fetch-Site` is present and is neither `same-origin` nor `none`;
    - without that header, its `Origin` host is not the request's `Host`.

    Enforced: `dashboard.py` `DashboardAccess._denial`, `same_site_write`, `allowed_host`.
  - I4 A saved HealthSync token is kept only while the HealthSync URL is unchanged. Enforced: `dashboard.py` `from_form`.
  - I5 Scheduled calls, including the old two-rule format, pass `parse_call`. Enforced: `check_ins.py` `parse_rules`.
- sinks: `settings.local.json` writes, ringing the Watch, chat runs with write tools

### S3 Agent and tools
- paths: `server/watchtalk_server/agent.py`, `server/watchtalk_server/chat.py`, `server/watchtalk_server/chat_store.py`,
  `server/watchtalk_server/pipelines.py`, `server/watchtalk_server/tools.py`, `server/watchtalk_server/todos.py`,
  `server/watchtalk_server/chores.py`, `server/watchtalk_server/wikipedia.py`, `server/watchtalk_server/weather.py`,
  `server/watchtalk_server/check_ins.py`
- reached by: P5 (voice), P6 (chat), P4, P2
- input: transcribed speech, chat text, tool results, model tool calls
- invariants:
  - I6 A new todo is one line of plain text. The checkbox and markup are removed, `![` and `](` are broken up, and it is at
    most `MAX_TODO_LENGTH` characters. Enforced: `todos.py` `todo_text`, `plain_text`.
  - I7 A check-in that rings about the most overdue chore names only a chore whose name is one printable line of at most
    100 characters. Enforced: `check_ins.py` `chore_due`.
  - I8 The chat database and its WAL and SHM files are created or narrowed to 0600. Enforced: `chat_store.py` `_make_private`.
- sinks: writes to the todo file, meal and workout logging to HealthSync, rings, the chat database

### S4 Watch app
- paths: `WatchTalk/**`, `WatchTalkIntents/**`, `Config/**`
- reached by: P5's own server responses, the person holding the Watch
- input: server responses, VoIP and alert pushes, Siri intents, notification actions
- invariants:
  - I9 The call URL must be `wss`, or `ws` to a loopback host. Its scheme is lowercased. Enforced:
    `WatchTalk/Session/ServerConfiguration.swift` `isAllowed`, `lowercasingScheme`; `WatchTalk/Session/DirectSocket.swift`.
  - I10 Tokens are kept in the Keychain (`AfterFirstUnlockThisDeviceOnly`). Enforced: `WatchTalk/Settings/SecretStore.swift`.
  - I11 Play and Call back on a voicemail notification need the passcode on a locked Watch (Siri: see N3). Enforced:
    `WatchTalk/Voicemail/VoicemailNotifications.swift` `notificationCategory`.

### S5 Release pipeline and installer
- paths: `.github/workflows/**`, `server/bin/**`, `server/release/**`
- reached by: P7, P8
- input: PR code and changelogs, tags, `workflow_dispatch` inputs, release assets, installer arguments
- invariants:
  - I12 Workflows default to `contents: read`. Only the publish job gets `contents: write`. Every action is pinned to a
    commit SHA. Enforced: `.github/workflows/server.yml` (`permissions`), every `uses:` line.
  - I13 The installer checks the release tarball against its `.sha256` before it unpacks it. Enforced:
    `server/bin/watchtalk-service` (`shasum -a 256 -c`).
- sinks: GitHub Releases, TestFlight uploads, the launch agent on the Mac

## Global invariants
- G1 The server listens on loopback by default. Remote reach comes only through `tailscale serve` or the Cloudflare Tunnel.
  Enforced: `server/watchtalk_server/config.py` (`WATCHTALK_HOST`).
