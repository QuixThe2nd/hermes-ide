"""On a host without systemd the unit guard stays out of the way.

Regression: it imported the POSIX-only ``pwd`` unconditionally, so on Windows neither ``tests/conftest.py``
nor a child importing ``hermes_cli`` could start.
"""

import subprocess
import sys

import pytest

pytestmark = pytest.mark.platforms("not linux")

UNIT = "/etc/systemd/system/hermes-guard-test-missing/x.service"


def test_there_is_nothing_to_refuse():
    with pytest.raises(FileNotFoundError):
        open(UNIT, "w")


def test_child_processes_start():
    child = subprocess.run([sys.executable, "-c", "import hermes_cli"], capture_output=True, text=True)
    assert child.returncode == 0, child.stderr
