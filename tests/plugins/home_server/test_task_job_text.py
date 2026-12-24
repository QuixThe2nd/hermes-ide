"""A cron job that a task created keeps the text its task has now."""

import json
import threading

import pytest

from tests.plugins.home_server.test_task_args import _LIFECYCLE
from tests.plugins.home_server.test_task_recovery import _call, _pings
from tests.plugins.home_server.test_tasks import (  # noqa: F401
    _create_args,
    _make_job_task,
    _read_store,
    discord_server,
    go_binary,
    tasks,
)

_FIELDS = ["title", "what", "hear_back", "stop_condition"]
_BY_HAND = "edited by hand"


def _job(home):
    from cron.jobs import load_jobs, use_cron_store

    with use_cron_store(home):
        job, = load_jobs()
    return job


def _write_prompt(home, prompt):
    from cron.jobs import update_job, use_cron_store

    with use_cron_store(home):
        assert update_job(_job(home)["id"], {"prompt": prompt})


def _update(tasks, created, **fields):
    return _call(tasks, action="update", task_id=created["task_id"], updates=fields)


def _opening(server, created):
    return server.state.messages[created["thread_id"]][0]["content"]


@pytest.mark.parametrize("field", _FIELDS)
def test_job_follows_an_update(tasks, hermes, discord_server, field):
    created = _make_job_task(tasks, hermes)
    before = _job(hermes)
    result = _update(tasks, created, **{field: "Parcel B"})
    assert result["ok"] and "note" not in result, result
    job = _job(hermes)
    assert "Parcel B" in job["prompt"] and "is the build green?" in job["prompt"]
    assert {**job, "prompt": ""} == {**before, "prompt": ""}
    tasks._tick_home(hermes)
    assert _job(hermes) == job and _BY_HAND not in _opening(discord_server, created)


@pytest.mark.parametrize("lost", ["before the job is read", "before the job is saved", "after the job is saved"])
def test_interrupted_update_reaches_the_job(tasks, hermes, discord_server, monkeypatch, lost):
    import cron.jobs as jobs

    created = _make_job_task(tasks, hermes)
    bridge, update_job = tasks._call_bridge, jobs.update_job

    def interrupted(*args):
        if lost == "after the job is saved":
            update_job(*args)
        raise OSError("killed")

    for text in ("Parcel B", "Parcel C"):
        with monkeypatch.context() as m:
            m.setattr(jobs, "update_job", interrupted)
            if lost == "before the job is read":
                m.setattr(tasks, "_call_bridge", lambda request: interrupted() if "prompts" in request else bridge(request))
            result = _update(tasks, created, what=text)
            assert result["ok"] and "next check" in result["note"], result
    tasks._tick_home(hermes)
    assert "Parcel C" in _job(hermes)["prompt"] and "Parcel B" not in _job(hermes)["prompt"]
    tasks._tick_home(hermes)
    assert _BY_HAND not in _opening(discord_server, created)


def test_update_while_the_job_is_being_set_up(tasks, hermes, monkeypatch):
    """The gateway died between creating the job and linking it."""
    bridge = tasks._call_bridge

    def killed(request):
        if request["op"] in ("link_job", "drop"):
            raise OSError("killed")
        return bridge(request)

    with monkeypatch.context() as m:
        m.setattr(tasks, "_call_bridge", killed)
        assert not _make_job_task(tasks, hermes)["ok"]
    (task_id, task), = _read_store(hermes)["tasks"].items()
    assert task["wake"]["setup_key"] and task["what"] in _job(hermes)["prompt"]
    assert _update(tasks, {"task_id": task_id}, what="Parcel B")["ok"]
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _job(hermes)["enabled"] and "Parcel B" in _job(hermes)["prompt"]


@pytest.mark.parametrize("edited", ["own words", "added line"])
def test_prompt_edited_by_hand_is_kept(tasks, hermes, discord_server, edited):
    created = _make_job_task(tasks, hermes)
    original = _job(hermes)["prompt"]
    by_hand = "Only look at the red builds." if edited == "own words" else original + "\n- Ignore Sundays."
    _write_prompt(hermes, by_hand)
    result = _update(tasks, created, what="Parcel B")
    assert result["ok"] and _BY_HAND in result["note"], result
    for _ in range(2):
        tasks._tick_home(hermes)
    assert _job(hermes)["prompt"] == by_hand
    assert _BY_HAND in _opening(discord_server, created) and "Parcel B" in _opening(discord_server, created)
    assert not _pings(discord_server, created)
    # Undoing the edit hands the job back to its task.
    _write_prompt(hermes, original)
    for _ in range(2):
        tasks._tick_home(hermes)
    assert "Parcel B" in _job(hermes)["prompt"] and _BY_HAND not in _opening(discord_server, created)


@pytest.mark.parametrize("first_write", ["works", "fails"])
def test_new_thread_and_new_text_together(tasks, hermes, discord_server, monkeypatch, first_write):
    import cron.jobs as jobs

    created = _make_job_task(tasks, hermes)
    del discord_server.state.channels[created["thread_id"]]
    tasks._call_bridge(dict(tasks._bridge_env(hermes), op="update", ref=created["task_id"], update={"what": "Parcel B"}))
    update_job = jobs.update_job

    def refuses_text(job_id, updates):
        if "deliver" not in updates:
            raise OSError("disk full")
        return update_job(job_id, updates)

    with monkeypatch.context() as m:
        if first_write == "fails":
            m.setattr(jobs, "update_job", refuses_text)
        tasks._tick_home(hermes)
    thread = _read_store(hermes)["tasks"][created["task_id"]]["thread_id"]
    assert _job(hermes)["deliver"].endswith(thread)
    for _ in range(2):
        tasks._tick_home(hermes)
    prompt = _job(hermes)["prompt"]
    assert "Parcel B" in prompt and prompt.count(thread) == 1 and created["thread_id"] not in prompt
    assert _BY_HAND not in _opening(discord_server, {"thread_id": thread})


def test_edit_during_a_move_to_a_new_thread(tasks, hermes, discord_server, monkeypatch):
    import cron.jobs as jobs

    created = _make_job_task(tasks, hermes)
    prompt, get_job = _job(hermes)["prompt"], jobs.get_job
    editor = threading.Thread(target=_write_prompt, args=(hermes, "Ignore Sundays.\n" + prompt))

    def read_then_edited(job_id):
        job = get_job(job_id)
        editor.start()
        editor.join(1)  # waits its turn if the cron store is locked
        return job

    with monkeypatch.context() as m, jobs.use_cron_store(hermes):
        m.setattr(jobs, "get_job", read_then_edited)
        tasks._retarget_watcher({"job_id": _job(hermes)["id"], "previous": _job(hermes)["deliver"],
                                 "delivery": "discord:1:2", "url": "https://discord.com/channels/1/2"})
    editor.join()
    assert _job(hermes)["deliver"] == "discord:1:2" and _job(hermes)["prompt"].startswith("Ignore Sundays.")


def test_job_the_user_linked_is_never_changed(tasks, hermes, discord_server):
    from cron.jobs import create_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="user's own job", schedule="1h", deliver="discord:1:2")["id"]
    before = _job(hermes)
    created = _call(tasks, **_create_args(wake={"kind": "existing_job", "job_id": jid}))
    for field in _FIELDS:  # the job never gets this text, so none of it is dangerous
        assert _update(tasks, created, **{field: _LIFECYCLE})["ok"]
    tasks._tick_home(hermes)
    assert _job(hermes) == before and _BY_HAND not in _opening(discord_server, created)


@pytest.mark.parametrize("field", _FIELDS)
def test_lifecycle_command_is_refused_for_a_linked_job(tasks, hermes, discord_server, field):
    created = _make_job_task(tasks, hermes)
    before = _read_store(hermes), _job(hermes), _opening(discord_server, created)
    result = _update(tasks, created, **{field: _LIFECYCLE})
    assert not result["ok"] and "gateway" in result["error"], result
    assert (_read_store(hermes), _job(hermes), _opening(discord_server, created)) == before
    # A question does not reach the job.
    assert _update(tasks, created, needs_you=_LIFECYCLE)["ok"]


def _written_by_an_older_build(home, **fields):
    """Older builds kept neither the job's instructions nor its last text."""
    path = home / "home_server" / "tasks.json"
    store = json.loads(path.read_text())
    task, = store["tasks"]
    for key in ("prompt", "prompt_keys"):
        task["wake"].pop(key, None)
    task.update(fields)
    path.write_text(json.dumps(store))
    prompt = "\n".join(line for line in _job(home)["prompt"].split("\n") if "hears back" not in line)
    _write_prompt(home, prompt)
    return prompt


@pytest.mark.parametrize("stale", [False, True])
def test_job_from_an_older_build(tasks, hermes, discord_server, stale):
    created = _make_job_task(tasks, hermes)
    prompt = _written_by_an_older_build(hermes, **({"what": "Parcel A"} if stale else {}))
    tasks._tick_home(hermes)
    assert _update(tasks, created, what="Parcel B")["ok"]
    for _ in range(2):
        tasks._tick_home(hermes)
    if stale:  # an update left the job behind, which looks the same as an edit by hand
        assert _job(hermes)["prompt"] == prompt and _BY_HAND in _opening(discord_server, created)
    else:
        assert "Parcel B" in _job(hermes)["prompt"] and "is the build green?" in _job(hermes)["prompt"]
        assert _BY_HAND not in _opening(discord_server, created)


def test_lifecycle_command_saved_by_an_older_build(tasks, hermes, discord_server):
    """hear_back did not reach the job then, so it was not checked."""
    created = _make_job_task(tasks, hermes)
    prompt = _written_by_an_older_build(hermes, hear_back=_LIFECYCLE)
    tasks._tick_home(hermes)
    assert _job(hermes)["prompt"] == prompt
    assert _update(tasks, created, hear_back="Parcel B")["ok"]
    assert "Parcel B" in _job(hermes)["prompt"] and "is the build green?" in _job(hermes)["prompt"]
