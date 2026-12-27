"""Contract tests for tools/workstart_bridge.py — the Python bridge to the
Go workstart decision engine (internal/workstart).

Two arms, both mandatory:

- helper-backed: decisions and owned strings come from the binary;
- absent-helper: the documented degraded postures hold (strict work-start
  gate fails CLOSED to inline, wide explicit gate fails OPEN, strings
  degrade to short generic refusals) and the lane keeps working inline
  end-to-end — a fresh deployment without a Go toolchain must not wedge.
"""

from __future__ import annotations

import json

import pytest

from tools import async_delegation as ad
from tools import workstart_bridge

helper_required = pytest.mark.skipif(
    not workstart_bridge.helper_reachable(),
    reason="Go toolchain unavailable — the decision engine cannot be built",
)

_INTERACTIVE = {"context_available": True, "async_delivery_supported": True}
_FINITE = {"context_available": True, "single_query_session": True}


@pytest.fixture
def no_helper(monkeypatch):
    """Simulate a deployment with no Go toolchain and no cached binary."""
    monkeypatch.setattr(workstart_bridge._HELPER, "get", lambda: None)
    monkeypatch.setattr(workstart_bridge._HELPER, "peek", lambda: None)


# ---------------------------------------------------------------------------
# Helper-backed decisions
# ---------------------------------------------------------------------------

@helper_required
def test_decide_interactive_session_detaches():
    verdict = workstart_bridge.decide(facts=_INTERACTIVE)
    assert verdict["background"] is True
    assert verdict["delivery_supported"] is True


@helper_required
def test_decide_finite_session_stays_inline_with_actionable_reason():
    verdict = workstart_bridge.decide(facts=_FINITE)
    assert verdict["background"] is False
    assert verdict["delivery_supported"] is False
    assert "cannot receive a detached result" in verdict["unsupported_reason"]


@helper_required
def test_decide_context_unavailable_defaults_capable():
    """The import-failure fallback: answer capable, never wedge."""
    verdict = workstart_bridge.decide(facts={"context_available": False})
    assert verdict["background"] is True
    assert verdict["delivery_supported"] is True


@helper_required
def test_decide_explicit_argument_is_never_second_guessed():
    truthy = workstart_bridge.decide(facts=_FINITE, explicit="yes")
    assert truthy["background"] is True
    falsey = workstart_bridge.decide(facts=_INTERACTIVE, explicit=False)
    assert falsey["background"] is False


@helper_required
def test_lane_outcome_note_consistency():
    """The acceptance note the envelope carries is the owned string the
    format surface exposes — one owner, one text."""
    reply = workstart_bridge.lane_outcome("dispatched", "", facts=_INTERACTIVE)
    assert reply["mode"] == "envelope"
    assert reply["work_started"] is True
    assert reply["note"] == workstart_bridge.format_string("acceptance_note")


@helper_required
def test_lane_outcome_rejection_is_actionable():
    reply = workstart_bridge.lane_outcome(
        "rejected", "pool at capacity", facts=_INTERACTIVE
    )
    assert reply["mode"] == "error"
    assert reply["work_started"] is False
    assert "NO WORK WAS STARTED" in reply["error"]
    assert "pool at capacity" in reply["error"]
    assert reply.get("note") in (None, ""), "a rejection must not promise a receipt"


@helper_required
def test_format_string_delegates_to_owner():
    assert "3 running" in workstart_bridge.format_string("capacity_error", running=3)
    text = workstart_bridge.format_string("mission_rejection", reason="cap")
    assert "rolled back" in text and "cap" in text
    batch = workstart_bridge.format_string("batch_capacity_error", running=3)
    assert "3 running" in batch and "units" in batch


@helper_required
def test_acceptance_notes_round_trip_through_owner():
    """Each acceptance-note wrapper returns exactly the owned string."""
    assert workstart_bridge.claude_acceptance_note() == workstart_bridge.format_string(
        "claude_acceptance_note"
    )
    assert workstart_bridge.mission_acceptance_note() == workstart_bridge.format_string(
        "mission_acceptance_note"
    )
    assert workstart_bridge.lane_acceptance_note() == workstart_bridge.format_string(
        "acceptance_note"
    )


@helper_required
@pytest.mark.parametrize("helper", [True, False])
def test_goal_adoption_does_not_depend_on_the_helper(helper, monkeypatch):
    assert workstart_bridge._HELPER.get()
    if not helper:
        monkeypatch.setattr(workstart_bridge, "_invoke", lambda *args: None)
    rows = [
        {"delegation_id": f"{session}/{goal}/{delivery}", "session_id": session, "goal_id": goal, "delivery": delivery}
        for session in ("own", "other", "") for goal in ("", "goal", "previous")
        for delivery in ("pending", "delivered", "inline", "dropped")
    ]
    for goal, settled in (("goal", ["own/goal/inline", "own/goal/dropped"]), ("", [])):
        assert workstart_bridge.goal_adopt(rows, ["own", ""], 100.0, 30.0, goal) == ({"own//pending": 130.0}, settled)


# ---------------------------------------------------------------------------
# Absent-helper degraded postures
# ---------------------------------------------------------------------------

def test_absent_helper_strict_gate_fails_closed(no_helper):
    """Inline fallback preserved: a result always returns within the turn."""
    assert ad._omitted_default_delivery_supported() is False
    assert ad.resolve_background_arg({}) is False


def test_absent_helper_wide_gate_fails_open(no_helper):
    supported, reason = ad.background_delivery_supported()
    assert supported is True
    assert reason == ""


def test_absent_helper_explicit_arg_uses_truthy_fallback(no_helper):
    assert ad.resolve_background_arg({"background": "yes"}) is True
    assert ad.resolve_background_arg({"background": 0}) is False


def test_absent_helper_strings_stay_actionable(no_helper):
    assert "3 running" in workstart_bridge.capacity_error(3)
    assert "NO WORK WAS STARTED" in workstart_bridge.lane_rejection_error("cap")
    assert "cap" in workstart_bridge.lane_rejection_error("cap")
    assert "NO WORK WAS STARTED" in workstart_bridge.claude_rejection_error()
    mission = workstart_bridge.mission_rejection_error("cap")
    assert "nothing is running" in mission and "cap" in mission
    note = workstart_bridge.lane_acceptance_note()
    assert "receipt" in note and "poll" in note
    assert "Claude Code" in workstart_bridge.claude_acceptance_note()
    assert "mission" in workstart_bridge.mission_acceptance_note()
    assert "2 running" in workstart_bridge.batch_capacity_error(2)


def test_absent_helper_lane_runs_inline_end_to_end(no_helper, monkeypatch, tmp_path):
    """Fresh deployment without the engine: the lane falls back to its
    pre-detach inline behavior and still returns the receipt."""
    import tools.delegate_lane_tool as lanes

    spec = {
        "name": "backend_dev",
        "harness": "subagent",
        "models": ["test-model"],
        "soul": None,
        "skills": [],
        "mcp": None,
        "tools_allowlist": [],
        "reviewer": "requesting agent",
    }
    monkeypatch.setattr(
        lanes, "resolve_runnable_spec", lambda name, omp_config=None: dict(spec)
    )
    monkeypatch.setitem(
        lanes._RUNNERS,
        "subagent",
        lambda *a, **kw: {"success": True, "final_report": "lane report: done"},
    )
    monkeypatch.setattr(
        "tools.delegate_lane_review.apply_review",
        lambda spec, task, payload, **kw: payload,
    )
    workdir = tmp_path / "ws"
    workdir.mkdir()

    out = json.loads(lanes.delegate_lane("backend_dev", "fix the gate", str(workdir)))

    assert out["success"] is True
    assert "lane report: done" in json.dumps(out)
