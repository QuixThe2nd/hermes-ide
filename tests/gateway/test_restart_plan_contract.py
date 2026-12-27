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

import asyncio
import json
import os
import shutil
import subprocess
from contextlib import contextmanager, suppress
from operator import itemgetter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple
from unittest.mock import AsyncMock, patch

import pytest

from gateway.overlap_restart import (
    defer_adapter_until_authoritative,
    failed_connect_is_retryable,
    feed_watchdog_during_successor_boot,
    handover_systemd_overlap_successor,
    hard_exit_action,
    resolve_held_adapter_action,
    settle_held_adapter,
    stopping_notify_on_action,
)
from gateway.restart import (
    planned_restart_exit_code,
    resolve_planned_restart_exit_code,
    restart_transport_plan,
)
from gateway.completion_settlement import hand_over_route, settlement_operation
from gateway.platforms.event import MessageEvent, ProcessingOutcome, settle_finished_event, settle_replay_completion
from gateway.run_shutdown import GatewayShutdownMixin
from gateway.systemd_notify import SystemdWatchdog, handover_main_pid
from tools import async_delegation, async_delegation_restart
from tools.async_delegation_restart import completion_hold_live, may_take_back, retry_pause, unit_blocks_restart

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

def _accepted_result(case):
    """Drive the runtime settlement of an event: which ledger operation does it run?"""
    event, operations = MessageEvent(text=""), []
    event._gateway_replay_completion = completion = lambda outcome: operations.append(settlement_operation(outcome))
    completion.needs_turn = True
    settle = settle_finished_event if case.get("event_ended") else settle_replay_completion
    settle(event, ProcessingOutcome(case["turn"]))
    return {"complete": "delivered", "return": "returned"}[operations[0]]

def _keep_pinging(case):
    """Drive the runtime stop head itself: does it leave the watchdog running?"""
    runner = SimpleNamespace(_systemd_watchdog=AsyncMock())
    with patch("gateway.overlap_restart.stopping_notify_permitted",
               return_value=_stopping_notify(case)):
        asyncio.run(GatewayShutdownMixin._stop_systemd_watchdog(runner))
    return runner._systemd_watchdog is not None

def _held_adapter(case):
    action = resolve_held_adapter_action(
        restart_requested=case["restart_requested"],
        draining=case["draining"], shutting_down=case["shutting_down"],
    )
    return {"action": action, **settle_held_adapter(action, case["connect_state"])._asdict()}

def _adapter_start(case):
    """Drive the runtime's deferral itself, on the state a booting gateway has."""
    runner = SimpleNamespace(
        _overlap_successor_pending=case["claim_pending"], _running=case["running"],
        _launched_as_overlap_successor=case["launched_as_successor"])
    return defer_adapter_until_authoritative(runner, SimpleNamespace(supports_overlap_restart=case["hub_capable"]))

def _failed_connect(case):
    adapter = SimpleNamespace(
        fatal_error_retryable=case["adapter_retryable"],
        fatal_error_code="whatsapp-session_lock" if case["lock_conflict"] else "network")
    return failed_connect_is_retryable(
        SimpleNamespace(_launched_as_overlap_successor=case["after_handover"]), adapter)

@contextmanager
def _unit_notifications(watchdog_seconds, *, delivered=False):
    """What the runtime notifies in a unit with this WatchdogSec (0: no watchdog)."""
    sent = []
    env = {"NOTIFY_SOCKET": "/nonexistent",
           "WATCHDOG_USEC": str(watchdog_seconds * 1e6) if watchdog_seconds else ""}
    with patch.dict(os.environ, env), \
            patch("gateway.systemd_notify.notify", lambda text: sent.append(text) or delivered):
        yield sent

def _mainpid_datagram(case):
    with _unit_notifications(90 if case["watchdog_enabled"] else 0) as sent:
        handover_main_pid(case["successor_pid"])
    return "".join(sent)

def _feed_start(case):
    """Drive the runtime boot hook, then the start of a running gateway."""
    runner = GatewayShutdownMixin()
    vars(runner).update(
        _launched_as_overlap_successor=case["launched_as_successor"], _running=True,
        _systemd_watchdog=None,
        config=SimpleNamespace(systemd_watchdog_seconds=90 if case["watchdog_enabled"] else 0))

    async def boot():
        await feed_watchdog_during_successor_boot(runner)
        if runner._systemd_watchdog is not None:
            return "boot"
        return "running" if runner._start_systemd_watchdog() else "never"

    with _unit_notifications(90):
        return asyncio.run(boot())

def _watchdog_tick(case):
    """Drive the runtime ping loop on a fake clock: one ping, then a wait that ends late."""
    clock, waits = [0.0], []

    async def late_sleep(delay):
        waits.append(delay)
        if len(waits) > 1:
            raise asyncio.CancelledError
        clock[0] += delay + case["lag_seconds"]

    async def ping_loop():
        asyncio.get_running_loop().time = lambda: clock[0]
        watchdog = SystemdWatchdog()
        watchdog.booting = case["booting"]
        with patch("gateway.systemd_notify.asyncio.sleep", late_sleep):
            await watchdog._run()

    with _unit_notifications(case["interval_seconds"]) as sent:
        asyncio.run(ping_loop())
    return {"cadence_seconds": waits[0], "ping": sent.count("WATCHDOG=1") == 2}

def _planned_exit_pass(case):
    """Drive the runtime's planned exit until it returns or waits for another attempt."""
    runner = SimpleNamespace(_overlap_restart_successor_pid=case["successor_pid"],
                             _overlap_successor_systemd_managed=case["systemd_managed"])
    with _unit_notifications(90 if case["watchdog_enabled"] else 0,
                             delivered=case["mainpid_transfer_succeeds"]) as sent, \
            patch("gateway.overlap_restart._overlap_successor_identity_state",
                  return_value=case["successor_identity"]), \
            patch("gateway.overlap_restart.newest_live_other_pid", return_value=None), \
            patch("gateway.overlap_restart.time.sleep", side_effect=InterruptedError), \
            suppress(InterruptedError):
        handover_systemd_overlap_successor(runner, 76)
    return sent

def _hold_trace(case):
    """Play one result's life through the runtime: does it hold a restart after each step?"""
    clock, holds = [0.0], []
    play = {"published": lambda: async_delegation_restart.enqueue_held({"delegation_id": "d"}),
            "accepted": lambda: async_delegation_restart.hold_accepted_completion("d"),
            "returned": lambda: async_delegation.return_completion_delivery("d", "claim"),
            "delivered": lambda: async_delegation.claim_inline_takeover("d"),
            "waiting": lambda: None}
    with patch.dict(async_delegation._records, {"d": {}}), \
            patch.dict(async_delegation_restart._completion_holds, clear=True), \
            patch("tools.process_registry.process_registry.completion_queue"), \
            patch.object(async_delegation_restart, "_hold_clock", lambda: clock[0]):
        for step in case["steps"]:
            clock[0] = step["at"]
            play[step["event"]]()
            holds.append(async_delegation_restart.completion_delivery_hold_count() > 0)
    return holds


class _Op(NamedTuple):
    python: Callable[[dict], Any]    # the runtime's answer to a row
    from_go: Callable[[dict], Any]   # the binary's JSON in the runtime's shape
    expected: Callable[[dict], Any]  # the row's expectation in the runtime's shape


_ACTION = _Op(_hard_exit_action, itemgetter("action"), itemgetter("expect_action"))
_OPS = {
    "decide": _Op(_decide, dict, itemgetter("expect")),
    "exit_code": _Op(_exit_code, lambda go: go["code"] if go["special"] else None,
                     itemgetter("expect_exit_code")),
    "hard_exit": _ACTION,
    "hard_exit_runner": _ACTION,
    "hard_exit_code": _Op(_hard_exit_code, lambda go: go["code"] if go["exited"] else None,
                          lambda case: case["expect_code"] if case["expect_exited"] else None),
    "stopping_notify": _Op(_stopping_notify, itemgetter("notify"), itemgetter("expect_notify")),
    "delegation_block": _Op(lambda case: unit_blocks_restart(case["status"], case["external"], case.get("age_seconds", 0)),
                            itemgetter("blocks"), itemgetter("expect_blocks")),
    "completion_hold": _Op(lambda case: completion_hold_live(case["age_seconds"], case["max_seconds"]),
                           itemgetter("live"), itemgetter("expect_live")),
    "accepted_result": _Op(_accepted_result, itemgetter("settlement"), itemgetter("expect_settlement")),
    "take_back": _Op(lambda case: may_take_back(case["returns"], case["owner_alive"], case.get("claim_age_seconds"),
                                                case["idle_seconds"]), itemgetter("take"), itemgetter("expect_take")),
    "retry_pause": _Op(lambda case: retry_pause(case["refusals"]), itemgetter("pause_seconds"),
                       itemgetter("expect_pause_seconds")),
    "hold_trace": _Op(_hold_trace, itemgetter("holds"), itemgetter("expect_holds")),
    "hand_over": _Op(lambda case: hand_over_route(case["results"], case["rows"]), itemgetter("route"),
                     itemgetter("expect_route")),
    "stopping_ping": _Op(_keep_pinging, itemgetter("keep_pinging"), itemgetter("expect_keep_pinging")),
    "held_adapter": _Op(_held_adapter, dict, itemgetter("expect_held")),
    "adapter_start": _Op(_adapter_start, itemgetter("hold"), itemgetter("expect_hold")),
    "failed_connect": _Op(_failed_connect, itemgetter("retry"), itemgetter("expect_retry")),
    "mainpid_datagram": _Op(_mainpid_datagram, itemgetter("datagram"), itemgetter("expect_datagram")),
    "feed_start": _Op(_feed_start, itemgetter("start"), itemgetter("expect_start")),
    "watchdog_tick": _Op(_watchdog_tick, dict, itemgetter("expect_tick")),
    "planned_exit_pass": _Op(_planned_exit_pass, itemgetter("datagrams"), itemgetter("expect_datagrams")),
}


def _expected(case):
    if case.get("expect_probe_error"):
        return "probe_error"
    return _OPS[case["op"]].expected(case)


@pytest.mark.parametrize("case", _PURE_DECISION_ROWS, ids=lambda c: c["name"])
def test_python_decides_the_shared_table(case):
    assert _OPS[case["op"]].python(case) == _expected(case)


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
    assert _OPS[case["op"]].from_go(answer) == _expected(case)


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
