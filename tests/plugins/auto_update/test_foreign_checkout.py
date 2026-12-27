"""A gateway start must not move a plugin's units from one working checkout to another."""

import importlib
from pathlib import Path

import pytest

from plugins.auto_update.platform import InstallScope, resolve_python_executable

pytestmark = pytest.mark.platforms("linux")

REPO = Path(__file__).resolve().parents[3]
PLUGINS = {
    "auto_update": ("lifecycle", "reconcile_scheduler_on_load", "hermes-auto-updater.service"),
    "drift_watch": ("systemd", "reconcile_scheduler_on_load", "hermes-drift-watch.service"),
    "omp_viewer": ("lifecycle", "reconcile_viewer_on_load", "hermes-omp-viewer.service"),
    "claude_viewer": ("lifecycle", "reconcile_viewer_on_load", "hermes-claude-viewer.service"),
}


@pytest.fixture(params=PLUGINS)
def installed(request, tmp_path, monkeypatch):
    """``(gateway start hook, explicit reconcile, unit, checkout it runs, systemctl calls)``."""
    module_name, reconcile_name, unit_name = PLUGINS[request.param]
    module = importlib.import_module(f"plugins.{request.param}.{module_name}")
    systemd = importlib.import_module(f"plugins.{request.param}.systemd")
    monkeypatch.setattr(module, "platform_supported", lambda: True)
    monkeypatch.setattr(systemd, "platform_supported", lambda: True)
    monkeypatch.setenv("HERMES_PROJECT", str(REPO))  # drift_watch is inert without a tree
    if request.param.endswith("_viewer"):
        port = importlib.import_module(f"plugins.{request.param}.port")
        monkeypatch.setattr(systemd, "probe_port_state", lambda *a, **kw: port.PortState(port.FREE))

    calls = []
    kwargs = {
        "scope": InstallScope(system=True, unit_dir=tmp_path / "units", systemctl_prefix=("systemctl",)),
        "run_systemctl": lambda args: calls.append(list(args)) or (0, "", ""),
    }
    hooks = {}

    class Context:
        def register_cli_command(self, **kw):
            pass

        def register_hook(self, name, callback):
            hooks[name] = callback

    importlib.import_module(f"plugins.{request.param}").register(Context())

    def start_gateway():
        hooks["on_gateway_start"](**kwargs)

    start_gateway()
    unit = tmp_path / "units" / unit_name
    other = tmp_path / "other"
    script = f"plugins/{request.param}/viewer/server.py"
    for name in ("hermes_cli/main.py", ".venv/bin/python", script):
        (other / name).parent.mkdir(parents=True)
        (other / name).touch()
    text = unit.read_text().replace(resolve_python_executable(), f"{other}/.venv/bin/python")
    unit.write_text(text.replace(f"{REPO}/{script}", f"{other}/{script}"))
    calls.clear()
    return start_gateway, lambda: getattr(module, reconcile_name)(**kwargs), unit, other, calls


def test_only_an_explicit_reconcile_moves_the_unit(installed, caplog):
    start_gateway, reconcile, unit, other, calls = installed
    before = unit.read_text()

    start_gateway()
    assert unit.read_text() == before
    assert ["systemctl", "daemon-reload"] not in calls
    assert str(other) in caplog.text

    reconcile()
    assert str(other) not in unit.read_text()
    assert ["systemctl", "daemon-reload"] in calls


def test_a_gateway_start_repairs_a_unit_whose_install_is_gone(installed):
    start_gateway, _, unit, other, _ = installed
    (other / "hermes_cli" / "main.py").unlink()

    start_gateway()
    assert str(other) not in unit.read_text()
