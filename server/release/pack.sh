#!/bin/bash
# Packs the server at HEAD into watchtalk-server-<version>.tar.gz and its .sha256.
# Run from a clean checkout after `pnpm build` in web/. Usage: release/pack.sh [out-dir]
#
#   git archive HEAD (server/) + web/dist + commit.json (watchtalk-stamp) -> tarball
set -euo pipefail

# MARK: - Inputs

SERVER="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$(mkdir -p "${1:-$SERVER/out}" && cd "${1:-$SERVER/out}" && pwd)"
VERSION="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$SERVER/pyproject.toml" | head -n 1)"
NAME="watchtalk-server-$VERSION"

[[ -n "$VERSION" ]] || { echo "pack: no version in pyproject.toml" >&2; exit 1; }
[[ -f "$SERVER/web/dist/index.html" ]] || { echo "pack: web/dist is missing (run pnpm build in web/)" >&2; exit 1; }
grep -q "^## \[$VERSION\]" "$SERVER/CHANGELOG.md" || { echo "pack: CHANGELOG.md has no ## [$VERSION] section" >&2; exit 1; }

# MARK: - Pack

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir "$STAGE/$NAME"
git -C "$SERVER" archive HEAD . | tar -x -C "$STAGE/$NAME"
cp -R "$SERVER/web/dist" "$STAGE/$NAME/web/dist"
# The stamp refuses unless the copy holds exactly HEAD's files and this build; it imports only the standard library.
(cd "$SERVER" && uv run --quiet --no-project --python 3.13 python -m watchtalk_server.commit "$STAGE/$NAME")
chmod 755 "$STAGE/$NAME/bin/watchtalk-service"

COPYFILE_DISABLE=1 tar -czf "$OUT/$NAME.tar.gz" -C "$STAGE" "$NAME"
(cd "$OUT" && shasum -a 256 "$NAME.tar.gz" >"$NAME.tar.gz.sha256")
echo "$OUT/$NAME.tar.gz"
