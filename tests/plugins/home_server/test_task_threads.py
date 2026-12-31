"""Replies in a task's thread reach the agent, whatever interrupts the thread's registration."""

import json
import sqlite3
import subprocess
import threading

import pytest

import plugins.hermes_starts as hermes_starts
from tests.plugins.home_server.test_tasks import (
    _SEEDED, _create_args, _read_store, discord_server, go_binary, tasks,  # noqa: F401
)

_REAL_SEED = hermes_starts._seed_thread_session


def _call(tasks, **args):
    return json.loads(tasks.handle_track_task(args))


def _thread(hermes):
    task, = _read_store(hermes)["tasks"].values()
    return task["thread_id"]


def _registered(thread_id):
    from gateway.platforms.helpers import ThreadParticipationTracker

    return thread_id in ThreadParticipationTracker("discord"), [tid for tid, _, _ in _SEEDED].count(thread_id)


def _forget_registration(hermes):
    """What a store written before registrations were recorded looks like."""
    path = hermes / "home_server" / "tasks.json"
    store = json.loads(path.read_text())
    for task in store["tasks"]:
        task.pop("registered_thread", None)
    path.write_text(json.dumps(store))


def _openings(hermes, task_id):
    with sqlite3.connect(hermes / "state.db") as db:
        return [row[0] for row in db.execute(
            "SELECT content FROM messages WHERE role = 'assistant' AND content LIKE ?", (f"%{task_id}%",))]


def _die(*_args, **_kwargs):
    raise SystemExit


def test_crash_before_registration(tasks, hermes, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(tasks, "_seed_thread", _die)
        with pytest.raises(SystemExit):
            _call(tasks, **_create_args())
    assert _registered(_thread(hermes)) == (False, 0)
    for _ in range(3):
        tasks._tick_home(hermes)
    assert _registered(_thread(hermes)) == (True, 1)


@pytest.mark.parametrize("how", ["crash", "timeout"])
def test_replacement_thread_survives_a_failed_tick(tasks, hermes, discord_server, monkeypatch, how):
    _call(tasks, **_create_args())
    old = _thread(hermes)
    discord_server.state.channels.pop(old)
    bridge = tasks._call_bridge

    def interrupted(req):
        result = bridge(req)
        if req["op"] == "tick":
            raise SystemExit if how == "crash" else subprocess.TimeoutExpired("hometasks", 120)
        return result

    with monkeypatch.context() as m:
        m.setattr(tasks, "_call_bridge", interrupted)
        if how == "crash":
            m.setattr(tasks, "_seed_thread", _die)
            with pytest.raises(SystemExit):
                tasks._tick_home(hermes)
        else:
            tasks._tick_home(hermes)
    assert _thread(hermes) != old
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _registered(_thread(hermes)) == (True, 1)


def test_failed_seed_is_retried(tasks, hermes, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(hermes_starts, "_seed_thread_session", lambda *_: None)
        assert _call(tasks, **_create_args())["ok"]
        tasks._tick_home(hermes)
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _registered(_thread(hermes)) == (True, 1)


def test_older_tasks_are_registered(tasks, hermes, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(tasks, "_seed_thread", lambda *_: None)
        _call(tasks, **_create_args())
    _forget_registration(hermes)
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _registered(_thread(hermes)) == (True, 1)


@pytest.mark.parametrize("since", ["edited", "compacted"])
def test_seeded_session_is_not_seeded_again(tasks, hermes, monkeypatch, since):
    """An older record says nothing about a seed that did land, and its text may have moved on."""
    import hermes_state

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes / "state.db")
    monkeypatch.setattr(hermes_starts, "_seed_thread_session", _REAL_SEED)
    task_id = _call(tasks, **_create_args())["task_id"]
    before = _openings(hermes, task_id)
    assert len(before) == 1
    if since == "edited":
        assert _call(tasks, action="update", task_id=task_id, updates={"title": "Renamed"})["ok"]
    else:
        db = hermes_state.SessionDB(hermes / "state.db")
        with sqlite3.connect(hermes / "state.db") as raw:
            session_id, = raw.execute("SELECT session_id FROM messages").fetchone()
        db.archive_and_compact(session_id, [{"role": "user", "content": "Summary of earlier talk."}])
        db.close()
    _forget_registration(hermes)
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _openings(hermes, task_id) == before
    assert _read_store(hermes)["tasks"][task_id]["registered_thread"] == _thread(hermes)


def test_task_closed_before_registration(tasks, hermes, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(tasks, "_seed_thread", _die)
        with pytest.raises(SystemExit):
            _call(tasks, **_create_args())
    task_id, = _read_store(hermes)["tasks"]
    assert _call(tasks, action="finish", task_id=task_id, result="Bread is out.")["ok"]
    tasks._tick_home(hermes)
    assert _registered(_thread(hermes)) == (True, 1)


def test_overlapping_registrations_seed_once(tasks, hermes, monkeypatch):
    """A create and the tick loop can reach the same new thread together."""
    with monkeypatch.context() as m:
        m.setattr(tasks, "_seed_thread", lambda *_: False)
        _call(tasks, **_create_args())
    seeding, resume = threading.Event(), threading.Event()
    record = hermes_starts._seed_thread_session

    def slow(*args):
        seeding.set()
        assert resume.wait(30)
        return record(*args)

    monkeypatch.setattr(hermes_starts, "_seed_thread_session", slow)
    workers = [threading.Thread(target=tasks._register_threads, args=(hermes,)) for _ in range(2)]
    workers[0].start()
    assert seeding.wait(30)
    workers[1].start()
    workers[1].join(0.5)  # long enough to seed as well, were nothing in its way
    resume.set()
    for worker in workers:
        worker.join(30)
    assert _registered(_thread(hermes)) == (True, 1)
