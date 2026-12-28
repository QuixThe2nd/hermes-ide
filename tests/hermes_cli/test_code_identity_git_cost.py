"""Code identity costs one commit lookup, and the version lookup never locks the index.

Regression: gateway status, restart and shutdown paths read only the commit and version, yet paid for
log, status, branch and rev-list too; a status killed at its timeout left a zero-byte ``index.lock``.
Real git repositories throughout; a recording ``git`` on PATH shows what was actually run.
"""

import json
import os
import shutil
import subprocess
import time

import pytest

import hermes_cli.version_info as vi

_DETAIL_COMMANDS = {"log", "status", "branch", "rev-list"}


def _git(repo, *args):
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, text):
    (repo / "tracked.txt").write_text(text)
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-qm", text)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A clean checkout one commit past the release tag, serving as the running install."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "one")
    _git(repo, "tag", f"v{vi.__version__}")
    _commit(repo, "two")
    monkeypatch.setattr(vi, "_resolve_repo_dir", lambda: repo)
    monkeypatch.setattr(vi, "_resolve_stamp_file", lambda: None)
    vi._reset_version_info_cache()
    yield repo
    vi._reset_version_info_cache()


@pytest.fixture
def wrap_git(tmp_path, monkeypatch):
    """Put a recording ``git`` first on PATH; ``slow`` makes log and status hang."""
    def _install(slow=False):
        calls, bindir = tmp_path / "git-calls", tmp_path / "bin"
        bindir.mkdir()
        hang = 'case " $* " in *" log "*|*" status "*) exec sleep 20;; esac\n' if slow else ""
        (bindir / "git").write_text(
            f'#!/bin/sh\necho "$*" >> "{calls}"\n{hang}exec "{shutil.which("git")}" "$@"\n')
        (bindir / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        return lambda: set(calls.read_text().split()) if calls.exists() else set()
    return _install


def _facts(info):
    return {"sha": info.commit, "short_sha": info.commit and info.commit[:8],
            "version": info.base_version, "source": info.source}


def test_identity_runs_none_of_the_detail_commands(checkout, wrap_git):
    words_run = wrap_git()
    assert vi.get_code_identity()["sha"] == _git(checkout, "rev-parse", "HEAD")
    assert not words_run() & _DETAIL_COMMANDS
    vi.get_version_info()
    assert words_run() >= _DETAIL_COMMANDS  # the recorder does see them when they run


def test_identity_stays_quick_when_log_and_status_hang(checkout, wrap_git):
    wrap_git(slow=True)
    started = time.monotonic()
    identity = vi.get_code_identity()
    assert time.monotonic() - started < 2.5  # each hung command costs its full 3s timeout
    assert identity["source"] == "git"


@pytest.mark.parametrize("pack_refs", [False, True])
@pytest.mark.parametrize("identity_first", [True, False])
def test_identity_and_version_info_agree(checkout, identity_first, pack_refs):
    if pack_refs:
        _git(checkout, "pack-refs", "--all")
    if identity_first:
        identity, info = vi.get_code_identity(), vi.get_version_info()
    else:
        info, identity = vi.get_version_info(), vi.get_code_identity()
    head = _git(checkout, "rev-parse", "HEAD")
    assert identity == _facts(info) == {
        "sha": head, "short_sha": head[:8], "version": vi.__version__, "source": "git"}
    assert info == vi.VersionInfo(
        vi.__version__, f"{vi.__version__}+1", 1, head, "main", "git", False,
        int(_git(checkout, "log", "-1", "--format=%ct")))


@pytest.mark.parametrize("first_lookup", [vi.get_code_identity, vi.get_version_info])
def test_identity_is_fixed_until_refresh_when_head_moves(checkout, first_lookup):
    first_lookup()
    before = _git(checkout, "rev-parse", "HEAD")
    after = _commit(checkout, "three")

    assert vi.get_code_identity()["sha"] == before
    assert (vi.get_version_info().commit, vi.get_version_info().distance) == (before, 1)
    assert vi.get_code_identity(refresh=True)["sha"] == after
    assert (vi.get_version_info().commit, vi.get_version_info().distance) == (after, 2)


def test_failed_commit_lookup_stays_fixed_until_refresh(checkout):
    head_file = checkout / ".git" / "HEAD"
    head = head_file.read_text()
    head_file.write_text("garbage")
    assert vi.get_code_identity()["sha"] is None
    head_file.write_text(head)
    assert vi.get_version_info().commit is None
    assert vi.get_code_identity(refresh=True)["sha"] == _git(checkout, "rev-parse", "HEAD")


def test_identity_dict_is_a_fresh_copy(checkout):
    vi.get_code_identity()["sha"] = "mutated"
    assert vi.get_code_identity()["sha"] == _git(checkout, "rev-parse", "HEAD")


_STAMP = {"commit": "a" * 40, "baseVersion": "9.9.9", "source": "nix", "updateMechanism": "external"}


@pytest.mark.parametrize("stamp, has_git, source", [
    (_STAMP, True, "nix"),
    ({**_STAMP, "updateMechanism": "bogus"}, True, "git"),
    ({**_STAMP, "updateMechanism": "bogus"}, False, "unknown"),
    ({**_STAMP, "commit": "0" * 40}, True, "git"),
    (None, False, "unknown"),
])
def test_identity_resolution_order(checkout, tmp_path, monkeypatch, stamp, has_git, source):
    if stamp:
        stamp_file = tmp_path / "install-stamp.json"
        stamp_file.write_text(json.dumps(stamp))
        monkeypatch.setattr(vi, "_resolve_stamp_file", lambda: stamp_file)
    if not has_git:
        monkeypatch.setattr(vi, "_resolve_repo_dir", lambda: None)
    sha = {"nix": "a" * 40, "git": _git(checkout, "rev-parse", "HEAD"), "unknown": None}[source]

    identity = vi.get_code_identity()

    assert identity == {"sha": sha, "short_sha": sha and sha[:8], "source": source,
                        "version": "9.9.9" if source == "nix" else vi.__version__}
    assert _facts(vi.get_version_info()) == identity


def test_dirty_counts_tracked_changes_only(checkout):
    (checkout / "untracked.txt").write_text("new")
    vi.get_code_identity()
    assert vi.get_version_info().dirty is False
    (checkout / "tracked.txt").write_text("edited")
    vi.get_code_identity(refresh=True)
    assert vi.get_version_info().dirty is True


def test_version_lookup_leaves_the_index_untouched(checkout):
    os.utime(checkout / "tracked.txt", (1, 1))  # stale stat data tempts git to rewrite the index
    index = checkout / ".git" / "index"
    before = index.read_bytes()
    assert vi.get_version_info().dirty is False
    assert index.read_bytes() == before


def test_status_killed_at_its_timeout_leaves_no_index_lock(checkout):
    """Git checks a nested repo while holding the outer lock, so a filter there hangs only if it is held."""
    lock, nested = checkout / ".git" / "index.lock", checkout / "nested"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / ".gitattributes").write_text("tracked.txt filter=slow\n")
    _commit(nested, "one")
    _git(nested, "add", ".gitattributes")
    _git(nested, "commit", "-qm", "attributes")
    _git(checkout, "add", "nested")
    _git(checkout, "commit", "-qm", "nested")
    _git(nested, "config", "filter.slow.clean", f"if [ -e '{lock}' ]; then exec sleep 8; fi; cat")
    (nested / "tracked.txt").write_text("two")

    info = vi.get_version_info()
    assert not lock.exists()
    assert info.dirty is True
