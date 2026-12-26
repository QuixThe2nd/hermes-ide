"""A detached Claude run that is ended early, by its timeout, /stop or an operator, also after a takeover."""

from __future__ import annotations

import json
import time

import pytest

from tests.gateway.test_overlap_claude_runs import _ended, _result, claude, claude_lane  # noqa: F401 (fixtures)
from tests.gateway.test_overlap_lane_resume import _hand_over
from tests.gateway.test_overlap_process_handover import host  # noqa: F401 (fixture)

pytestmark = pytest.mark.platforms("linux")


def test_timeout_counts_from_the_original_start(claude):
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget", timeout_seconds=60)
    pid = claude.pid("widget")
    claude.started_earlier(delegation, 45)
    taken_over = time.time()
    _hand_over(claude, old, delegation)
    assert not _ended(pid)

    text = claude.only_delivery()["text"]
    assert time.time() - taken_over < 50, "the successor started the timeout over"
    assert "timeout" in text and _ended(pid)
    assert len(claude.launches("widget")) == 1


def test_stop_command_ends_a_run_that_was_taken_over(claude):
    claude.configure(models=["provider/first", "provider/second"])
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget")
    pid = claude.pid("widget")
    new = _hand_over(claude, old, delegation)
    assert new.call("interrupt_chat", chat="123") == 1

    text = claude.only_delivery()["text"]
    assert "interrupted" in text and _ended(pid)
    assert claude.state(delegation)[0] != "completed"
    assert len(claude.launches("widget")) == 1


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_run_somebody_stopped_is_neither_a_success_nor_started_again(claude, taken_over):
    """Even though it had printed its result, and a word that lets the next model have a try."""
    claude.configure(models=["provider/first", "provider/second"])
    gateway = claude.gateway()
    delegation = claude.dispatch(gateway, "Build the widget")
    if taken_over:
        gateway = _hand_over(claude, gateway, delegation)
    log, = (claude.host.home / "claude-runs").glob("*.jsonl")
    with log.open("a") as out:
        out.write(json.dumps({"type": "system", "text": "429 rate limit"}) + "\n" + _result("Half of it.") + "\n")
    claude.stop_unit(delegation)

    text = claude.only_delivery()["text"]
    assert "without recording an exit code" in text and "Half of it." in text
    assert claude.state(delegation) == ("error", "delivered")
    assert len(claude.launches("widget")) == 1
