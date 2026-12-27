"""Refreshing a gateway service must not move it from one working checkout to another."""

import getpass
import os
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

import gateway.status
import hermes_cli.gateway as gw
from hermes_cli import gateway_migrate, gateway_migrate_guards


@pytest.fixture
def other(tmp_path):
    """A second, working checkout with its own venv."""
    root = tmp_path / "other"
    for name in ("hermes_cli/main.py", ".venv/bin/python"):
        (root / name).parent.mkdir(parents=True)
        (root / name).touch()
    return root


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Service files under tmp_path; returns the recorded service-manager calls."""
    calls = []
    units = {True: tmp_path / "system.service", False: tmp_path / "user.service"}
    monkeypatch.setattr(gw, "get_systemd_unit_path", lambda system=False: units[system])
    monkeypatch.setattr(gw, "get_discord_hub_systemd_unit_path", lambda system=False: tmp_path / "hub.service")
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: tmp_path / "gateway.plist")
    monkeypatch.setattr(gw, "_run_systemctl", lambda args, **kw: calls.append(args[0]))
    monkeypatch.setattr(gw, "_launchctl_bootstrap", lambda *a, **kw: calls.append("bootstrap"))
    monkeypatch.setattr(gw, "_spawn_deferred_launchd_reload", lambda **kw: calls.append("reload") or True)
    monkeypatch.setattr(gateway.status, "get_running_pid", lambda *a, **kw: 1)
    identity = (getpass.getuser(), "group", str(Path.home()), os.getuid())
    monkeypatch.setattr(gw, "_system_service_identity", lambda run_as_user=None: identity)
    # This suite's own HERMES_HOME is temporary, which is refused before the checkout is looked at.
    monkeypatch.setattr(gw, "_temp_home_in_service_definition", lambda definition: None)
    monkeypatch.setattr(gw, "supports_systemd_services", lambda: True)
    monkeypatch.setattr(gw, "has_legacy_hermes_units", lambda: False)
    monkeypatch.setattr(gw, "_is_service_running", lambda: False)
    monkeypatch.setattr(gw, "detached_restart_spawn_blocked", lambda: False)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    for name in ("_require_root_for_system_service", "_preflight_user_systemd", "_ensure_linger_enabled",
                 "_ensure_system_service_linger"):
        monkeypatch.setattr(gw, name, lambda *a, **kw: None)
    return calls


@pytest.fixture
def during_update(monkeypatch):
    """Run a step where ``hermes update`` folds per-profile gateways onto one."""
    plan = SimpleNamespace(already_multiplexed=False, profiles=[1, 2], standalone_secondaries=[2], blocked=False)
    monkeypatch.setattr(gateway_migrate, "_host_supports_migration", lambda: None)
    monkeypatch.setattr(gateway_migrate, "build_migration_plan", lambda: plan)
    monkeypatch.setattr(gateway_migrate, "format_plan", lambda plan, dry_run: [])
    monkeypatch.setattr(gateway_migrate_guards, "auto_migration_opted_out", lambda home: False)
    monkeypatch.setattr(gateway_migrate_guards, "auto_migration_blockers", lambda plan: [])

    def run(step):
        ran = []
        monkeypatch.setattr(gateway_migrate, "apply_migration", lambda plan: ran.append(step()))
        gateway_migrate.maybe_auto_migrate_after_update()
        assert len(ran) == 1

    return run


def _install(checkout, path, installer, host):
    """Run *installer* as *checkout* would; returns the definition it wrote to *path*."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gw, "PROJECT_ROOT", checkout)
        patch.setattr(gw, "get_python_path", lambda: f"{checkout}/.venv/bin/python")
        installer()
    host.clear()
    return path.read_text()


def _install_system_unit():
    gw.systemd_install(system=True, non_interactive=True)


def test_setup_starts_the_installed_unit_without_moving_it(host, other, capsys):
    unit = gw.get_systemd_unit_path(system=True)
    installed = _install(other, unit, _install_system_unit, host)

    assert gw.ensure_gateway_service() is True

    assert unit.read_text() == installed
    assert "daemon-reload" not in host and "start" in host
    out = capsys.readouterr().out
    assert str(other) in out
    assert f"hermes gateway install --force --system --run-as-user {getpass.getuser()}" in out


@pytest.mark.parametrize("missing", ["hermes_cli/main.py", ".venv/bin/python"])
def test_refresh_repairs_a_unit_whose_install_is_gone(host, other, missing):
    unit = gw.get_systemd_unit_path(system=True)
    _install(other, unit, _install_system_unit, host)
    (other / missing).unlink()

    assert gw.refresh_systemd_unit_if_needed(system=True) is True
    assert gw.systemd_unit_is_current(system=True)


def test_refresh_updates_a_unit_of_the_same_checkout(host):
    unit = gw.get_systemd_unit_path(system=True)
    _install_system_unit()
    unit.write_text(unit.read_text().replace("RestartSec=5", "RestartSec=9"))

    assert gw.refresh_systemd_unit_if_needed(system=True) is True
    assert gw.systemd_unit_is_current(system=True)


def test_only_an_explicit_install_moves_the_unit(host, other, during_update, capsys):
    unit = gw.get_systemd_unit_path(system=True)
    installed = _install(other, unit, _install_system_unit, host)

    during_update(_install_system_unit)
    assert unit.read_text() == installed
    assert "definition updated" not in capsys.readouterr().out

    _install_system_unit()
    assert gw.systemd_unit_is_current(system=True)
    assert "daemon-reload" in host


def test_only_an_explicit_install_moves_the_shared_discord_hub(host, other):
    hub = gw.get_discord_hub_systemd_unit_path()
    install_hub = partial(gw._ensure_discord_hub_systemd_unit, system=False, run_as_user=None, enable_on_startup=False)
    installed = _install(other, hub, install_hub, host)

    assert gw.ensure_gateway_service() is True
    assert gw.get_systemd_unit_path().exists()
    assert hub.read_text() == installed

    gw.systemd_install()
    assert hub.read_text() == gw.generate_discord_hub_systemd_unit()


def test_only_an_explicit_install_moves_the_launchd_job(host, other, during_update):
    plist = gw.get_launchd_plist_path()
    installed = _install(other, plist, gw.launchd_install, host)

    assert gw.refresh_launchd_plist_if_needed() is False
    during_update(gw.launchd_install)
    assert plist.read_text() == installed and host == []

    gw.launchd_install()
    assert gw.launchd_plist_is_current()
    assert host == ["bootstrap"]
