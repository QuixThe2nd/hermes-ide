"""What may pin a gateway restart: live owned delegations and completion holds."""

import contextlib
import sqlite3

import pytest

from hermes_cli import sqlite_util
from tools import async_delegation as ad
from tools import async_delegation_restart as adr


@pytest.fixture(autouse=True)
def _clean_state():
    ad._reset_for_tests()
    yield
    ad._reset_for_tests()


def test_hold_registered_during_clock_sample_is_not_pruned(monkeypatch):
    """The count must not delete a hold stamped later than its clock sample.

    Interleaving forced here (deterministically, no sleeps): the count
    samples its clock at t=100 WITHOUT holding the records lock; a worker
    publishing its completion lands in that gap and registers a hold stamped
    at t=101. The count then inspects the registry and must keep the new,
    unsettled hold — deleting it lets a restart stop() before the delivery
    settles.
    """
    # Stage the hold exactly as the racing worker registers it: the worker's
    # own clock read stamps it at t=101.
    monkeypatch.setattr(adr, "_hold_clock", lambda: 101.0)
    adr._register_completion_hold("deleg_registered_during_sample")

    def count_clock():
        # The buggy ordering samples the clock BEFORE taking the records
        # lock. Answer t=100 for a sample taken outside the lock (the gap in
        # which the worker registered its t=101 hold) and the real, later
        # t=101 for a sample taken under the lock.
        if not adr._records_lock.locked():
            return 100.0
        return 101.0

    monkeypatch.setattr(adr, "_hold_clock", count_clock)

    assert adr.completion_delivery_hold_count() == 1
    # The pin itself must survive the count too — expiry must never delete a
    # hold younger than the sample's own ordering window.
    assert "deleg_registered_during_sample" in adr._completion_holds


@pytest.mark.parametrize("failure", ["ledger_locked", "prune", "executor", "submit"])
def test_failed_dispatch_pins_nothing_and_is_not_lost_work(monkeypatch, failure):
    """A dispatch that fails before its runner starts leaves no live record (it would hold every
    later restart) and no stored row (the next start would report it as lost work), even when the
    ledger is locked and the row cannot be deleted. The original error reaches the caller."""
    open_db, ran = sqlite_util.open_db, []
    monkeypatch.setattr(sqlite_util, "open_db", lambda *a, **kw: open_db(*a, **{**kw, "busy_timeout_ms": 50}))
    kwargs = dict(goal="g", context=None, toolsets=None, role="leaf", model=None, session_key="s")
    ad.recover_abandoned_delegations()  # create state.db before anything locks it
    with contextlib.closing(sqlite3.connect(ad._db_path(), isolation_level=None)) as locker, monkeypatch.context() as broken:
        def fail(*_args, **_kwargs):
            if failure == "submit":
                locker.execute("BEGIN IMMEDIATE")
            raise RuntimeError("original error")

        if failure == "ledger_locked":
            locker.execute("BEGIN IMMEDIATE")
        elif failure == "prune":
            broken.setattr(ad, "_prune_durable_records", fail)
        elif failure == "executor":
            broken.setattr(ad, "_get_executor", fail)
        else:
            broken.setattr(ad._get_executor(1), "_adjust_thread_count", fail)
        try:
            error = ad.dispatch_async_delegation(delegation_id="d1", runner=lambda: ran.append(1), **kwargs)["error"]
        except Exception as exc:
            error = str(exc)
    assert ("locked" if failure == "ledger_locked" else "original error") in error
    assert (adr.owned_active_count(), ad.active_count()) == (0, 0)
    # The next dispatch works, and whatever the failed one queued never runs beside it.
    ok = ad.dispatch_async_delegation(delegation_id="d2", runner=lambda: {"status": "completed"}, **kwargs)
    ad._executor.shutdown(wait=True)
    assert (ok["status"], ran) == ("dispatched", [])
    monkeypatch.setattr("gateway.status._pid_exists", lambda _pid: False)
    assert ad.recover_abandoned_delegations() == 0
    assert ad.get_durable_delegation("d1") is None


def test_failed_mission_registration_can_be_retried(monkeypatch):
    """A mission whose row cannot be stored leaves no phantom running unit that refuses the retry."""
    with monkeypatch.context() as broken:
        broken.setattr(ad, "_persist_dispatch", lambda _record: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            ad.register_background_delegation(delegation_id="m1")
    assert ad.active_count() == 0
    assert ad.register_background_delegation(delegation_id="m1")["status"] == "dispatched"


def test_returned_completion_frees_the_restart_on_a_locked_ledger(monkeypatch):
    """A result whose turn was refused stops holding the restart even when its row cannot be written."""
    open_db = sqlite_util.open_db
    monkeypatch.setattr(sqlite_util, "open_db", lambda *a, **kw: open_db(*a, **{**kw, "busy_timeout_ms": 50}))
    ad.dispatch_async_delegation(delegation_id="d1", runner=lambda: {"status": "completed"},
                                 goal="g", context=None, toolsets=None, role="leaf", model=None, session_key="s")
    ad._executor.shutdown(wait=True)
    assert ad.claim_completion_delivery("d1", "claim") and adr.completion_delivery_hold_count() == 1
    with contextlib.closing(sqlite3.connect(ad._db_path(), isolation_level=None)) as locker:
        locker.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            ad.return_completion_delivery("d1", "claim")
    assert adr.completion_delivery_hold_count() == 0
    assert ad.return_completion_delivery("d1", "claim")
    row = ad.get_durable_delegation("d1")
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
