"""A process or command spelled ``mesmer`` is recognised exactly like its ``hermes`` twin.

``mesmer`` starts the same program, so every place that identifies the program by command name
must answer the same for both. Missing one leaves a live gateway invisible to updates, or lets a
job restart the gateway it runs inside.
"""

from __future__ import annotations

import os

import pytest

import hermes_state_holders
from cron.lifecycle_guard import contains_gateway_lifecycle_command
from gateway.config import Platform
from gateway.platforms.base import coerce_plaintext_gateway_command
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.status import looks_like_gateway_command_line, looks_like_gateway_runtime_command_line
from hermes_cli import dashboard_procs, profiles
from hermes_cli.console_engine import HermesConsoleEngine
from hermes_cli.container_boot import _strip_container_argv_prefix
from hermes_cli.process_identity import _hermes_holder_subcommand
from tools.environments import local as local_env

COMMANDS = ("hermes", "mesmer")


@pytest.mark.parametrize("command", COMMANDS)
def test_gateway_process(command):
    for launch in (command, f"/usr/local/bin/{command}", f"python /opt/app/.venv/bin/{command}"):
        assert looks_like_gateway_command_line(f"{launch} gateway run")
        assert looks_like_gateway_runtime_command_line(f"{launch} --profile work gateway run --replace")
        assert not looks_like_gateway_command_line(f"{launch} gateway status")


@pytest.mark.parametrize("command", COMMANDS)
def test_holder_subcommand(command):
    assert _hermes_holder_subcommand(f"/usr/local/bin/{command} --profile serve gateway run") == "gateway"
    assert _hermes_holder_subcommand(f"python /opt/app/.venv/bin/{command} serve") == "serve"
    assert _hermes_holder_subcommand(f"{command}-notes serve") is None


@pytest.mark.parametrize("command", COMMANDS)
def test_dashboard_scan(command, monkeypatch):
    monkeypatch.setattr(dashboard_procs, "_iter_process_table", lambda: [
        (999_001, f"python /opt/app/.venv/bin/{command} dashboard --port 9119"),
        (999_002, f"{command} chat"),
    ])
    assert 999_001 in dict(dashboard_procs._scan_dashboard_processes())
    assert 999_002 not in dict(dashboard_procs._scan_dashboard_processes())


@pytest.mark.parametrize("command", COMMANDS)
def test_dashboard_runtime_address(command):
    """The address decides which backend an update probes after its restart."""
    parse = dashboard_procs._parse_dashboard_runtime
    assert parse(f"/usr/local/bin/{command} serve --host 0.0.0.0 --port 9200") == ("serve", "0.0.0.0", 9200)
    assert parse(f"{command} dashboard --port=9300") == ("dashboard", "127.0.0.1", 9300)
    assert parse(f"{command} gateway run") is None
    assert parse(f"{command} chat -q {command} serve --port 9300") is None


@pytest.mark.parametrize("command", COMMANDS)
def test_profile_backend_and_state_db_holder(command):
    for argv in ([f"/usr/local/bin/{command}", "serve"], [command, "gateway", "run"]):
        assert profiles._is_hermes_argv(argv)
        assert hermes_state_holders._looks_like_hermes(argv)
    assert profiles._is_hermes_argv(["/usr/bin/python3", f"/opt/app/.venv/bin/{command}", "serve"])


def test_unrelated_mesmer_prefixed_programs_are_not_ours():
    for argv in (["mesmerize", "serve"], ["python3", "/home/me/mesmer-notes.py"]):
        assert not profiles._is_hermes_argv(argv)
        assert not hermes_state_holders._looks_like_hermes(argv)


@pytest.mark.parametrize("command", COMMANDS)
def test_container_argv_prefix_is_stripped(command):
    argv = ["/init", "/opt/hermes/docker/main-wrapper.sh", command, "gateway", "run"]
    assert _strip_container_argv_prefix(argv) == ["gateway", "run"]


@pytest.mark.parametrize("command", COMMANDS)
def test_console_accepts_a_pasted_command(command):
    engine = HermesConsoleEngine()
    assert engine.execute(f"{command} help").output == engine.execute("help").output


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("template", [
    "{0} gateway restart",
    "sudo /opt/app/.venv/bin/{0} gateway stop",
    "{0} -p ops gateway restart",
    "pkill -f '{0} gateway'",
    "pkill -f 'gateway.*{0}'",
    "pkill -f 'python.*{0}'",
])
def test_self_targeting_lifecycle_command_is_blocked(command, template, tmp_path, monkeypatch):
    # The profile-qualified form only blocks when it names the profile running the guard.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes" / "profiles" / "ops"))
    monkeypatch.setenv("HERMES_PROFILE", "ops")
    assert contains_gateway_lifecycle_command(template.format(command))


def test_lifecycle_guard_ignores_other_mesmer_text():
    assert not contains_gateway_lifecycle_command("mesmer gateway status")
    assert not contains_gateway_lifecycle_command("cat /docs/mesmer gateway-notes.md")


@pytest.mark.parametrize("command", COMMANDS)
def test_plaintext_restart_request(command):
    for text in (f"restart {command}", f"please restart the {command} gateway"):
        event = MessageEvent(text=text, source=SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="dm"))
        coerce_plaintext_gateway_command(event)
        assert event.text == "/restart"


@pytest.mark.parametrize("command", COMMANDS)
def test_child_path_is_found_from_the_running_command(command, tmp_path, monkeypatch):
    """A service started as ``<venv>/bin/<command>`` without that dir on PATH still finds it."""
    launcher = tmp_path / command
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(local_env, "_HERMES_BIN_DIR", local_env._SENTINEL)
    monkeypatch.setenv("PATH", os.devnull)
    monkeypatch.setattr("sys.argv", [str(launcher), "gateway", "run"])
    assert local_env._resolve_hermes_bin_dir() == str(tmp_path)


def test_profile_alias_cannot_take_the_command_name():
    """A ``mesmer`` profile alias would replace the product's own command in ~/.local/bin."""
    assert "reserved" in (profiles.check_alias_collision("mesmer") or "")
    # An existing profile of that name keeps working: only the alias file is refused.
    profiles.validate_profile_name("mesmer")
