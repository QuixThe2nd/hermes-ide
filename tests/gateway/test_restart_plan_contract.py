"""Shared-contract parity for the restart-transport decision.

``internal/restartplan`` (Go, canonical contract statement) and
``gateway/restart.py::restart_transport_plan`` (the function the runtime
executes) must decide identically: the transport flags of a restart derive
from live host conditions only — never from which door (user vs update
signal) triggered it. The same table carries the planned-exit rows
(``planned_restart_exit_code``) and the watchdog hard-exit rows
(``gateway/overlap_restart.py::hard_exit_action``): what a hard-exit
backstop on a draining predecessor must do so it can never kill a live
overlap successor's cgroup. The twin is pinned against the RUNNING Go
implementation, not merely the shared table: when a Go toolchain is
available the real ``cmd/restartplan`` binary decides every shared-table
record (testdata/restart_cases.json) and the Python output must match.
Production Python never shells out to the binary.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.overlap_restart import hard_exit_action, stopping_notify_on_action
from gateway.restart import (
    planned_restart_exit_code,
    resolve_planned_restart_exit_code,
    restart_transport_plan,
)

_REPO = Path(__file__).resolve().parents[2]
_TABLE = _REPO / "internal" / "restartplan" / "testdata" / "restart_cases.json"


def _shared_cases():
    return json.loads(_TABLE.read_text(encoding="utf-8"))["cases"]


# The runner-resolved rows (op "hard_exit_runner") need the runner double and
# live status patches; tests/gateway/test_shutdown_watchdog_overlap_exit.py
# drives them through the real resolver (resolve_hard_exit_action).
_PURE_DECISION_ROWS = [c for c in _shared_cases() if c["op"] != "hard_exit_runner"]


def _decide(case) -> dict:
    return restart_transport_plan(
        case["trigger"],
        supervised=case["supervised"], container=case["container"],
    )


def _exit_code(case):
    if case.get("probe_failed"):
        return _exit_code_with_failed_probe(case)
    return planned_restart_exit_code(
        restart_requested=case["restart_requested"],
        via_service=case["via_service"],
        successor_started=case["successor_started"],
        supervised=case["supervised"],
        newer_live_generation=case.get("newer_live_generation", False),
    )

def _exit_code_with_failed_probe(case):
    """Drive the runtime resolver itself with a probe that raises."""
    runner = SimpleNamespace(
        _restart_requested=case["restart_requested"],
        _restart_via_service=case["via_service"],
        _overlap_restart_successor_started=case["successor_started"],
    )
    with patch("gateway.restart.is_gateway_supervisor_process", return_value=case["supervised"]), \
            patch("gateway.overlap_restart.newest_live_other_pid", side_effect=OSError("probe failed")):
        try:
            return resolve_planned_restart_exit_code(runner)
        except OSError:
            return "probe_error"

@pytest.fixture(scope="session")
def go_restartplan(tmp_path_factory) -> str | None:
    """Build cmd/restartplan once per session; None when no Go toolchain."""
    if shutil.which("go") is None:
        return None
    binary = tmp_path_factory.mktemp("restartplan", numbered=True) / "restartplan"
    build = subprocess.run(
        ["go", "build", "-o", str(binary), "./cmd/restartplan"],
        cwd=_REPO / "internal" / "restartplan",
        capture_output=True, text=True, timeout=300,
    )
    if build.returncode != 0:
        pytest.fail(f"go build cmd/restartplan failed:\n{build.stderr}")
    return str(binary)


def _hard_exit_action(case):
    return hard_exit_action(
        case["successor_identity"],
        case.get("newer_live_generation", False),
        systemd_managed=case.get("systemd_managed", False),
        mainpid_handover_done=case.get("mainpid_handover_done", False),
    )

def _hard_exit_code(case):
    """Drive the runtime watchdog mapping; None ↔ the Go twin's exited=false (park)."""
    from gateway.shutdown_watchdog import _planned_hard_exit_code

    return _planned_hard_exit_code(
        lambda: case["action"], case["armed_exit_code"], lambda timeout: True)

def _stopping_notify(case):
    """The stop-notification gate reads the same hard-exit action."""
    return stopping_notify_on_action(_hard_exit_action(case))

def _successor_feed(case):
    """Which boot milestone feeds the unit watchdog (Go twin: ResolveSuccessorFeedStage)."""
    from gateway.overlap_restart import successor_feed_stage

    return successor_feed_stage(
        successor_pending=case["successor_pending"],
        watchdog_enabled=case["watchdog_enabled"],
        authoritative=case["authoritative"],
    )

def _ping_cadence(case):
    """Ping cadence for a WatchdogSec interval (Go twin: PingCadenceSeconds)."""
    from gateway.systemd_notify import watchdog_ping_cadence_seconds

    return watchdog_ping_cadence_seconds(case["interval_seconds"])

def _python_answer(case):
    if case["op"] == "decide":
        return _decide(case)
    if case["op"] == "hard_exit":
        return _hard_exit_action(case)
    if case["op"] == "hard_exit_code":
        return _hard_exit_code(case)
    if case["op"] == "stopping_notify":
        return _stopping_notify(case)
    if case["op"] == "successor_feed":
        return _successor_feed(case)
    if case["op"] == "ping_cadence":
        return _ping_cadence(case)
    return _exit_code(case)

def _expected(case):
    if case.get("expect_probe_error"):
        return "probe_error"
    if case["op"] == "decide":
        return case["expect"]
    if case["op"] in ("hard_exit", "hard_exit_runner"):
        return case["expect_action"]
    if case["op"] == "hard_exit_code":
        return case["expect_code"] if case["expect_exited"] else None
    if case["op"] == "stopping_notify":
        return case["expect_notify"]
    if case["op"] == "successor_feed":
        return case["expect_stage"]
    if case["op"] == "ping_cadence":
        return case["expect_cadence"]
    return case["expect_exit_code"]


@pytest.mark.parametrize("case", _PURE_DECISION_ROWS, ids=lambda c: c["name"])
def test_python_decides_the_shared_table(case):
    assert _python_answer(case) == _expected(case)


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda c: c["name"])
def test_go_binary_decides_the_shared_table(case, go_restartplan):
    if go_restartplan is None:
        pytest.skip("no Go toolchain available")
    run = subprocess.run(
        [go_restartplan],
        input=json.dumps(case),
        capture_output=True, text=True, timeout=30,
    )
    if case.get("expect_probe_error"):
        assert run.returncode == 3, run.stderr
        return
    assert run.returncode == 0, run.stderr
    answer = json.loads(run.stdout)
    if case["op"] in ("hard_exit", "hard_exit_runner"):
        # {"action": "..."} ↔ the Python action string.
        assert answer == {"action": _expected(case)}
    elif case["op"] == "hard_exit_code":
        # {"code": N, "exited": bool} ↔ the Python None-or-int answer.
        want = _expected(case)
        assert answer["exited"] == (want is not None)
        assert (answer["code"] if answer["exited"] else None) == want
    elif case["op"] == "stopping_notify":
        # {"notify": bool} ↔ the Python stop-notification gate.
        assert answer == {"notify": _expected(case)}
    elif case["op"] == "successor_feed":
        # {"stage": ...} ↔ the Python feed-stage decision.
        assert answer == {"stage": _expected(case)}
    elif case["op"] == "ping_cadence":
        # {"cadence": ...} ↔ the Python cadence rule.
        assert answer == {"cadence": _expected(case)}
    elif case["op"] == "exit_code":
        # {"code": N, "special": bool} ↔ the Python None-or-int answer.
        want = _expected(case)
        assert answer["special"] == (want is not None)
        assert (answer["code"] if answer["special"] else None) == want
    else:
        assert answer == _expected(case)


def test_trigger_never_changes_the_transport():
    """The invariant the update path regressed on: same host, same plan."""
    for supervised in (False, True):
        for container in (False, True):
            user = restart_transport_plan(
                "user", supervised=supervised, container=container
            )
            signal = restart_transport_plan(
                "update_signal", supervised=supervised, container=container
            )
            assert user == signal


def test_unknown_trigger_is_a_caller_bug():
    for bad in ("", "pause_for_update", "cron", "USER"):
        with pytest.raises(ValueError, match="unknown restart trigger"):
            restart_transport_plan(bad, supervised=False, container=False)


def test_go_binary_rejects_unknown_trigger(go_restartplan):
    if go_restartplan is None:
        pytest.skip("no Go toolchain available")
    run = subprocess.run(
        [go_restartplan],
        input=json.dumps({"trigger": "pause_for_update",
                          "supervised": False, "container": False}),
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 2
    assert "unknown trigger" in run.stderr
