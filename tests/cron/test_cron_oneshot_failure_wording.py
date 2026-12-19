"""The transient failure notice must not promise a next scheduled run for a job
whose schedule is spent: one-shot jobs and finite repeat budgets already consumed
read "will not run again by itself" plus the manual `hermes cron run <id>`
command; recurring jobs keep the "next scheduled time" wording.
"""

from __future__ import annotations

import cron.scheduler as scheduler
from cron.scheduler import _summarize_cron_failure_for_delivery
from cron.scheduler_failure_copy import cron_job_runs_again

_RATE_LIMIT = "HTTP 429: Too Many Requests"


def _job(*, schedule_kind="cron", repeat=None):
    return {
        "name": "belt reminder", "id": "ab12cd34",
        "schedule": {"kind": schedule_kind},
        **({"repeat": repeat} if repeat is not None else {}),
    }


def _no_chain(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {})
    monkeypatch.setattr(scheduler, "get_fallback_chain", lambda cfg: [])


def test_one_shot_notice_never_claims_a_next_run(monkeypatch):
    """The real incident: one-shot, repeat {times: 1, completed: 1} — the notice
    said "It will run again at its next scheduled time", which is false."""
    _no_chain(monkeypatch)
    job = _job(schedule_kind="once", repeat={"times": 1, "completed": 1})
    msg = _summarize_cron_failure_for_delivery(job, _RATE_LIMIT)
    assert "next scheduled time" not in msg
    assert "will not run again by itself" in msg
    assert "`hermes cron run ab12cd34`" in msg


def test_spent_finite_repeat_never_claims_a_next_run(monkeypatch):
    _no_chain(monkeypatch)
    job = _job(repeat={"times": 2, "completed": 2})
    msg = _summarize_cron_failure_for_delivery(job, _RATE_LIMIT)
    assert "next scheduled time" not in msg
    assert "will not run again by itself" in msg
    assert "`hermes cron run ab12cd34`" in msg


def test_recurring_job_keeps_the_next_run_wording(monkeypatch):
    _no_chain(monkeypatch)
    for job in (
        _job(),  # infinite budget
        _job(repeat={"times": 3, "completed": 1}),  # budget left
    ):
        msg = _summarize_cron_failure_for_delivery(job, _RATE_LIMIT)
        assert "next scheduled time" in msg
        assert "will not run again by itself" not in msg
        assert "`hermes cron run ab12cd34`" in msg


def test_cron_job_runs_again_reads_the_booked_state():
    # A one-shot is spent by definition once booked; a finite budget gates on
    # completed >= times; recurring/infinite shapes keep firing.
    assert cron_job_runs_again(_job(schedule_kind="once")) is False
    assert cron_job_runs_again(_job(repeat={"times": 1, "completed": 1})) is False
    assert cron_job_runs_again(_job(repeat={"times": 3, "completed": 1})) is True
    assert cron_job_runs_again(_job()) is True
    # Malformed records (no schedule/repeat at all) keep the recurring claim.
    assert cron_job_runs_again({"id": "x"}) is True
