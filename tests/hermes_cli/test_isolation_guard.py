"""A test run cannot change this machine's systemd units.

Regression: ``hermes setup`` tests rewrote the live ``/etc/systemd/system/hermes-gateway.service`` to run
the checkout under test. Every attempt below also fails harmlessly without the guard: the target directory
does not exist, and systemctl rejects the unknown option before acting.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pwd = pytest.importorskip("pwd")
pytestmark = [
    pytest.mark.platforms("linux"),
    pytest.mark.skipif(not os.path.isdir("/etc/systemd"), reason="the guard is off without unit directories"),
]

UNIT = "/etc/systemd/system/hermes-guard-test-missing/x.service"
USER_UNIT = f"{pwd.getpwuid(os.getuid()).pw_dir}/.config/systemd/user/hermes-guard-test-missing/x.service"
RELOAD = ["/usr/bin/systemctl", "--hermes-guard-test-bogus", "daemon-reload"]
SYSTEM_PATH = {"PATH": "/usr/bin:/bin"}

ATTEMPTS = {
    "write": lambda source: Path(UNIT).write_text("x"),
    "write-user-unit": lambda source: Path(USER_UNIT).write_text("x"),
    "os.open": lambda source: os.open(UNIT, os.O_WRONLY | os.O_CREAT),
    "replace": lambda source: os.replace(source, UNIT),
    "mkdir": lambda source: os.mkdir(UNIT),
    "symlink": lambda source: os.symlink(source, UNIT),
    "delete": lambda source: os.unlink(UNIT),
    "reload": lambda source: subprocess.run(RELOAD),
    "reload-by-name": lambda source: subprocess.run(["systemctl", *RELOAD[1:]], env=SYSTEM_PATH),
    "reload-in-shell": lambda source: subprocess.run(f"true; systemctl {RELOAD[1]} enable x", shell=True, env=SYSTEM_PATH),
    "reload-in-nested-shell": lambda source: os.system(f"sh -c '{' '.join(RELOAD)}'"),
    "reload-os.system": lambda source: os.system(" ".join(RELOAD)),
}


@pytest.fixture
def source(tmp_path):
    (tmp_path / "source").write_text("x")
    return tmp_path / "source"


@pytest.mark.parametrize("attempt", ATTEMPTS.values(), ids=ATTEMPTS.keys())
def test_unit_changes_are_refused(attempt, source):
    with pytest.raises(RuntimeError, match="live-system guard"):
        attempt(source)


@pytest.mark.live_system_guard_bypass
def test_the_signal_guard_bypass_does_not_lift_it(source):
    with pytest.raises(RuntimeError, match="live-system guard"):
        ATTEMPTS["write"](source)


def test_a_symlink_into_the_unit_directory_does_not_get_around_it(tmp_path):
    (tmp_path / "units").symlink_to("/etc/systemd/system")
    with pytest.raises(RuntimeError, match="live-system guard"):
        (tmp_path / "units" / "hermes-guard-test-missing" / "x.service").write_text("x")


def test_child_processes_are_covered():
    code = f"import hermes_cli; open({UNIT!r}, 'w')"
    child = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "live-system guard" in child.stderr


def test_sandboxed_units_and_stub_systemctl_still_work(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    unit = Path.home() / ".config" / "systemd" / "user" / "x.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(Path("/etc/passwd").read_text())
    stub = tmp_path / "systemctl"
    stub.write_text("#!/bin/sh\necho stub $*\n")
    stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    result = subprocess.run(["systemctl", "daemon-reload"], env=env, capture_output=True, text=True)
    assert result.stdout == "stub daemon-reload\n"
