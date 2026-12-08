#!/usr/bin/env python3
"""Releases for both WatchTalk scopes, the Watch app and the server, one way.

    [scripts/release.py prepare] -> release PR -> merge -> [release.yml: pending -> tag] -> scope's publish job

Each scope has one version source and one CHANGELOG.md (Keep a Changelog).
A release is a merge to main that raises the version and adds its changelog
section; CI then tags `<scope>/vX.Y.Z` and publishes. See "Releases" in README.md.

    scripts/release.py status [--json]
    scripts/release.py prepare <scope> <patch|minor|major|X.Y.Z> [--date YYYY-MM-DD]
    scripts/release.py version <scope>
    scripts/release.py notes <scope> [X.Y.Z]
    scripts/release.py pending (--before SHA --after SHA | --scope <scope>) [--json]
    scripts/release.py check-changelog --base SHA --head SHA

Standard library only; runs on macOS's /usr/bin/python3 (3.9) and in CI.
"""

import argparse
import datetime
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/CollierKing/watchtalk"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")

# MARK: - Scopes


@dataclass(frozen=True)
class Scope:
    name: str
    paths: Tuple[str, ...]  # the scope's folders, repository-relative
    changelog: str
    version_file: str
    version_pattern: str  # one group: the version; every match is the scope's version
    publishes: str

    @property
    def tag_prefix(self) -> str:
        return f"{self.name}/v"

    def tag(self, version: str) -> str:
        return self.tag_prefix + version


SCOPES = {
    s.name: s
    for s in (
        Scope("server", ("server",), "server/CHANGELOG.md",
              "server/pyproject.toml", r'^version = "([^"]+)"$', "GitHub Release (tarball)"),
        Scope("watchos", ("WatchTalk", "WatchTalkIntents", "WatchTalkWidgets", "Shared", "Config", "WatchTalk.xcodeproj"),
              "CHANGELOG.md", "Config/Base.xcconfig", r"^MARKETING_VERSION = (\S+)$", "TestFlight + GitHub Release"),
        Scope("wearos", ("wearos",), "wearos/CHANGELOG.md",
              "wearos/gradle.properties", r"^VERSION_NAME=(\S+)$", "GitHub Release (APK)"),
    )
}


def scope_named(name: str) -> Scope:
    if name not in SCOPES:
        sys.exit(f"release: unknown scope {name!r}; one of {', '.join(SCOPES)}")
    return SCOPES[name]


# MARK: - Git


def git(*args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        sys.exit(f"release: git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def show(rev: Optional[str], path: str) -> Optional[str]:
    """A file at a commit, or in the working tree when `rev` is None; None when it does not exist."""
    if rev is None:
        file = ROOT / path
        return file.read_text() if file.is_file() else None
    result = subprocess.run(["git", "-C", str(ROOT), "show", f"{rev}:{path}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def tag_exists(tag: str) -> bool:
    return bool(git("tag", "--list", tag).strip())


def last_tag(scope: Scope) -> Optional[str]:
    tags = git("tag", "--list", scope.tag_prefix + "*").split()
    versions = [t for t in tags if SEMVER.match(t[len(scope.tag_prefix):])]
    return max(versions, key=lambda t: version_key(t[len(scope.tag_prefix):]), default=None)


# MARK: - Versions


def version_key(version: str) -> Tuple[int, int, int, int]:
    major, minor, patch = (int(p) for p in SEMVER.match(version).groups())
    return major, minor, patch, 0 if "-" in version else 1


def read_version(scope: Scope, rev: Optional[str] = None) -> Optional[str]:
    text = show(rev, scope.version_file)
    if text is None:
        return None
    found = set(re.findall(scope.version_pattern, text, re.MULTILINE))
    if not found:
        return None  # Before the version moved here.
    if len(found) > 1:
        sys.exit(f"release: {scope.version_file} has {len(found)} versions for {scope.name}: {sorted(found)}")
    return found.pop()


def bumped(current: str, how: str) -> str:
    if SEMVER.match(how):
        if version_key(how) <= version_key(current):
            sys.exit(f"release: {how} is not above {current}")
        return how
    match = SEMVER.match(current)
    if match is None:
        sys.exit(f"release: the current version {current!r} is not X.Y.Z")
    major, minor, patch = (int(p) for p in match.groups())
    if how == "major":
        return f"{major + 1}.0.0"
    if how == "minor":
        return f"{major}.{minor + 1}.0"
    if how == "patch":
        return f"{major}.{minor}.{patch + 1}"
    sys.exit(f"release: give patch, minor, major or X.Y.Z, not {how!r}")


def write_version(scope: Scope, version: str):
    path = ROOT / scope.version_file
    text = path.read_text()
    new, count = re.subn(
        scope.version_pattern, lambda m: m.group(0).replace(m.group(1), version), text, flags=re.MULTILINE
    )
    if count == 0:
        sys.exit(f"release: no version in {scope.version_file}")
    path.write_text(new)


# MARK: - Changelog

SECTION = re.compile(r"^## \[([^\]]+)\]", re.MULTILINE)
LINK = re.compile(r"^\[[^\]]+\]: ", re.MULTILINE)


def span(text: str, name: str) -> Optional[Tuple[int, int, int]]:
    """Where `## [name]` starts, where its body starts, and where it ends (next section or the link list)."""
    for match in SECTION.finditer(text):
        if match.group(1) != name:
            continue
        line_end = text.find("\n", match.end())
        body = len(text) if line_end < 0 else line_end + 1
        ends = [m.start() + body for m in (SECTION.search(text[body:]), LINK.search(text[body:])) if m]
        return match.start(), body, min(ends + [len(text)])
    return None


def section(text: str, name: str) -> Optional[str]:
    """The body of `## [name]`, without its heading."""
    found = span(text, name)
    return None if found is None else text[found[1]:found[2]].strip("\n")


def entries(body: Optional[str]) -> List[str]:
    return [line for line in (body or "").splitlines() if line.startswith("- ")]


def release_changelog(scope: Scope, text: str, version: str, date: str) -> str:
    """Moves the Unreleased entries into `## [version] - date` and updates the links at the bottom."""
    unreleased = section(text, "Unreleased")
    if not entries(unreleased):
        sys.exit(f"release: {scope.changelog} has nothing under ## [Unreleased]")
    if section(text, version) is not None:
        sys.exit(f"release: {scope.changelog} already has ## [{version}]")
    start, _, end = span(text, "Unreleased")
    text = text[:start] + f"## [Unreleased]\n\n## [{version}] - {date}\n\n{unreleased}\n\n" + text[end:]
    compare = f"[Unreleased]: {REPO_URL}/compare/{scope.tag(version)}...main"
    link = f"[{version}]: {REPO_URL}/releases/tag/{scope.tag(version)}"
    if re.search(r"^\[Unreleased\]: .*$", text, re.MULTILINE):
        text = re.sub(r"^\[Unreleased\]: .*$", lambda _: f"{compare}\n{link}", text, count=1, flags=re.MULTILINE)
    else:
        text = text.rstrip("\n") + f"\n\n{compare}\n{link}\n"
    return text


# MARK: - Code paths


def owner(path: str) -> Optional[Scope]:
    """The scope a changed file belongs to when it changes what ships; None for docs, tests and other folders."""
    name = Path(path).name
    parts = Path(path).parts
    if name.endswith(".md") or "docs" in parts:
        return None
    if any(p in ("test", "tests", "androidTest") or p.endswith("Tests") for p in parts):
        return None
    for scope in SCOPES.values():
        if any(path.startswith(p + "/") for p in scope.paths):
            return scope
    return None


# MARK: - Commands


def cmd_status(args):
    rows = []
    for scope in SCOPES.values():
        version = read_version(scope)
        tag = last_tag(scope)
        text = show(None, scope.changelog)
        since = [f"{tag}..HEAD"] if tag else ["HEAD"]
        log = git("log", "--format=@%h", "--name-only", *since, "--", *scope.paths)
        commits = [chunk.split() for chunk in log.split("@")[1:]]
        code_commits = [c[0] for c in commits if any(owner(f) == scope for f in c[1:])]
        rows.append({
            "scope": scope.name,
            "version": version,
            "tagged": bool(version) and tag_exists(scope.tag(version)),
            "last_tag": tag,
            "changelog": text is not None,
            "unreleased": entries(section(text or "", "Unreleased")),
            "commits_since_tag": len(code_commits),
            "publishes": scope.publishes,
        })
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    for row in rows:
        tagged = "tagged" if row["tagged"] else "not tagged"
        print(f"{row['scope']}: {row['version']} ({tagged}); last tag {row['last_tag'] or 'none'}")
        if not row["changelog"]:
            print("  no CHANGELOG.md")
        print(f"  unreleased entries: {len(row['unreleased'])}; code commits since the last tag: {row['commits_since_tag']}")
        for line in row["unreleased"]:
            print(f"    {line[:100]}")


def cmd_prepare(args):
    scope = scope_named(args.scope)
    current = read_version(scope)
    version = bumped(current, args.how)
    date = args.date or datetime.date.today().isoformat()
    changelog = ROOT / scope.changelog
    changelog.write_text(release_changelog(scope, changelog.read_text(), version, date))
    write_version(scope, version)
    if scope.version_file.endswith("pyproject.toml"):
        # uv.lock records the project's version.
        uv = shutil.which("uv") or sys.exit("release: uv is needed to update uv.lock")
        subprocess.run([uv, "lock", "--quiet", "--project", str(ROOT / scope.paths[0])], check=True)
    print(f"{scope.name}: {current} -> {version}; tag {scope.tag(version)} after the merge")


def cmd_version(args):
    print(read_version(scope_named(args.scope)))


def cmd_notes(args):
    scope = scope_named(args.scope)
    version = args.version or read_version(scope)
    body = section(show(None, scope.changelog) or "", version)
    if body is None:
        sys.exit(f"release: {scope.changelog} has no ## [{version}]")
    print(body.strip("\n"))


def cmd_pending(args):
    """Scopes to tag: the version rose in this push (or the scope was asked for), with a changelog section and no tag."""
    names = [args.scope] if args.scope else list(SCOPES)
    found = []
    for name in names:
        scope = scope_named(name)
        version = read_version(scope, args.after)
        if version is None:
            continue
        if not args.scope:
            before = read_version(scope, args.before) if args.before and set(args.before) != {"0"} else None
            # Only a raise releases: not an unchanged version, and not a version file that just
            # appeared or moved (the first release of a new scope uses --scope).
            if before is None or not (SEMVER.match(version) and SEMVER.match(before)):
                continue
            if version_key(version) <= version_key(before):
                continue
        if section(show(args.after, scope.changelog) or "", version) is None:
            print(f"release: {scope.name} {version} has no changelog section; not tagged", file=sys.stderr)
            continue
        if tag_exists(scope.tag(version)):
            continue
        found.append({"scope": scope.name, "version": version, "tag": scope.tag(version)})
    print(json.dumps(found) if args.json else "\n".join(f["tag"] for f in found))


def cmd_check_changelog(args):
    changed = git("diff", "--name-only", f"{args.base}...{args.head}").split()
    missing = []
    for scope in SCOPES.values():
        code = [f for f in changed if (s := owner(f)) is not None and s.name == scope.name]
        if not code:
            continue
        before = entries(section(show(args.base, scope.changelog) or "", "Unreleased"))
        after = entries(section(show(args.head, scope.changelog) or "", "Unreleased"))
        # A release pull request empties Unreleased into the new version's section.
        released = read_version(scope, args.head) != read_version(scope, args.base)
        if set(after) - set(before) or released:
            continue
        missing.append(f"{scope.name} ({len(code)} files, e.g. {code[0]}): add a line under ## [Unreleased] in {scope.changelog}")
    if missing:
        print("Changelog entries missing. Add them, or label the pull request no-changelog:")
        print("\n".join(f"- {m}" for m in missing))
        sys.exit(1)
    print("Changelog entries present for every changed scope.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("status", help="each scope's version, tag and unreleased entries")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_status)
    p = commands.add_parser("prepare", help="raise a scope's version and move its Unreleased entries")
    p.add_argument("scope")
    p.add_argument("how", help="patch, minor, major or X.Y.Z")
    p.add_argument("--date", help="release date (default today)")
    p.set_defaults(run=cmd_prepare)
    p = commands.add_parser("version", help="a scope's version")
    p.add_argument("scope")
    p.set_defaults(run=cmd_version)
    p = commands.add_parser("notes", help="a version's changelog section")
    p.add_argument("scope")
    p.add_argument("version", nargs="?")
    p.set_defaults(run=cmd_notes)
    p = commands.add_parser("pending", help="versions to tag")
    p.add_argument("--before")
    p.add_argument("--after", default="HEAD")
    p.add_argument("--scope")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_pending)
    p = commands.add_parser("check-changelog", help="fail when changed code has no Unreleased entry")
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.set_defaults(run=cmd_check_changelog)
    args = parser.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
