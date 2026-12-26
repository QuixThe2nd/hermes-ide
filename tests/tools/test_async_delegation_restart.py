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
    """A clock sample taken outside the records lock (100) can be older than a hold a worker
    registers in that gap (101). The count must not mistake the new hold for an expired one."""
    monkeypatch.setattr(adr, "_hold_clock", lambda: 101.0 if adr._records_lock.locked() else 100.0)
    adr.hold_accepted_completion("d1")
    assert adr.completion_delivery_hold_count() == 1


@pytest.mark.parametrize("settle, args, state, holds", [
    ("release_completion_delivery", ["claim"], "pending", 1),
    ("defer_completion_delivery", ["claim"], "pending", 1),
    ("return_completion_delivery", ["claim"], "pending", 0),
    ("drop_completion_delivery", ["claim"], "dropped", 0),
    ("complete_completion_delivery", ["claim"], "delivered", 0),
    ("mark_completion_delivered", [], "delivered", 0),
    ("claim_inline_takeover", ["completed"], "delivered", 0),
    ("finalize_inline_delivery", ["completed"], "delivered", 0),
])
def test_settling_a_result_frees_the_restart(settle, args, state, holds):
    """The hold ends with this process's part in the delivery. A retry still owes one, until the
    attempt cap drops the row."""
    ad.ensure_durable_delegation(delegation_id="d1", session_key="s", tool="delegate_assistant")
    adr.hold_accepted_completion("d1")
    if args == ["claim"]:
        assert ad.claim_completion_delivery("d1", "claim")
    assert getattr(ad, settle)("d1", *args)
    assert (ad.get_durable_delegation("d1")["delivery_state"], adr.completion_delivery_hold_count()) == (state, holds)
    if settle == "release_completion_delivery":
        while ad.claim_completion_delivery("d1", "claim"):
            assert ad.release_completion_delivery("d1", "claim")
        assert (ad.get_durable_delegation("d1")["delivery_state"], adr.completion_delivery_hold_count()) == ("dropped", 0)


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
