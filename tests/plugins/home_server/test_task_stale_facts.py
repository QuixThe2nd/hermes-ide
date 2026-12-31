"""Facts about a cron job can reach the task store later than newer ones."""

from datetime import datetime

import pytest

from tests.plugins.home_server.test_task_recovery import _call, _pings
from tests.plugins.home_server.test_tasks import (  # noqa: F401
    _create_args,
    _read_store,
    discord_server,
    go_binary,
    tasks,
)


@pytest.fixture
def overlap(tasks, monkeypatch):
    """Run something between a tick's look at cron and its use of the facts."""
    bridge = tasks._call_bridge

    def arrange(meanwhile):
        def call(request):
            if request["op"] == "tick":
                monkeypatch.setattr(tasks, "_call_bridge", bridge)
                meanwhile()
            return bridge(request)

        monkeypatch.setattr(tasks, "_call_bridge", call)

    return arrange


@pytest.mark.parametrize("paused_first", [True, False])
def test_overtaken_tick_changes_nothing(tasks, hermes, discord_server, overlap, paused_first):
    from cron.jobs import create_job, pause_job, resume_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
        if paused_first:
            pause_job(jid)
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))
    tasks._tick_home(hermes)

    def meanwhile():
        with use_cron_store(hermes):
            (resume_job if paused_first else pause_job)(jid)
        tasks._tick_home(hermes)

    overlap(meanwhile)
    tasks._tick_home(hermes)
    tasks._tick_home(hermes)
    assert _read_store(hermes)["tasks"][created["task_id"]]["state"] == ("open" if paused_first else "broken")
    assert len(_pings(discord_server, created)) == 1


@pytest.mark.parametrize("problem", ["removed", "unreadable"])
def test_overtaken_tick_without_a_job(tasks, hermes, discord_server, overlap, monkeypatch, problem):
    import cron.jobs as jobs

    with jobs.use_cron_store(hermes):
        jid = jobs.create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def look(_job_id):
        if problem == "unreadable":
            raise OSError("no access")

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "get_job", look)

        def meanwhile():
            patch.undo()
            tasks._tick_home(hermes)

        overlap(meanwhile)
        tasks._tick_home(hermes)
    assert _read_store(hermes)["tasks"][created["task_id"]]["state"] == "open"
    assert _pings(discord_server, created) == []


def test_watcher_seen_before_its_activation(tasks, hermes, discord_server, overlap, monkeypatch):
    """The setup of a new watcher finishes while a tick still has it paused."""
    import cron.jobs as jobs

    resume = jobs.resume_job
    with monkeypatch.context() as patch:
        patch.setattr(jobs, "resume_job", lambda _jid: None)
        patch.setattr(tasks, "_compensate_drop", lambda *_args: None)  # the gateway died here
        _call(tasks, **_create_args(
            task_type="waiting", wake={"kind": "job", "schedule": "every 1h", "prompt": "check"}))
    task, = _read_store(hermes)["tasks"].values()
    assert task["wake"]["setup_key"] and task["wake"]["job_id"]
    monkeypatch.setattr(jobs, "resume_job", resume)
    overlap(lambda: tasks._setup_watchers(hermes, tasks._bridge_env(hermes)))
    tasks._tick_home(hermes)
    created = {"task_id": task["id"], "thread_id": task["thread_id"]}
    assert _read_store(hermes)["tasks"][task["id"]]["state"] == "open"
    assert _pings(discord_server, created) == []


def test_later_look_has_the_later_time(tasks, hermes):
    from cron.jobs import use_cron_store

    with use_cron_store(hermes):
        looks = [tasks._gather_job_facts(["gone"])["gone"] for _ in range(2)]
    first, second = (datetime.fromisoformat(look["checked_at"]) for look in looks)
    assert first < second
