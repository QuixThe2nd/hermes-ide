"""A parked /goal resumes from the idle hook once its barrier lifts, without waiting for another turn."""
import queue
import time
from unittest.mock import patch

import pytest

from hermes_cli import goals
from hermes_cli.cli_loops_mixin import CLILoopsMixin


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    from pathlib import Path
    home = tmp_path / ".hermes"; home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()


class _Cli(CLILoopsMixin):
    def __init__(self, mgr):
        self._pending_input = queue.Queue()
        self._mgr = mgr

    def _get_goal_manager(self):
        return self._mgr


def test_idle_hook_queues_the_continuation_when_a_timed_barrier_has_elapsed(hermes_home):
    mgr = goals.GoalManager(session_id="resume-idle")
    mgr.set("finish the thing")
    mgr.wait_for_seconds(1, reason="cooldown")
    cli = _Cli(mgr)
    with patch("cli._cprint"), patch("cli._DIM", ""), patch("cli._RST", ""):
        cli._maybe_resume_parked_goal()
        assert cli._pending_input.empty()            # still parked
        mgr.state.waiting_until = time.time() - 1
        mgr._save()
        cli._last_goal_barrier_check = 0.0
        cli._maybe_resume_parked_goal()
    assert not cli._pending_input.empty()            # continuation queued
    assert "finish the thing" in cli._pending_input.get()
    assert mgr.state.waiting_until == 0.0            # barrier cleared


def test_idle_hook_never_wakes_an_automatic_goal(hermes_home):
    """A wake-up here would be a forced turn outside the one-per-request allowance."""
    mgr = goals.GoalManager(session_id="resume-automatic")
    mgr.set("finish the thing", origin="automatic")
    mgr.wait_for_seconds(1, reason="cooldown")
    mgr.state.waiting_until = time.time() - 1
    mgr._save()
    cli = _Cli(mgr)
    cli._maybe_resume_parked_goal()
    assert cli._pending_input.empty()


def test_explicit_timer_expiry_restores_live_worker_hold(hermes_home, monkeypatch):
    from tools import async_delegation as ad

    mgr = goals.GoalManager("overlap")
    mgr.set("ship")
    monkeypatch.setattr(ad, "_records", {})
    ad.register_background_delegation(delegation_id="worker", parent_session_id=mgr.session_id)
    cli = _Cli(mgr)
    with patch.object(goals, "judge_goal") as judge:
        mgr.evaluate_after_turn("started")
        deadline = mgr.state.waiting_until
        mgr.wait_for_seconds(1, reason="cooldown")
        with patch.object(time, "time", return_value=mgr.state.waiting_until + 1):
            cli._maybe_resume_parked_goal()
        assert cli._pending_input.empty()
        assert mgr.state.waiting_until == deadline and mgr.state.turns_used == 0
        judge.assert_not_called()


def test_replacement_goal_ignores_live_workers_and_their_results(hermes_home, monkeypatch):
    from tools import async_delegation as ad
    from tools.process_registry_notifications import TimelineNotification

    monkeypatch.setattr(ad, "_records", {})
    mgr = goals.GoalManager("same-session")
    with patch.object(time, "time", return_value=time.time()):
        for worker in ("unowned", "previous"):
            ad.register_background_delegation(delegation_id=worker, parent_session_id=mgr.session_id)
            mgr.set("ship")
    cli = _Cli(mgr)
    cli.conversation_history = [{"role": "assistant", "content": "ready"}]
    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        cli._maybe_continue_goal_after_turn()
        judge.assert_called_once()
        cli._pending_input.get_nowait()
        for worker in ("unowned", "previous"):
            ad.finalize_external_delegation(worker, "error")
            evt = dict(ad._records[worker], type="async_delegation")
            cli._maybe_continue_goal_after_turn(TimelineNotification.for_delegation("result", evt))
        judge.assert_called_once()
        assert cli._pending_input.empty()


@pytest.mark.parametrize("control", ["pause", "wait", "user", "normal"])
def test_cli_result_respects_parent_control_after_rotation(hermes_home, monkeypatch, control):
    from tools import async_delegation as ad
    from tools.process_registry_notifications import TimelineNotification

    monkeypatch.setattr(ad, "_records", {})
    goals.GoalManager("parent").set("ship")
    ad.register_background_delegation(delegation_id="unit", parent_session_id="parent")
    assert goals.migrate_goal_to_session("parent", "child")
    mgr = goals.GoalManager("child")
    cli = _Cli(mgr)
    cli.conversation_history = [{"role": "assistant", "content": "integrated"}]
    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        cli._maybe_continue_goal_after_turn()
        judge.assert_not_called()
        if control == "pause":
            mgr.pause()
        elif control == "wait":
            mgr.wait_for_seconds(60)
        elif control == "user":
            cli._pending_input.put("change direction")
        evt = dict(ad._records["unit"], type="async_delegation", status="cancelled")
        notice = TimelineNotification.for_delegation("result", evt)
        cli._maybe_continue_goal_after_turn(notice)
        if control != "normal":
            judge.assert_not_called()
            if control == "pause":
                mgr.resume()
            elif control == "wait":
                assert mgr.stop_waiting()
            else:
                assert cli._pending_input.get_nowait() == "change direction"
            cli._maybe_continue_goal_after_turn()
        judge.assert_called_once()
        assert "ship" in cli._pending_input.get_nowait()
        cli._maybe_continue_goal_after_turn(notice)
        assert cli._pending_input.empty()
        judge.assert_called_once()


def test_idle_hook_is_a_no_op_for_an_unparked_or_inactive_goal(hermes_home):
    mgr = goals.GoalManager(session_id="resume-noop")
    mgr.set("g")
    cli = _Cli(mgr)
    cli._maybe_resume_parked_goal()
    assert cli._pending_input.empty()
    mgr.clear()
    cli._last_goal_barrier_check = 0.0
    cli._maybe_resume_parked_goal()
    assert cli._pending_input.empty()


@pytest.mark.parametrize("release", ["timeout", "unwait"])
def test_delegation_release_survives_reload(hermes_home, monkeypatch, release):
    from tools import async_delegation as ad

    mgr = goals.GoalManager("stale")
    mgr.set("ship")
    monkeypatch.setattr(ad, "_records", {})
    if release == "timeout":
        monkeypatch.setattr("tools.workstart_bridge._invoke", lambda *args: None)
    ad.register_background_delegation(delegation_id="stuck", parent_session_id=mgr.session_id)
    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        decision = mgr.evaluate_after_turn("started")
        assert not decision["should_continue"] and not decision["message"]
        now = time.time()
        if release == "unwait":
            assert mgr.stop_waiting()
        else:
            now = mgr.state.waiting_until + 1
        with patch.object(goals.time, "time", return_value=now):
            if release == "timeout":
                cli = _Cli(mgr)
                cli._maybe_resume_parked_goal()
                assert "ship" in cli._pending_input.get_nowait()
            for response in ("recovery", "next"):
                restored = goals.GoalManager(mgr.session_id)
                assert restored.evaluate_after_turn(response)["should_continue"]
                assert not restored.is_waiting()
            assert judge.call_count == 2
            assert not judge.call_args.kwargs.get("active_delegations")
        ad.finalize_external_delegation("stuck", "error")
        assert restored.evaluate_after_turn("cleared")["should_continue"]
        ad.register_background_delegation(delegation_id="fresh", parent_session_id=mgr.session_id)
        assert not restored.evaluate_after_turn("new work")["should_continue"]


def test_delegation_hold_does_not_run_gates_or_replace_explicit_wait(hermes_home):
    mgr = goals.GoalManager("explicit")
    state = mgr.set("ship")
    mgr.wait_for_seconds(60, reason="cooldown")
    with patch.object(mgr, "_check_gates", return_value=None) as gates, patch.object(
        goals, "judge_goal", return_value=("done", "ok", False, None, False)
    ) as judge:
        assert "cooldown" in mgr.evaluate_after_turn("busy", active_delegations=2)["message"]
        mgr.stop_waiting()
        for count in (2, 2, 1):
            result = mgr.evaluate_after_turn("busy", active_delegations=count)
            assert not result["message"] and not result["continuation_prompt"]
        assert state.turns_used == state.last_turn_at == 0 and state.last_verdict is None
        gates.assert_not_called()
        judge.assert_not_called()
        mgr.pause()
        assert not mgr.is_waiting() and not mgr.evaluate_after_turn("result")["should_continue"]
        judge.assert_not_called()


def test_idle_tick_cannot_overtake_queued_delegation_result(hermes_home, monkeypatch):
    from tools import async_delegation as ad

    mgr = goals.GoalManager("race")
    mgr.set("ship")
    monkeypatch.setattr(ad, "_records", {})
    ad.register_background_delegation(delegation_id="last", parent_session_id=mgr.session_id)
    cli = _Cli(mgr)
    with patch.object(goals, "judge_goal", return_value=("done", "ok", False, None, False)) as judge:
        mgr.evaluate_after_turn("dispatched")
        for status in ("stalling", "finalizing"):
            ad._records["last"]["status"] = status
            assert not mgr.evaluate_after_turn(status)["should_continue"]
            judge.assert_not_called()
        # Worker finishes after the notification drain, before the idle barrier check.
        ad._records["last"]["status"] = "completed"
        cli._maybe_resume_parked_goal()
        assert cli._pending_input.empty()
        receipt = {"goal_id": mgr.state.goal_id, "delegation_id": "last"}
        assert mgr.evaluate_after_turn("integrated", delegation_events=[receipt])["status"] == "done"
        judge.assert_called_once()
        assert judge.call_args.args[1] == "integrated"


@pytest.mark.parametrize("fallback", [False, True])
def test_idle_wait_expires_from_last_monitor_progress_not_poll_time(hermes_home, monkeypatch, fallback):
    from tools import async_delegation as ad

    if fallback:
        monkeypatch.setattr("tools.workstart_bridge._invoke", lambda *args: None)
    mgr = goals.GoalManager("progress")
    mgr.set("integrate")
    start = time.time()
    child = dict(delegation_id="child", parent_session_id=mgr.session_id, status="running",
                 goal_id=mgr.state.goal_id, _started=True, progress_fn=lambda: (calls, True))
    child["owner_home_key"] = ad._dispatch_home_key()
    monkeypatch.setattr(ad, "_records", {"child": child})
    cli = _Cli(mgr)
    with patch.object(goals, "judge_goal", return_value=("done", "ok", False, None, False)) as judge:
        mgr.evaluate_after_turn("started")
        for calls in range(1, 5):
            with ad._records_lock:
                ad._sweep_stale_locked(start + calls * 600)
        with patch.object(time, "time", return_value=start + 41 * 60) as clock:
            cli._maybe_resume_parked_goal()
            assert cli._pending_input.empty() and mgr.state.turns_used == 0
            judge.assert_not_called()
            clock.return_value = start + 40 * 60 + goals._MAX_BARRIER_WAIT_S
            cli._maybe_resume_parked_goal()
            assert "integrate" in cli._pending_input.get_nowait()
            calls += 1
            with ad._records_lock:
                ad._sweep_stale_locked(clock.return_value)
            assert goals.GoalManager(mgr.session_id).evaluate_after_turn("recovery")["status"] == "done"
            judge.assert_called_once()


def test_count_only_idle_timeout_survives_next_turn(hermes_home):
    mgr = goals.GoalManager("legacy")
    mgr.set("ship")
    mgr.evaluate_after_turn("started", active_delegations=1)
    with patch.object(time, "time", return_value=mgr.state.waiting_until), patch.object(
        goals, "judge_goal", return_value=("done", "ok", False, None, False)
    ):
        assert not mgr.is_waiting()
        restored = goals.GoalManager(mgr.session_id)
        assert restored.evaluate_after_turn("recovery", active_delegations=1)["status"] == "done"
