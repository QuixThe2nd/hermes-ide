"""Regression: a completion hold registered while the restart count samples
its clock must not be pruned.

``completion_delivery_hold_count()`` sampled ``now`` BEFORE taking
``_records_lock``. A worker publishing its completion in that gap registers
a hold stamped LATER than the sampled ``now``; the count then computed a
negative age for the brand-new hold and permanently deleted it — a restart
could stop() before that delivery settled.
"""

import pytest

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
