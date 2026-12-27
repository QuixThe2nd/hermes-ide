"""A throttled clone is retried without publishing a partial checkout."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)


@pytest.mark.parametrize("materialize_fails", [False, True])
def test_clone_retries_and_publishes_only_materialized_tree(tmp_path, materialize_fails):
    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(origin), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "-b", "main")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    (origin / "README").write_text("complete checkout\n")
    git("add", "README")
    git("commit", "-m", "fixture")
    dest = tmp_path / "install"
    attempts = tmp_path / "attempts"
    env = dict(
        os.environ,
        HOME=tmp_path.as_posix(),
        HERMES_HOME=(tmp_path / "home").as_posix(),
        HERMES_INSTALL_DIR=dest.as_posix(),
    )
    # Inject throttling at the network boundary; the fallback and checkout use real Git.
    script = f'''source {shlex.quote((ROOT / 'scripts/install.sh').as_posix())} --manifest
REPO_URL_HTTPS={shlex.quote(origin.as_posix())}
REPO_URL_SSH=ssh://invalid.invalid/hermes-agent.git
sleep() {{ :; }}
git() {{
    if [ "$1" = clone ]; then
        printf '%s\\n' "$*" >> {shlex.quote(attempts.as_posix())}
        case " $* " in *" --filter=blob:none "*) ;; *) return 1 ;; esac
    fi
    if [ "{int(materialize_fails)}" = 1 ] && [ "${{3:-}}" = reset ]; then return 1; fi
    command git "$@"
}}
clone_repo
'''
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30
    )
    calls = attempts.read_text().splitlines()
    assert len([x for x in calls if "--filter=blob:none" not in x]) > 1
    assert "--no-checkout" in calls[-1]
    if materialize_fails:
        assert result.returncode != 0
        assert not dest.exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (dest / "README").read_text() == "complete checkout\n"
    assert not list(tmp_path.glob(".hermes-clone-*"))


def test_a_new_install_clones_mesmer_over_ssh_then_https(tmp_path):
    attempts = tmp_path / "attempts"
    env = dict(
        os.environ, HOME=tmp_path.as_posix(), HERMES_HOME=(tmp_path / "home").as_posix(),
        HERMES_INSTALL_DIR=(tmp_path / "install").as_posix())
    script = f'''source {shlex.quote((ROOT / 'scripts/install.sh').as_posix())} --manifest
sleep() {{ :; }}
git() {{ printf '%s\\n' "$@" | grep github.com >> {shlex.quote(attempts.as_posix())}; return 1; }}
clone_repo
'''
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode != 0  # every clone was refused
    ssh, *https = attempts.read_text().splitlines()
    assert ssh == "git@github.com:QuixThe2nd/mesmer.git"
    assert set(https) == {"https://github.com/QuixThe2nd/mesmer.git"}
