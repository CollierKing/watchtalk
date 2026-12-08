"""Which commit this server runs, for the `server_sha` tag of session runs (SPEC section 8.8).

A git checkout is asked directly. A copy installed outside git has a stamp,
`commit.json`, written by `watchtalk-stamp` after the files are copied:

```text
[checkout] -copy-> [installed copy] <-watchtalk-stamp- [checkout: same files? -> commit.json]
[server start] -> commit.json + its files unchanged? -> sha, or sha-dirty
```

The stamp holds a hash of the server's files, so a later copy over an old
stamp reads as `-dirty` instead of claiming the old commit. The web app's
build decides no call, so it is not in that hash, but stamping checks that the
copy has the checkout's build.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path

from watchtalk_server.config import SERVER_ROOT

# MARK: - Constants

STAMP = "commit.json"
# What decides the server's behavior. Not `.env` or the saved settings, which differ per install.
STAMPED = ("watchtalk_server", "profiles", "prompts", "pyproject.toml", "uv.lock")
# The web app's build: git-ignored, so `git archive` leaves it out.
WEB_BUILD = "web/dist"


class StampError(Exception):
    pass


# MARK: - Reading


def git_commit(root: Path = SERVER_ROOT) -> tuple[str, bool] | None:
    """The checkout's HEAD commit and whether the server's files differ from it, or None outside git."""
    try:
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no", "--", "."],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return (sha, bool(status.strip())) if sha else None


def files_hash(root: Path, names: tuple[str, ...] = STAMPED) -> str:
    """One hash over the names and contents of the files that decide the server's behavior."""
    digest = hashlib.sha256()
    for name in names:
        top = root / name
        for path in sorted(top.rglob("*")) if top.is_dir() else [top]:
            if not path.is_file() or "__pycache__" in path.parts or path.name == ".DS_Store":
                continue
            digest.update(f"{path.relative_to(root).as_posix()}\0".encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def server_commit(root: Path = SERVER_ROOT) -> tuple[str, bool] | None:
    """The commit this server runs and whether its files differ from it: the stamp's, else git's, else None."""
    try:
        stamp = json.loads((root / STAMP).read_text())
        return str(stamp["commit"]), bool(stamp["dirty"]) or stamp["files"] != files_hash(root)
    except (OSError, ValueError, KeyError, TypeError):
        return git_commit(root)


def commit_label(commit: tuple[str, bool] | None) -> str:
    """A commit as shown in logs, run tags and the web app: `86e7017`, `86e7017-dirty`, or `unknown`."""
    if commit is None:
        return "unknown"
    sha, dirty = commit
    return sha[:7] + ("-dirty" if dirty else "")


def server_version(root: Path = SERVER_ROOT) -> str:
    """The release this copy is: `version` in its pyproject.toml."""
    with (root / "pyproject.toml").open("rb") as f:
        return str(tomllib.load(f)["project"]["version"])


def server_about(root: Path = SERVER_ROOT) -> dict[str, str]:
    """Version and commit, for `/healthz`, the web app and the startup log."""
    return {"version": server_version(root), "commit": commit_label(server_commit(root))}


# MARK: - Stamping


def write_stamp(target: Path, source: Path = SERVER_ROOT) -> tuple[str, bool]:
    """Stamps the installed copy at `target` with `source`'s commit. Refuses when their files differ."""
    if target.resolve() == source.resolve():
        raise StampError("The target is this checkout; stamp the installed copy.")
    commit = git_commit(source)
    if commit is None:
        raise StampError("This is not a git checkout, so its commit is unknown.")
    files = files_hash(source)
    if files_hash(target) != files:
        raise StampError("The target's files differ from this checkout; copy them first.")
    if not (source / WEB_BUILD / "index.html").is_file():
        raise StampError("The web app is not built in this checkout (README, \"Web app\").")
    if files_hash(target, (WEB_BUILD,)) != files_hash(source, (WEB_BUILD,)):
        raise StampError(f"The target's {WEB_BUILD} differs from this checkout; copy it first.")
    sha, dirty = commit
    (target / STAMP).write_text(json.dumps({"commit": sha, "dirty": dirty, "files": files}) + "\n")
    return commit


def main():
    parser = argparse.ArgumentParser(description="Record this checkout's commit in an installed copy of the server.")
    parser.add_argument("target", type=Path, help="folder of the installed copy")
    target = parser.parse_args().target
    try:
        sha, dirty = write_stamp(target)
    except (StampError, OSError) as e:
        sys.exit(f"Not stamped: {e}")
    print(f"Stamped {sha[:7]}{'-dirty' if dirty else ''}")


if __name__ == "__main__":
    main()
