"""Cron and exception text loses its credentials before it is saved, posted, returned or logged."""

import subprocess

import pytest

from plugins.home_server.tasks import _go_binary  # the real one; the tasks fixture replaces it
from tests.plugins.home_server.test_task_recovery import _call, _pings, _shared_job
from tests.plugins.home_server.test_tasks import (
    _SEEDED, _create_args, _make_job_task, _read_store,
    discord_server, go_binary, tasks,  # noqa: F401
)

# Synthetic; each is a form a different part of the redactor has to catch.
_SECRETS = ("sk-" + "A" * 32, "userpw-FAKE", "param-FAKE", "PATHFAKE" * 4)
_ERROR = (f"build 42 refused {_SECRETS[0]} at https://ci:{_SECRETS[1]}@ci.test/run?token={_SECRETS[2]} "
          f"and https://api.telegram.test/bot12345:{_SECRETS[3]}/send")


@pytest.fixture(autouse=True)
def preference_off(monkeypatch):
    # The user's own preference is about their logs, not about what leaves cron.
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)


@pytest.fixture()
def leaks(hermes, discord_server, caplog):
    def find(*results):
        seen = {
            "store": (hermes / "home_server" / "tasks.json").read_text(),
            "discord": str(discord_server.state.messages),
            "session": str(_SEEDED),
            "result": str(results),
            "log": "\n".join(caplog.handler.format(r) for r in caplog.records
                             if r.name == "plugins.home_server.tasks"),
        }
        return [(place, secret) for place, text in seen.items() for secret in _SECRETS if secret in text]
    return find


def _raise(*_args, **_kwargs):
    raise ValueError(_ERROR)


def _record_failure(fact, job_id):
    from cron.executions import create_execution, finish_execution, mark_execution_running
    from cron.jobs import mark_job_run, remove_job

    if fact == "last_error":
        mark_job_run(job_id, False, error=_ERROR)
    elif fact == "last_delivery_error":
        mark_job_run(job_id, True, delivery_error=_ERROR)
    else:
        run = create_execution(job_id, source="test")
        mark_execution_running(run["id"])
        finish_execution(run["id"], success=False, error=_ERROR)
        if fact == "error of a removed job":
            remove_job(job_id)


@pytest.mark.parametrize("fact", [
    "last_error", "last_delivery_error", "execution error", "error of a removed job"])
def test_job_errors(tasks, hermes, discord_server, leaks, fact):
    from cron.jobs import use_cron_store

    created = _make_job_task(tasks, hermes)
    with use_cron_store(hermes):
        _record_failure(fact, _read_store(hermes)["tasks"][created["task_id"]]["wake"]["job_id"])
    tasks._tick_home(hermes)
    ping, = _pings(discord_server, created)
    assert "build 42 refused" in ping
    assert not leaks(_call(tasks, action="list"))


def test_setup_error_on_a_tick(tasks, hermes, discord_server, leaks, monkeypatch):
    channel = discord_server.state.channels.pop("7001")
    created = _make_job_task(tasks, hermes)
    discord_server.state.channels["7001"] = channel
    monkeypatch.setattr("cron.jobs.create_job", _raise)
    tasks._tick_home(hermes)
    task = _read_store(hermes)["tasks"][created["task_id"]]
    ping, = _pings(discord_server, task)
    assert "build 42 refused" in ping
    assert not leaks(_call(tasks, action="list"))


def test_setup_error_on_create(tasks, hermes, leaks, monkeypatch):
    monkeypatch.setattr("cron.jobs.create_job", _raise)
    result = _make_job_task(tasks, hermes)
    task, = _read_store(hermes)["tasks"].values()
    assert "build 42 refused" in result["error"] and "build 42 refused" in task["close_reason"]
    assert not leaks(result)


@pytest.mark.parametrize("op", ["create", "drop", "tick", "watcher_error"])
def test_bridge_errors(tasks, hermes, discord_server, leaks, caplog, monkeypatch, op):
    bridge = tasks._call_bridge

    def lost(request):
        result = bridge(request)
        if request["op"] == op:
            raise RuntimeError(_ERROR)
        return result

    if op == "watcher_error":
        channel = discord_server.state.channels.pop("7001")
        _make_job_task(tasks, hermes)
        discord_server.state.channels["7001"] = channel
    monkeypatch.setattr(tasks, "_call_bridge", lost)
    if op in ("drop", "watcher_error"):
        monkeypatch.setattr("cron.jobs.create_job", _raise)
    result = None if op == "watcher_error" else _make_job_task(tasks, hermes)
    tasks._tick_home(hermes)
    assert "build 42 refused" in (str(result) if op == "create" else caplog.text)
    assert not leaks(result)


def test_delivery_move_error(tasks, hermes, leaks, caplog, monkeypatch):
    _, (first, _) = _shared_job(tasks, hermes)
    monkeypatch.setattr("cron.jobs.update_job", _raise)
    result = _call(tasks, action="finish", task_id=first, result="green")
    assert result["ok"], result
    assert "the next check moves the deliveries" in caplog.text and "build 42 refused" in caplog.text
    assert not leaks(result)


def test_build_error(tasks, leaks, caplog, monkeypatch):
    assert _call(tasks, **_create_args())["ok"]
    # Character 200 falls inside the first password. A cut there drops the "@" that marks it as one.
    stderr = f"{'x' * 179} https://ci:{'pw-FAKE-' * 8}@ci.test\n{_ERROR}"
    monkeypatch.setattr(tasks, "_go_binary", _go_binary)
    monkeypatch.setattr(subprocess, "run", lambda command, **_kwargs: subprocess.CompletedProcess(
        command, 1, "", stderr))
    result = _call(tasks, action="list")
    assert "engine is unavailable" in result["error"]
    assert "pw-FAKE" not in caplog.text and not leaks(result)
    assert "go build exit 1" in caplog.text and "build 42 refused" in caplog.text


def test_long_engine_output_is_cut_after_redaction(tasks, leaks, tmp_path, monkeypatch):
    # The cut falls inside the password, before the "@" that marks it as one.
    engine = tmp_path / "engine"
    engine.write_text(f"#!/bin/sh\nprintf '{'x' * 180}https://ci:{'pw-FAKE-' * 8}@ci.test' >&2\nexit 2\n")
    engine.chmod(0o755)
    monkeypatch.setattr(tasks, "_go_binary", lambda: str(engine))
    result = _call(tasks, **_create_args())
    assert "exit 2" in result["error"] and "pw-FAKE" not in result["error"]


def test_unredactable_error_is_withheld(tasks, hermes, discord_server, leaks, monkeypatch):
    from cron.jobs import use_cron_store

    created = _make_job_task(tasks, hermes)
    with use_cron_store(hermes):
        _record_failure("last_error", _read_store(hermes)["tasks"][created["task_id"]]["wake"]["job_id"])
    monkeypatch.setattr("agent.redact.redact_sensitive_text", _raise)
    tasks._tick_home(hermes)
    ping, = _pings(discord_server, created)
    assert "build 42" not in ping and "[REDACTED - redaction failed]" in ping
    assert not leaks()
