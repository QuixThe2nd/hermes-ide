"""Recovery across the real task bridge, cron store and fake Discord."""

import json

import pytest

from tests.plugins.home_server.test_tasks import (
    _create_args, _future, _make_job_task, _past, _read_store,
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
        said = {"finish": {"result": "green"}, "update": {"updates": {"needs_you": "Which build?"}}}
        result = _call(tasks, action=action, task_id=created["task_id"], **said[action])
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


def test_saved_pending_watcher(tasks, hermes, discord_server):
    from cron.jobs import load_jobs

    channel = discord_server.state.channels.pop("7001")
    created = _make_job_task(tasks, hermes)
    assert created["ok"] and created["task_id"] and "pending" in created["note"].lower(), created
    assert not created.get("thread_url") and not load_jobs()
    discord_server.state.channels[channel["id"]] = channel
    for _ in range(2):
        tasks._tick_home(hermes)
    task = _read_store(hermes)["tasks"][created["task_id"]]
    job, = load_jobs()
    thread, = discord_server.state.threads()
    assert job["id"] == task["wake"]["job_id"]
    assert job["deliver"].endswith(":" + thread["id"])
    assert "is the build green?" in job["prompt"]


def test_lost_create_reply(tasks, hermes, monkeypatch):
    bridge = tasks._call_bridge

    def lost(req):
        result = bridge(req)
        if req["op"] == "create":
            raise RuntimeError("bridge response lost")
        return result

    monkeypatch.setattr(tasks, "_call_bridge", lost)
    created = _call(tasks, **_create_args())
    task, = _read_store(hermes)["tasks"].values()
    assert created["ok"] and created["task_id"] == task["id"]


def test_restart_before_link(tasks, hermes, monkeypatch):
    import cron.jobs as jobs

    bridge = tasks._call_bridge

    def interrupted(req):
        if req["op"] == "link_job":
            raise SystemExit
        return bridge(req)

    with monkeypatch.context() as m:
        m.setattr(tasks, "_call_bridge", interrupted)
        with pytest.raises(SystemExit):
            _make_job_task(tasks, hermes)
    original, = jobs.load_jobs()
    tasks._tick_home(hermes)
    task, = _read_store(hermes)["tasks"].values()
    recovered, = jobs.load_jobs()
    assert task["wake"].get("job_id") == original["id"] == recovered["id"]
    assert recovered["enabled"]


@pytest.mark.parametrize("retry", ["finish", "tick"])
def test_cleanup_retry(tasks, hermes, discord_server, monkeypatch, retry):
    import cron.jobs as jobs

    created = _make_job_task(tasks, hermes)
    owned, = jobs.load_jobs()
    user = jobs.create_job(prompt="mine", name=owned["id"], schedule="every 1h")
    args = dict(action="finish", task_id=created["task_id"], result="green")
    with monkeypatch.context() as m:
        def busy(job_id):
            raise OSError("busy")
        m.setattr(jobs, "remove_job", busy)
        _call(tasks, **args)
    if retry == "finish":
        assert _call(tasks, **args)["already_done"]
    tasks._tick_home(hermes)
    tasks._tick_home(hermes)
    assert [j["id"] for j in jobs.load_jobs()] == [user["id"]]
    assert len(_pings(discord_server, created)) == 1


@pytest.mark.parametrize("trouble", ["owner unknown", "Discord down", "reply lost", "killed after saving"])
@pytest.mark.parametrize("action,text,state,outcome", [
    ("finish", {"result": "green"}, "done", "green"),
    ("drop", {"reason": "not needed"}, "dropped", "dropped without a result"),
], ids=["finish", "drop"])
def test_saved_outcome_is_a_success(
    tasks, hermes, discord_server, monkeypatch, action, text, state, outcome, trouble,
):
    import cron.jobs as jobs
    import plugins.hermes_starts as hs

    bridge = tasks._call_bridge

    def lose_reply(req):
        result = bridge(req)
        if req["op"] == action:
            raise RuntimeError("bridge timed out")
        return result

    def refuse(handler):
        handler._body()
        handler._send(503, {"message": "down"})

    with monkeypatch.context() as m:
        if trouble == "owner unknown":
            m.setattr(hs, "_resolve_ping_targets", lambda token: {"ok": False})
        created = _make_job_task(tasks, hermes)
        if trouble in ("Discord down", "killed after saving"):
            m.setattr(discord_server.RequestHandlerClass, "do_POST", refuse)
        if trouble in ("reply lost", "killed after saving"):
            m.setattr(tasks, "_call_bridge", lose_reply)
        # A drop pings nobody, so it needs no owner.
        closes = trouble == "reply lost" or (action, trouble) == ("drop", "owner unknown")
        for _ in range(2):
            result = _call(tasks, action=action, task_id=created["thread_id"], **text)
            assert result["ok"] and result["task_id"] == created["task_id"], result
            assert (result["state"] == state) == closes
            note = result.get("note", "")
            assert closes or all(part in note for part in ("saved", "next check", "not repeat")), note
        assert bool(jobs.load_jobs()) != closes
    tasks._tick_home(hermes)
    tasks._tick_home(hermes)  # the job goes one check after its task
    task = _read_store(hermes)["tasks"][created["task_id"]]
    assert (task["state"], task["close_reason"]) == (state, *text.values())
    assert discord_server.state.channels[created["thread_id"]]["thread_metadata"]["archived"]
    posts = discord_server.state.messages[created["thread_id"]]
    assert len([m for m in posts if outcome in m["content"]]) == 1
    assert not jobs.load_jobs()


@pytest.mark.parametrize("killed", ["after closing", "before the outcome was posted"])
def test_saved_outcome_in_a_replaced_thread_is_a_success(tasks, hermes, discord_server, monkeypatch, killed):
    """The conversation still knows the thread that the call had to replace."""
    bridge, closes = tasks._call_bridge, killed == "after closing"

    def lose_reply(req):
        result = bridge(req)
        if req["op"] == "finish":
            raise RuntimeError("bridge failed (exit -9)")
        return result

    def refuse(handler):
        handler._body()
        handler._send(503, {"message": "down"})

    created = _call(tasks, **_create_args())
    old = created["thread_id"]
    del discord_server.state.channels[old]
    with monkeypatch.context() as m:
        m.setattr(tasks, "_call_bridge", lose_reply)
        if not closes:
            m.setattr(discord_server.RequestHandlerClass, "do_POST", refuse)
        for _ in range(2):
            result = _call(tasks, action="finish", thread_id=old, result="green")
            assert result["ok"] and result["task_id"] == created["task_id"], result
            assert (result["state"] == "done") == closes == ("note" not in result)
    tasks._tick_home(hermes)
    task = _read_store(hermes)["tasks"][created["task_id"]]
    assert task["state"] == "done" and task["thread_id"] not in ("", old)
    posts = discord_server.state.messages[task["thread_id"]]
    assert len([m for m in posts if "green" in m["content"]]) == 1


def test_saved_question_is_a_success(tasks, hermes, discord_server, monkeypatch):
    from cron.jobs import load_jobs, update_job

    def refuse(handler):
        handler._body()
        handler._send(503, {"message": "down"})

    created = _make_job_task(tasks, hermes)
    update_job(load_jobs()[0]["id"], {"prompt": "my own words"})
    args = dict(action="update", task_id=created["task_id"], updates={"needs_you": "Which build?", "what": "Parcel B"})
    with monkeypatch.context() as m:
        m.setattr(discord_server.RequestHandlerClass, "do_POST", refuse)
        # Only the first call changes the job's text, so only it has a note on that.
        for about_the_job in ("edited by hand", ""):
            result = _call(tasks, **args)
            assert result["ok"] and result["task"]["needs_you"] == "Which build?", result
            assert "pending" not in result, "the raw reason belongs in the note, redacted"
            for part in ("saved", "next check", "not repeat", "503", about_the_job):
                assert part in result["note"]
    assert not _pings(discord_server, created)
    for _ in range(2):
        tasks._tick_home(hermes)
    ping, = _pings(discord_server, created)
    assert "Which build?" in ping


@pytest.mark.parametrize("action", ["create", "finish"])
def test_refused_call_names_its_reason(tasks, hermes, monkeypatch, action):
    created = _call(tasks, **_create_args())
    before = _read_store(hermes)
    bridge = tasks._call_bridge

    def gone(req):
        if req["op"] == action:
            raise RuntimeError("bridge killed before saving")
        if req["op"] == "list":
            raise RuntimeError("no list either")
        return bridge(req)

    monkeypatch.setattr(tasks, "_call_bridge", gone)
    args = {"create": _create_args(),
            "finish": {"action": "finish", "task_id": created["task_id"], "result": "green"}}[action]
    result = _call(tasks, **args)
    assert not result["ok"] and "bridge killed before saving" in result["error"], result
    assert _read_store(hermes) == before


def test_job_that_outlives_its_closed_task(tasks, hermes, discord_server, monkeypatch):
    import cron.jobs as jobs

    created = _make_job_task(tasks, hermes)
    with monkeypatch.context() as m:
        m.setattr(jobs, "remove_job", lambda job_id: False)
        result = _call(tasks, action="finish", task_id=created["task_id"], result="green")
    assert result["ok"] and result["state"] == "done" and not result["removed_job_id"], result
    assert "cron job" in result["note"] and "next check" in result["note"]
    assert jobs.load_jobs()
    tasks._tick_home(hermes)
    assert not jobs.load_jobs()


def _shared_job(tasks, hermes):
    """A job made for a first task and linked by a second one."""
    from cron.jobs import load_jobs

    first = _make_job_task(tasks, hermes)
    job, = load_jobs()
    second = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": job["id"]}))
    return job["id"], [first["task_id"], second["task_id"]]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["owner first", "owner last"])
def test_shared_job_stays_until_its_last_task_closes(tasks, hermes, discord_server, order):
    from cron.jobs import get_job, load_jobs

    jid, ids = _shared_job(tasks, hermes)
    first, last = (ids[n] for n in order)
    closed = _call(tasks, action="finish", task_id=first, result="green")
    assert closed["ok"] and closed["removed_job_id"] is None, closed
    for _ in range(2):
        tasks._tick_home(hermes)
    assert get_job(jid)["enabled"]
    task = _read_store(hermes)["tasks"][last]
    assert task["state"] == "open" and not _pings(discord_server, task)
    closed = _call(tasks, action="drop", task_id=last, reason="not needed")
    assert closed["ok"] and closed["removed_job_id"] == jid, closed
    assert load_jobs() == []


@pytest.mark.parametrize("trouble", ["", "close pending", "cron store busy"])
def test_shared_job_delivers_to_the_open_task(tasks, hermes, discord_server, monkeypatch, trouble):
    """A delivery to the closed task's thread would reopen it."""
    import cron.jobs as jobs

    def refuse(handler):
        handler._body()
        handler._send(503, {"message": "down"})

    def busy(*_args):
        raise OSError("busy")

    jid, (first, second) = _shared_job(tasks, hermes)
    records = _read_store(hermes)["tasks"]
    old, new = (f"discord:{t['channel_id']}:{t['thread_id']}" for t in (records[first], records[second]))
    assert jobs.get_job(jid)["deliver"] == old
    with monkeypatch.context() as m:
        if trouble == "close pending":
            m.setattr(discord_server.RequestHandlerClass, "do_POST", refuse)
        elif trouble:
            m.setattr(jobs, "update_job", busy)
        closed = _call(tasks, action="finish", task_id=first, result="green")
    assert closed["ok"], closed
    assert jobs.get_job(jid)["deliver"] == (old if trouble else new)
    tasks._tick_home(hermes)
    job = jobs.get_job(jid)
    assert job["deliver"] == new and job["enabled"]
    assert records[second]["thread_id"] in job["prompt"] and "is the build green?" in job["prompt"]
    assert discord_server.state.channels[records[first]["thread_id"]]["thread_metadata"]["archived"]


def test_job_of_the_user_keeps_its_delivery(tasks, hermes, discord_server):
    from cron.jobs import create_job, get_job

    job = create_job(prompt="mine", schedule="every 1h", deliver="discord:9:9")
    wake = {"kind": "existing_job", "job_id": job["id"]}
    ids = [_call(tasks, **_create_args(task_type="waiting", wake=wake))["task_id"] for _ in range(2)]
    for task_id in ids:
        assert _call(tasks, action="finish", task_id=task_id, result="green")["ok"]
        tasks._tick_home(hermes)
        kept = get_job(job["id"])
        assert (kept["deliver"], kept["prompt"]) == ("discord:9:9", "mine")


def test_shared_job_is_removed_once_by_overlapping_closes(tasks, hermes, monkeypatch):
    import threading

    import cron.jobs as jobs

    jid, ids = _shared_job(tasks, hermes)
    together, send, remove = threading.Barrier(2), tasks._call_saving, jobs.remove_job
    removed, results = [], []
    monkeypatch.setattr(tasks, "_call_saving", lambda *args: together.wait(30) is not None and send(*args))
    monkeypatch.setattr(jobs, "remove_job", lambda job_id: removed.append(job_id) or remove(job_id))
    calls = [threading.Thread(target=lambda task_id=task_id: results.append(
        _call(tasks, action="finish", task_id=task_id, result="green"))) for task_id in ids]
    for call in calls:
        call.start()
    for call in calls:
        call.join(60)
    assert [r["ok"] for r in results] == [True, True], results
    assert removed == [jid] and jobs.load_jobs() == []


@pytest.mark.parametrize("busy", [False, True])
def test_failed_link_cleanup(tasks, hermes, monkeypatch, busy):
    import cron.jobs as jobs

    bridge = tasks._call_bridge

    def lose_link(req):
        if req["op"] == "link_job":
            raise RuntimeError("link lost")
        return bridge(req)

    with monkeypatch.context() as m:
        m.setattr(tasks, "_call_bridge", lose_link)
        if busy:
            m.setattr(jobs, "remove_job", lambda job_id: False)
        assert not _make_job_task(tasks, hermes)["ok"]
    if busy:
        tasks._tick_home(hermes)
    assert not jobs.load_jobs()


def test_invalid_schedule_with_pending_display(tasks, hermes, discord_server):
    discord_server.state.channels.pop("7001")
    wake = {"kind": "job", "prompt": "watch", "schedule": "not a schedule"}
    result = _call(tasks, **_create_args(wake=wake))
    assert not result["ok"] and "schedule" in result["error"]
    assert not (hermes / "home_server" / "tasks.json").exists()


@pytest.mark.parametrize("wake", [
    {"kind": "job", "prompt": "watch", "schedule": "every 1h"},
    {"kind": "existing_job", "job_id": "abc"},
], ids=["new job", "existing job"])
def test_unreadable_cron_store_refuses_before_saving(tasks, hermes, discord_server, wake):
    path = hermes / "cron" / "jobs.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{ broken")
    before = set(discord_server.state.channels)
    result = _call(tasks, **_create_args(task_type="waiting", wake=wake))
    assert not result["ok"] and "Cron database corrupted" in result["error"], result
    assert not (hermes / "home_server" / "tasks.json").exists()
    assert set(discord_server.state.channels) == before
    assert path.read_text() == "{ broken"


@pytest.mark.parametrize("cleanup", [True, False], ids=["cleaned up", "cleanup pending"])
def test_late_watcher_failure_names_its_reason(tasks, hermes, monkeypatch, cleanup):
    import cron.jobs as jobs

    secret = "ghp_" + "a1B2" * 9
    bridge = tasks._call_bridge

    def refuse_drop(req):
        if req["op"] == "drop" and not cleanup:
            raise RuntimeError("bridge gone")
        return bridge(req)

    def full(**kwargs):
        raise OSError(f"No space left on device ({secret})")

    monkeypatch.setattr(tasks, "_call_bridge", refuse_drop)
    monkeypatch.setattr(jobs, "create_job", full)
    result = _make_job_task(tasks, hermes)
    task, = _read_store(hermes)["tasks"].values()
    assert not result["ok"] and "No space left on device" in result["error"], result
    assert secret not in result["error"]
    assert task["id"] in result["error"]
    assert ("cleanup pending" in result["error"]) == (not cleanup)
    assert (task["state"] == "dropped") == cleanup


def test_setup_failure_is_local_and_retryable(tasks, hermes, discord_server, monkeypatch):
    import cron.jobs as jobs
    from tests.plugins.home_server.test_tasks import _SEEDED

    channel = discord_server.state.channels.pop("7001")
    first, second = (_make_job_task(tasks, hermes)["task_id"] for _ in range(2))
    discord_server.state.channels["7001"] = channel
    create = jobs.create_job

    def selective_failure(**kwargs):
        if kwargs["name"] == f"task-{first}":
            raise ValueError("Invalid schedule for build watcher")
        return create(**kwargs)

    with monkeypatch.context() as m:
        m.setattr(jobs, "create_job", selective_failure)
        for _ in range(2):
            tasks._tick_home(hermes)
        records = _read_store(hermes)["tasks"]
        job, = jobs.load_jobs()
        assert records[second]["wake"]["job_id"] == job["id"] and job["enabled"]
        assert {tid for tid, _, _ in _SEEDED} == {r["thread_id"] for r in records.values()}
        assert records[first]["state"] == "broken"
        problem, = _pings(discord_server, records[first])
        assert "Invalid schedule for build watcher" in problem
        assert not _pings(discord_server, records[second])
    tasks._tick_home(hermes)
    records = _read_store(hermes)["tasks"]
    assert records[first]["state"] == "open"
    assert {r["wake"]["job_id"] for r in records.values()} == {j["id"] for j in jobs.load_jobs()}
    assert _pings(discord_server, records[first]) == [problem]


def test_incident_ends_by_its_cause(tasks, hermes, discord_server):
    from cron.executions import create_execution, finish_execution
    from cron.jobs import create_job, mark_job_run, pause_job, resume_job, update_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def run(outcome, error=None):
        execution = create_execution(jid, source="test")
        mark_job_run(jid, True, delivery_error=error)
        finish_execution(execution["id"], success=True, delivery_outcome=outcome)

    seen = []
    for step in (
        lambda: pause_job(jid), lambda: resume_job(jid), lambda: pause_job(jid), lambda: resume_job(jid),
        lambda: run("failed", "404"), lambda: run("suppressed"), lambda: run("delivered"),
        lambda: update_job(jid, {"next_run_at": _past(60)}), lambda: update_job(jid, {"next_run_at": _future()}),
        lambda: run("suppressed"),
    ):
        with use_cron_store(hermes):
            step()
        tasks._tick_home(hermes)
        state = _read_store(hermes)["tasks"][created["task_id"]]["state"]
        seen.append((state, len(_pings(discord_server, created))))
    assert seen == [
        ("broken", 1), ("open", 1), ("broken", 2), ("open", 2),
        ("broken", 3), ("broken", 3), ("open", 3),
        ("broken", 4), ("broken", 4), ("open", 4),
    ]


@pytest.mark.parametrize("after", ["quiet runs", "more runs than the ledger keeps", "a run in progress"])
def test_delivery_counts_however_long_ago(tasks, hermes, discord_server, monkeypatch, after):
    import cron.executions as executions
    from cron.jobs import create_job, mark_job_run, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def run(outcome, error=None):
        execution = executions.create_execution(jid, source="test")
        executions.mark_execution_running(execution["id"])
        mark_job_run(jid, True, delivery_error=error)
        executions.finish_execution(execution["id"], success=True, delivery_outcome=outcome)

    def state():
        tasks._tick_home(hermes)
        return _read_store(hermes)["tasks"][created["task_id"]]["state"]

    if after == "more runs than the ledger keeps":
        monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 5)
    with use_cron_store(hermes):
        run("failed", "404")
        assert state() == "broken"
        run("suppressed")
        assert state() == "broken"
        run("delivered")
        if after == "a run in progress":
            running = executions.create_execution(jid, source="test")
            executions.mark_execution_running(running["id"])
        else:
            for _ in range(60):
                run("suppressed")
        assert state() == "open"


@pytest.mark.parametrize("outcomes", [True, False], ids=["ledger", "older ledger"])
def test_delivery_failure_outlasts_its_runs(tasks, hermes, discord_server, monkeypatch, outcomes):
    """Runs of other jobs push every run of the linked job out of the ledger."""
    import cron.executions as executions
    from cron import scheduler
    from cron.jobs import create_job, get_job, use_cron_store

    said, finish = {}, executions.finish_execution
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 5)
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda job: False)
    monkeypatch.setattr(scheduler, "run_job", lambda job, **kw: (True, "doc", said["answer"], None))
    monkeypatch.setattr(scheduler, "_deliver_result", lambda *args, **kw: said["refusal"])
    if not outcomes:  # as before the ledger kept them
        monkeypatch.setattr(scheduler, "finish_execution",
                            lambda *args, delivery_outcome=None, **kw: finish(*args, **kw))
    with use_cron_store(hermes):
        jid, other = (create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"] for _ in range(2))
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def run(job_id=jid, answer="The build is green", refusal=None):
        said.update(answer=answer, refusal=refusal)
        assert scheduler.run_one_job(get_job(job_id))

    def others():
        for _ in range(executions.MAX_TERMINAL_EXECUTIONS):
            run(other, "[SILENT]")
        assert not executions.list_executions(job_id=jid)

    def fails():
        run(refusal="404")

    def quiet():
        run(answer="[SILENT]")

    seen = []
    for step in (fails, quiet, others, quiet, others, run, others, fails, others, run):
        with use_cron_store(hermes):
            step()
        tasks._tick_home(hermes)
        task = _read_store(hermes)["tasks"][created["task_id"]]
        seen.append((task.get("fault_key"), len(_pings(discord_server, created))))
    failed = "job_delivery_failed"
    after_quiet_runs = [(failed if outcomes else None, 1)] * 4
    assert seen == [
        (failed, 1), *after_quiet_runs, (None, 1), (None, 1), (failed, 2), (failed, 2), (None, 2)]


@pytest.mark.parametrize("earlier", [None, 41], ids=["never ran", "ran before the slot"])
@pytest.mark.parametrize("scheduler, want", [
    ("catches up", [0, 0, 0, 0, 0, 0]),
    ("passes the job over", [0, 1, 1, 1, 1, 1]),
    ("never comes back", [0, 0, 0, 0, 1, 1]),
])
def test_overdue_waits_for_the_scheduler(tasks, hermes, discord_server, monkeypatch, scheduler, want, earlier):
    """The gateway was down over the job's slot. Each check but the first
    follows a pass of the real scheduler loop, if there is one."""
    import threading
    import time

    from cron import scheduler as cron_scheduler
    from cron.jobs import create_job, update_job, use_cron_store
    from cron.scheduler_provider import InProcessCronScheduler

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
        update_job(jid, {"next_run_at": _past(40)})
    if earlier:
        (hermes / "cron" / "ticker_last_success").write_text(str(time.time() - earlier * 60))
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    runs, tick = [], cron_scheduler.tick
    monkeypatch.setattr(cron_scheduler, "_launch_external_cron_worker", lambda job: False)
    monkeypatch.setattr(cron_scheduler, "run_job", lambda job, **kw: runs.append(job["id"]) or (True, "doc", "ok", None))
    monkeypatch.setattr(cron_scheduler, "_deliver_result", lambda *args, **kw: None)

    def one_pass():
        stop = threading.Event()

        def last_tick(**kw):
            stop.set()
            return tick(**dict(kw, sync=True)) if scheduler == "catches up" else 0

        monkeypatch.setattr(cron_scheduler, "tick", last_tick)
        with use_cron_store(hermes):
            InProcessCronScheduler().start(stop, interval=0)

    seen = []
    for check in range(len(want)):
        if check and scheduler != "never comes back":
            one_pass()
        tasks._tick_home(hermes)
        seen.append(len(_pings(discord_server, created)))
    assert seen == want
    task = _read_store(hermes)["tasks"][created["task_id"]]
    assert (task["state"], task.get("fault_key")) == (("broken", "job_overdue") if want[-1] else ("open", None))
    assert runs == ([jid] if scheduler == "catches up" else [])


def test_skipped_start_is_not_a_run(tasks, hermes, discord_server):
    from cron.executions import create_execution, finish_execution, mark_execution_running
    from cron.jobs import claim_job_for_fire, create_job, mark_job_run, use_cron_store
    from cron.scheduler import _process_due_job

    with use_cron_store(hermes):
        job = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")
    jid = job["id"]
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def start():
        run = create_execution(jid, source="test")
        assert claim_job_for_fire(jid) and mark_execution_running(run["id"])
        return run["id"]

    def finish(run, error=None):
        mark_job_run(jid, not error, error)
        finish_execution(run, success=not error, error=error, delivery_outcome="delivered")

    def skip(times=1):
        """The ticker of another process meets the live run's claim."""
        for _ in range(times):
            run = create_execution(jid, source="builtin")
            assert _process_due_job(dict(job, execution_id=run["id"]), None, None, False)

    seen = []

    def check():
        tasks._tick_home(hermes)
        task = _read_store(hermes)["tasks"][created["task_id"]]
        seen.append((task["state"], len(_pings(discord_server, created))))

    with use_cron_store(hermes):
        run = start()
        skip(60)  # more than a page of history
        check()
        finish(run)
        check()
        finish(start(), error="lost build")
        check()
        run = start()
        skip()
        check()  # the failure is still the last word
        finish(run)
        check()
    assert seen == [("open", 0), ("open", 0), ("broken", 1), ("broken", 1), ("open", 1)]
    problem, = _pings(discord_server, created)
    assert "lost build" in problem


@pytest.mark.parametrize("ending", ["failed", "interrupted"])
def test_real_ending_shows_behind_a_skipped_start(tasks, hermes, discord_server, monkeypatch, ending):
    import cron.executions as executions
    from cron.jobs import create_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
        created = _call(tasks, **_create_args(
            task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))
        run = executions.create_execution(jid, source="builtin")
        executions.mark_execution_running(run["id"])
        if ending == "failed":
            executions.finish_execution(run["id"], success=False, error="lost build")
        else:
            with monkeypatch.context() as m:
                m.setattr(executions, "_PROCESS_ID", "the next gateway")
                m.setattr(executions, "_owner_is_live", lambda pid, started: False)
                assert executions.recover_interrupted_executions() == 1
        skipped = executions.create_execution(jid, source="builtin")
        executions.finish_execution(skipped["id"], success=False, error="Fire claim was not acquired")
        tasks._tick_home(hermes)
    problem, = _pings(discord_server, created)
    assert {"failed": "lost build", "interrupted": "interrupted"}[ending] in problem


@pytest.mark.parametrize("recovered", [True, False], ids=["recovered", "not yet recovered"])
@pytest.mark.parametrize("claimed", [True, False], ids=["claimed", "unclaimed"])
def test_start_lost_before_its_run_is_not_a_run(tasks, hermes, discord_server, monkeypatch, claimed, recovered):
    import cron.executions as executions
    from cron.jobs import claim_job_for_fire, create_job, mark_job_run, update_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h", deliver="discord:1:2")["id"]
    created = _call(tasks, **_create_args(
        task_type="waiting", wake={"kind": "existing_job", "job_id": jid}))

    def lose(started, recovered=recovered):
        """The gateway dies with an attempt, and its claim runs out."""
        run = executions.create_execution(jid, source="builtin")
        if claimed:
            assert claim_job_for_fire(jid)
            update_job(jid, {"fire_claim": {"at": _past(1440), "by": "gone:0"}})
        if started:
            executions.mark_execution_running(run["id"])
        monkeypatch.setattr(executions, "_PROCESS_ID", "after " + run["id"])
        monkeypatch.setattr(executions, "_owner_is_live", lambda pid, started: False)
        if recovered:
            assert executions.recover_interrupted_executions()

    def finish(error=None):
        run = executions.create_execution(jid, source="builtin")
        executions.mark_execution_running(run["id"])
        mark_job_run(jid, not error, error)
        executions.finish_execution(run["id"], success=not error, error=error)

    seen = []
    for step in (
        lambda: lose(started=False), lambda: finish("lost build"), lambda: lose(started=False),
        finish, lambda: lose(started=False), lambda: lose(started=True, recovered=True),
        lambda: lose(started=False),
    ):
        with use_cron_store(hermes):
            step()
        tasks._tick_home(hermes)
        task = _read_store(hermes)["tasks"][created["task_id"]]
        seen.append((task.get("fault_key"), len(_pings(discord_server, created))))
    assert seen == [
        (None, 0), ("job_failing", 1), ("job_failing", 1), (None, 1), (None, 1),
        ("job_interrupted", 2), ("job_interrupted", 2),
    ]
