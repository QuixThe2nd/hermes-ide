"""No count of running or requested delegations refuses, delays or drops one."""

import contextlib
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hermes_cli.backend_retirement import retirement
from tools import async_delegation as ad
from tools import delegate_tool as dt
from tools.process_registry import process_registry

N = 25


@pytest.fixture(autouse=True)
def _clean_state():
    ad._reset_for_tests()
    yield
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _dispatch(runner, **kwargs):
    return ad.dispatch_background_delegation(tool="t", result_kind="lane", goal="g", runner=runner, **kwargs)


def _delegate(monkeypatch, run_child, n, *, background, config=None):
    """delegate_task with ``n`` fake children whose run is ``run_child(task_index)``."""
    def child_entry(task_index, **_kwargs):
        run_child(task_index)
        return {"task_index": task_index, "status": "completed", "summary": "done", "duration_seconds": 0}

    creds = dict.fromkeys(("provider", "base_url", "api_key", "api_mode", "command", "args"), None)
    monkeypatch.setattr(dt, "_load_config", lambda: config or {})
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *_a, **_k: {"model": "m", **creds})
    monkeypatch.setattr(dt, "_build_child_agent", lambda **_k: MagicMock(_delegate_role="leaf", _subagent_id=None))
    monkeypatch.setattr(dt, "_run_single_child", child_entry)
    parent = SimpleNamespace(session_id="s", _delegate_depth=0, _interrupt_requested=False, _active_children=[])
    tasks = [{"goal": f"Check part {i} of the work"} for i in range(n)]
    return json.loads(dt.delegate_task(tasks=tasks, background=background, parent_agent=parent))


@contextlib.contextmanager
def _os_refuses(monkeypatch, refuse):
    """``Thread.start`` fails as it does when the OS has no thread left, for the threads ``refuse`` picks."""
    start = threading.Thread.start

    def limited_start(thread):
        if refuse(thread):
            raise RuntimeError("can't start new thread")
        start(thread)

    with monkeypatch.context() as limited:
        limited.setattr(threading.Thread, "start", limited_start)
        yield


@pytest.mark.parametrize("nested", [False, True], ids=["one_caller", "each_from_inside_a_running_job"])
def test_every_background_job_runs_at_once(nested):
    all_running, handles = threading.Barrier(N + 1), []

    def job(n):
        def run():
            if nested and n + 1 < N:
                handles.append(_dispatch(job(n + 1)))
            all_running.wait(10)
            return {"status": "completed"}
        return run

    for n in range(1 if nested else N):
        handles.append(_dispatch(job(n)))
    with contextlib.suppress(threading.BrokenBarrierError):
        all_running.wait(10)
    assert [h["status"] for h in handles] == ["dispatched"] * N
    assert not all_running.broken


@pytest.mark.parametrize("background, config", [
    (False, {}), (True, {}), (True, {"independent_completions": True})],
    ids=["foreground", "background", "background_one_message_per_task"])
def test_every_task_of_a_batch_runs_at_once(monkeypatch, background, config):
    all_running = threading.Barrier(N)
    result = _delegate(monkeypatch, lambda _i: all_running.wait(10), N, background=background, config=config)
    assert "error" not in result, result["error"]
    results = result.get("results", [])
    while background and len(results) < N:
        results += process_registry.completion_queue.get(timeout=20)["results"]
    assert [r["status"] for r in results] == ["completed"] * N, results[0]


@pytest.mark.parametrize("refused", ["worker", "stall monitor"])
def test_refused_thread_rejects_the_job_and_leaves_nothing_behind(monkeypatch, refused):
    ran = []
    is_refused = lambda t: t.name.startswith("async-delegate") and ("monitor" in t.name) == (refused != "worker")  # noqa: E731
    with _os_refuses(monkeypatch, is_refused):
        handle = _dispatch(lambda: ran.append("refused"), delegation_id="d1", progress_fn=lambda: ((), False))
    assert handle["status"] == "rejected" and "can't start new thread" in handle["error"]
    assert (ad.list_async_delegations(), ad.get_durable_delegation("d1")) == ([], None)
    assert retirement.active_count() == 0

    assert _dispatch(lambda: ran.append("next"), delegation_id="d2")["status"] == "dispatched"
    assert process_registry.completion_queue.get(timeout=10)["delegation_id"] == "d2"
    assert ran == ["next"]


def test_batch_keeps_every_child_when_one_thread_is_refused(monkeypatch):
    started, caller = [], threading.current_thread()

    def second_child(thread):
        started.append(thread)
        return len(started) == 2

    ran_on = {}
    with _os_refuses(monkeypatch, second_child):
        result = _delegate(monkeypatch, lambda i: ran_on.update({i: threading.current_thread()}), 3, background=False)
    assert [r["status"] for r in result["results"]] == ["completed"] * 3
    assert [ran_on[i] is caller for i in range(3)] == [False, True, False]
