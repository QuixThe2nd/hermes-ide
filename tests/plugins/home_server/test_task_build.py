"""Building the task bridge while another process builds it too."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

from plugins.home_server import tasks as tasks_mod


def _other_process():
    """The module as a second process holds it: its own lock and cache."""
    spec = importlib.util.spec_from_file_location("tasks_in_another_process", tasks_mod.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("ending", ["stopped", "refused"])
def test_concurrent_builds_do_not_share_a_file(hermes, monkeypatch, ending):
    other = _other_process()
    monkeypatch.setattr(tasks_mod, "_binary_cache", None)
    monkeypatch.setattr(tasks_mod.shutil, "which", lambda name: f"/fake/{name}")
    targets = []

    def build(command, **_kwargs):
        target = Path(command[command.index("-o") + 1])
        targets.append(target)
        if len(targets) == 1:
            target.write_text("whole")
            target.chmod(0o755)
            # The other process starts, gets halfway and dies before this one installs.
            assert other._go_binary() is None
            return subprocess.CompletedProcess(command, 0, "", "")
        target.write_text("half")
        if ending == "stopped":
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(command, 1, "", "no space left")

    monkeypatch.setattr(subprocess, "run", build)
    installed = tasks_mod._go_binary()
    assert installed and Path(installed).read_text() == "whole"
    assert list(Path(installed).parent.iterdir()) == [Path(installed)]
