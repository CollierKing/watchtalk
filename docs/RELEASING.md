# Releasing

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

## CI secrets

`testflight.yml` signs and uploads from a GitHub macOS runner with these
repository secrets (Settings > Secrets and variables > Actions). None of
them is in the repository, and pull requests never run the job.

| Secret | Value |
| --- | --- |
| `ASC_KEY_ID`, `ASC_ISSUER_ID` | The App Store Connect API key's IDs ([SETUP](SETUP.md#5-app-store-connect)) |
| `ASC_KEY_P8` | The `.p8` file's contents |
| `SIGNING_CERT_P12_BASE64` | A dedicated Apple Development certificate, base64 |
| `SIGNING_CERT_P12_PASSWORD` | Its export password |
| `APPLE_TEAM_ID` | Your team ID |
| `WATCHTALK_BUNDLE_ID_PREFIX` | Your bundle ID prefix |

A build from CI never has `Server.local.xcconfig`, so it carries no server
URL or token; the server is entered on the Watch. To check CI signing
without uploading, run the workflow by hand (Actions > TestFlight > Run
workflow); it archives only.
