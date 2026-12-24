"""Recovery across the real task bridge, cron store and fake Discord."""

import json

import pytest

from tests.plugins.home_server.test_tasks import (
    _create_args, _make_job_task, _past, _read_store,
    discord_server, go_binary, tasks,  # noqa: F401
)


def _call(tasks, **args):
    return json.loads(tasks.handle_track_task(args))


def _pings(server, created):
    return [m["content"] for m in server.state.messages[created["thread_id"]]
            if "<@4242>" in m["content"]]


def test_cron_unreadable(tasks, hermes, discord_server):
    watcher = _make_job_task(tasks, hermes)
    reminder = _call(tasks, **_create_args(wake={"kind": "due", "at": _past()}))
    path = hermes / "cron" / "jobs.json"
    saved = path.read_bytes()
    path.write_text('{"jobs": [')
    for _ in range(2):
        tasks._tick_home(hermes)
    assert len(_pings(discord_server, reminder)) == 1
    problem, = _pings(discord_server, watcher)
    assert "cron" in problem and "check" in problem
    assert path.read_text() == '{"jobs": ['
    path.write_bytes(saved)
    tasks._tick_home(hermes)
    assert _read_store(hermes)["tasks"][watcher["task_id"]]["state"] == "open"
    assert _pings(discord_server, watcher) == [problem]


@pytest.mark.parametrize("action", ["tick", "finish", "update"])
def test_retry_owner(tasks, hermes, discord_server, monkeypatch, action):
    import plugins.hermes_starts as hs

    with monkeypatch.context() as m:
        m.setattr(hs, "_resolve_ping_targets", lambda token: {"ok": False})
        created = _call(tasks, **_create_args(wake={"kind": "due", "at": _past()}))
    if action == "tick":
        tasks._tick_home(hermes)
    else:
        result = _call(tasks, action=action, task_id=created["task_id"],
                       updates={"needs_you": "Which build?"}, result="green")
        assert result["ok"], result
    assert len(_pings(discord_server, created)) == 1
    assert _read_store(hermes)["tasks"][created["task_id"]]["owner_id"] == "4242"


def test_owner_unavailable(tasks, hermes, discord_server, monkeypatch):
    import plugins.hermes_starts as hs

    with monkeypatch.context() as m:
        m.setattr(hs, "_resolve_ping_targets", lambda token: {"ok": False})
        created = _call(tasks, **_create_args(wake={"kind": "due", "at": _past()}))
        tasks._tick_home(hermes)
        assert len(discord_server.state.messages[created["thread_id"]]) == 1
    tasks._tick_home(hermes)
    assert len(_pings(discord_server, created)) == 1
