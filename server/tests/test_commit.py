"""The commit a server reports: from git, from an installed copy's stamp, or unknown."""

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from watchtalk_server.commit import (
    STAMP, STAMPED, WEB_BUILD, StampError, commit_label, git_commit, server_about, server_commit, server_version,
    write_stamp,
)

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True,
                   capture_output=True)


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    for name in STAMPED:
        if "." in name:
            (root / name).write_text(name)
        else:
            (root / name).mkdir(parents=True)
            (root / name / "file.txt").write_text(name)
    git(tmp_path, "init", "-q", str(root))
    git(root, "add", ".")
    git(root, "commit", "-qm", "one")
    (root / WEB_BUILD).mkdir(parents=True)  # Built, not committed.
    (root / WEB_BUILD / "index.html").write_text("app")
    return root


@pytest.fixture
def installed(checkout, tmp_path):
    target = tmp_path / "installed"
    shutil.copytree(checkout, target, ignore=shutil.ignore_patterns(".git"))
    return target


def test_a_checkout_reports_its_head(checkout):
    sha, dirty = server_commit(checkout)
    assert len(sha) == 40 and not dirty
    (checkout / "uv.lock").write_text("changed")
    assert server_commit(checkout) == (sha, True)


def test_an_installed_copy_without_a_stamp_is_unknown(installed):
    assert server_commit(installed) is None


def test_a_stamped_copy_reports_the_checkouts_commit(checkout, installed):
    sha, _ = git_commit(checkout)
    assert write_stamp(installed, checkout) == (sha, False)
    assert server_commit(installed) == (sha, False)
    # What differs per install or is made by running it does not count.
    (installed / ".env").write_text("secret")
    (installed / "watchtalk_server" / "__pycache__").mkdir()
    (installed / "watchtalk_server" / "__pycache__" / "x.pyc").write_text("x")
    assert server_commit(installed) == (sha, False)


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_files_changed_after_the_stamp_are_dirty(checkout, installed, change):
    sha, _ = write_stamp(installed, checkout)
    file = installed / "watchtalk_server" / "file.txt"
    if change == "edit":
        file.write_text("new")
    elif change == "add":
        (installed / "watchtalk_server" / "more.txt").write_text("")
    else:
        file.unlink()
    assert server_commit(installed) == (sha, True)


def test_a_dirty_checkout_stamps_dirty(checkout, installed):
    for root in (checkout, installed):
        (root / "uv.lock").write_text("changed")
    sha, dirty = write_stamp(installed, checkout)
    assert dirty and server_commit(installed) == (sha, True)


def test_stamping_refuses_other_files_the_checkout_itself_and_no_git(checkout, installed, tmp_path):
    with pytest.raises(StampError, match="this checkout"):
        write_stamp(checkout, checkout)
    with pytest.raises(StampError, match="not a git checkout"):
        write_stamp(tmp_path / "elsewhere", installed)
    (installed / "uv.lock").write_text("other")
    with pytest.raises(StampError, match="differ"):
        write_stamp(installed, checkout)
    assert not (installed / STAMP).exists()


@pytest.mark.parametrize("text", ["", "[]", "{}", json.dumps({"commit": "a"})])
def test_a_broken_stamp_is_ignored(installed, text):
    (installed / STAMP).write_text(text)
    assert server_commit(installed) is None


def test_stamping_needs_the_checkouts_web_build_in_the_copy(checkout, installed):
    (installed / WEB_BUILD / "index.html").write_text("an older build")
    with pytest.raises(StampError, match="web/dist differs"):
        write_stamp(installed, checkout)
    shutil.rmtree(installed / WEB_BUILD)  # What a `git archive` copy has.
    with pytest.raises(StampError, match="web/dist differs"):
        write_stamp(installed, checkout)
    shutil.rmtree(checkout / WEB_BUILD)
    with pytest.raises(StampError, match="not built"):
        write_stamp(installed, checkout)


def test_the_web_build_does_not_make_a_copy_dirty(checkout, installed):
    sha, _ = write_stamp(installed, checkout)
    (installed / WEB_BUILD / "index.html").write_text("rebuilt")
    assert server_commit(installed) == (sha, False)


# MARK: - Version


def test_the_version_is_the_pyprojects(installed):
    (installed / "pyproject.toml").write_text('[project]\nname = "watchtalk-server"\nversion = "1.2.3"\n')
    assert server_version(installed) == "1.2.3"
    assert server_about(installed) == {"version": "1.2.3", "commit": "unknown"}


def test_the_running_server_reports_the_version_it_ships():
    assert server_version() == tomllib.loads(PYPROJECT.read_text())["project"]["version"]


def test_commit_labels():
    sha = "86e70177500f3aa05f1cf49b410f6f70d8447a4e"
    assert [commit_label((sha, False)), commit_label((sha, True)), commit_label(None)] == [
        "86e7017", "86e7017-dirty", "unknown"
    ]
