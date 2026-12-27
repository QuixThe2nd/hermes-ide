"""Checkpoint entries systemd did not answer for, while two gateways overlap.

A gateway that could not learn whether an entry's unit still runs must assume that it does:
neither it nor any other gateway may drop the entry or stop the unit until someone settled it.
"""

from __future__ import annotations

import pytest

from tests.gateway.test_overlap_process_handover import (  # noqa: F401 (host is a fixture)
    _DEAD_PID,
    _HARNESS_UNIT,
    _alive,
    _wait_until,
    host,
)

pytestmark = pytest.mark.platforms("linux")

# Either way only systemd can tell whether the listed unit still runs.
_LISTED_PID = pytest.mark.parametrize("pid", [None, _DEAD_PID], ids=["no-pid", "dead-wrapper"])


@_LISTED_PID
def test_gateways_own_writes_keep_an_entry_it_could_not_settle(host, pid):
    run = host.running_unit("proc_run", pid=pid)
    gateway = host.gateway()
    host.systemctl_down.touch()
    assert gateway.call("recover") == 0

    own = host.spawn(gateway)
    gateway.call("kill", session_id=own["id"])
    gateway.call("write_checkpoint")

    assert host.owners() == {"proc_run": gateway.pid}
    host.systemctl_down.unlink()
    later = host.gateway()
    assert later.call("recover") == 1
    assert [entry["pid"] for entry in host.entries()] == [run.pid]


@_LISTED_PID
def test_closing_gateway_leaves_its_unsettled_entry_to_the_successor(host, pid):
    run = host.running_unit("proc_run", pid=pid)
    job = host.running_process("proc_job")
    old, new = host.gateway(), host.gateway()
    host.systemctl_down.touch()
    assert old.call("recover") == 1
    host.systemctl_down.unlink()
    host.record_successor(new, attached=False)

    old.call("stop")

    assert host.stopped_units() == []
    assert host.listed() == {"proc_run", "proc_job"}
    assert new.call("recover") == 2
    assert _alive(run, job) == [True, True]


@_LISTED_PID
def test_closing_gateway_leaves_a_run_its_successor_claimed_but_could_not_settle(host, pid):
    """The old gateway adopted the run while systemd still answered, so its cleanup could kill it."""
    run = host.running_unit("proc_run", pid=pid)
    old, new = host.gateway(), host.gateway()
    assert old.call("recover") == 1
    host.rewrite_entries(pid=pid, host_start_time=None)
    host.systemctl_down.touch()
    assert new.call("recover") == 0
    host.systemctl_down.unlink()

    old.call("stop")

    assert _alive(run) == [True]
    assert host.stopped_units() == []
    assert host.owners() == {"proc_run": new.pid}


@_LISTED_PID
@pytest.mark.parametrize("successor", ["adopted", "killed", "found-it-ended", "could-not-settle"])
def test_older_gateways_writes_do_not_undo_what_a_successor_did_with_an_unsettled_entry(host, successor, pid):
    run = host.running_unit("proc_run", pid=pid)
    old, new = host.gateway(), host.gateway()
    host.systemctl_down.touch()
    assert old.call("recover") == 0
    if successor != "could-not-settle":
        host.systemctl_down.unlink()
    if successor == "found-it-ended":
        run.kill()
        run.wait(timeout=30)
    assert new.call("recover") == (successor in ("adopted", "killed"))
    if successor == "killed":
        assert new.call("kill", session_id="proc_run") == "killed"
    left_by_successor = host.entries()
    assert host.owners() == ({"proc_run": new.pid} if successor in ("adopted", "could-not-settle") else {})

    old.call("write_checkpoint")
    old.call("kill", session_id=host.spawn(old)["id"])

    assert host.entries() == left_by_successor


def test_run_registered_before_its_pid_is_known_passes_to_the_successor(host):
    run = host.running_unit()
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    session_id = old.call("register_harness", unit=_HARNESS_UNIT, pid=None)
    assert host.owners() == {session_id: old.pid}

    # The old gateway closes while the successor still waits for systemd's answer.
    host.systemctl_hold.touch()
    new.send("recover")
    _wait_until(host.systemctl_log.exists)
    assert host.owners() == {session_id: new.pid}
    old.call("stop")
    host.systemctl_hold.unlink()

    assert new.reply() == 1
    assert _alive(run) == [True]
    assert host.stopped_units() == []
    assert [entry["pid"] for entry in host.entries()] == [run.pid]

    # With no successor of its own, a plain stop still ends the run.
    new.call("stop")
    assert _alive(run) == [False]


def test_run_registered_before_its_pid_is_known_stays_retired_by_the_successor(host):
    host.running_unit()
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    session_id = old.call("register_harness", unit=_HARNESS_UNIT, pid=None)
    assert new.call("recover") == 1
    assert new.call("kill", session_id=session_id) == "killed"

    old.call("write_checkpoint")

    assert host.listed() == set()


def test_unsettled_entries_stay_in_their_own_profiles_checkpoint(host):
    alpha = host.home / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "config.yaml").write_text("{}\n")
    runs = [host.running_unit("proc_launch"),
            host.running_unit("proc_alpha", home=alpha, unit="hermes-harness-overlap-alpha-test.service")]
    old, new = host.gateway(), host.gateway()
    host.systemctl_down.touch()
    assert old.call("start_multiplexer") == []

    old.call("write_checkpoint")
    old.call("write_checkpoint", home=str(alpha))

    assert host.owners() == {"proc_launch": old.pid}
    assert host.owners(alpha) == {"proc_alpha": old.pid}

    host.systemctl_down.unlink()
    host.record_successor(new, attached=False)
    old.call("stop", multiplex=True)
    assert new.call("start_multiplexer") == ["proc_alpha", "proc_launch"]
    assert _alive(*runs) == [True, True]
    assert host.stopped_units() == []
