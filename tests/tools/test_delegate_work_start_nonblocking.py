"""Work-start ``delegate_*`` calls are non-blocking on interactive sessions.

Contract (Dec 2026): there is NO public ``background`` parameter and NO
``delegation.default_background`` override. Delivery mode is derived from the
session alone:

- a session that can receive a late completion (interactive CLI/TUI/gateway)
  ALWAYS returns a handle immediately; exactly one completion re-enters the
  conversation later;
- a finite session with no later result consumer (cron job, one-shot run,
  stateless HTTP endpoint without a declared history consumer) keeps the
  safe fallback: the work runs inline and the result returns in this call.

A model-supplied ``background`` argument (replayed transcripts, stale cached
schemas) is not honored at the model-facing boundary — internal Python
callers keep the explicit kwarg.
"""

from __future__ import annotations

import json
import queue
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tools import async_delegation as ad
from tools.process_registry import process_registry


def _drain() -> list:
    events = []
    while True:
        try:
            events.append(process_registry.completion_queue.get_nowait())
        except queue.Empty:
            return events


@pytest.fixture(autouse=True)
def _clean_rail():
    ad._reset_for_tests()
    _drain()
    yield
    ad._reset_for_tests()
    _drain()


@pytest.fixture
def finite_session():
    """Bind the finite-session marker (cron / one-shot / stateless HTTP)."""
    from gateway import session_context as sc

    token = sc._SESSION_ASYNC_DELIVERY.set(False)
    try:
        yield
    finally:
        sc._SESSION_ASYNC_DELIVERY.reset(token)


def _drain_one(timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return process_registry.completion_queue.get_nowait()
        except queue.Empty:
            time.sleep(0.02)
    return None


# ---------------------------------------------------------------------------
# No public background parameter, no configurable blocking override
# ---------------------------------------------------------------------------

def test_no_delegate_schema_advertises_background():
    from plugins.missions import DELEGATE_ASSISTANT_SCHEMA
    from tools.claude_agent_tool import DELEGATE_CLAUDE_AGENT_SCHEMA
    from tools.delegate_lane_tool import _schema as lane_schema
    from tools.delegate_lane_specs import LANE_NAMES
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA

    schemas = [DELEGATE_TASK_SCHEMA, DELEGATE_CLAUDE_AGENT_SCHEMA, DELEGATE_ASSISTANT_SCHEMA]
    schemas += [lane_schema(name) for name in LANE_NAMES]
    for schema in schemas:
        props = schema["parameters"]["properties"]
        assert "background" not in props, f"{schema['name']} still advertises `background`"


def test_no_configurable_blocking_override():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert "default_background" not in DEFAULT_CONFIG["delegation"], (
        "delegation.default_background is a configurable blocking override; "
        "delivery mode must be derived from the session alone"
    )


def test_omitted_resolution_ignores_config_default_background(monkeypatch):
    """A stale user config carrying default_background=false must NOT restore
    blocking: omitted work-starts detach wherever the session can deliver."""
    monkeypatch.setattr(ad, "_omitted_default_delivery_supported", lambda: True)
    monkeypatch.setattr(
        "tools.delegate_tool._load_config", lambda: {"default_background": False}
    )
    assert ad.resolve_background_arg({}) is True


# ---------------------------------------------------------------------------
# Model-supplied background is not honored at the model-facing boundary
# ---------------------------------------------------------------------------

def test_subagent_handler_ignores_model_background(monkeypatch):
    import tools.delegate_tool as dt

    captured = {}

    def _capture_delegate(**kw):
        captured["kwargs"] = kw
        return "{}"

    monkeypatch.setattr(dt, "delegate_agent", _capture_delegate)
    parent = MagicMock()
    parent._delegate_depth = 0
    out = dt._delegate_agent_handler(
        {"goal": "g", "background": False}, parent_agent=parent
    )
    assert out == "{}"
    assert captured["kwargs"]["background"] is True  # capable test session detaches


def test_claude_handler_ignores_model_background(monkeypatch):
    import tools.claude_agent_tool as mod

    captured = {}

    def _capture_claude(*a, **kw):
        captured["kwargs"] = kw
        return "{}"

    monkeypatch.setattr(mod, "delegate_claude_agent", _capture_claude)
    mod._handle_delegate_claude_agent(
        {"task": "t", "workdir": "/w", "background": False}
    )
    assert captured["kwargs"]["background"] is True


def test_delegate_assistant_ignores_model_background(monkeypatch):
    import plugins.missions as pm

    monkeypatch.setattr(
        pm, "_handle_start", lambda *a, **kw: json.dumps({"ok": True, "mission_id": "m1"})
    )

    registered = {}
    def _capture_registration(mission_id, goal):
        registered["called"] = (mission_id, goal)
        return "{}"

    monkeypatch.setattr(pm, "_register_background_mission", _capture_registration)
    monkeypatch.setattr(
        pm,
        "_wait_for_mission_terminal",
        lambda mission_id: (_ for _ in ()).throw(
            AssertionError("foreground wait must not run on a capable session")
        ),
    )
    out = pm.handle_delegate_assistant(
        {"chat_id": "chat", "goal": "g", "reply_to": "agent:main:x", "background": False}
    )
    assert out == "{}"
    assert registered["called"] == ("m1", "g")


# ---------------------------------------------------------------------------
# Lanes: dispatch returns while the work is unfinished; one completion later
# ---------------------------------------------------------------------------

_LANE_SPEC = {
    "name": "backend_dev",
    "harness": "subagent",
    "models": ["test-model"],
    "soul": None,
    "skills": [],
    "mcp": None,
    "tools_allowlist": [],
    "reviewer": "requesting agent",
    "receipt_fields": ["lane", "harness", "model", "reviewer", "verdict"],
    "goal": False,
}


@pytest.fixture
def lane_harness(monkeypatch, tmp_path):
    """Pin a controllable subagent lane runner. Returns (workdir, control)."""
    import tools.delegate_lane_tool as lanes

    monkeypatch.setattr(lanes, "resolve_runnable_spec", lambda name, omp_config=None: dict(_LANE_SPEC))
    control = {"started": threading.Event(), "release": threading.Event()}

    def _blocking_runner(spec, task, workdir, model, timeout_seconds, context):
        control["started"].set()
        assert control["release"].wait(timeout=15), "test never released the lane runner"
        control["finished"] = True
        return {"success": True, "final_report": "lane report: done"}

    monkeypatch.setitem(lanes._RUNNERS, "subagent", _blocking_runner)
    workdir = tmp_path / "ws"
    workdir.mkdir()
    return workdir, control


def test_lane_dispatch_returns_while_work_unfinished_then_delivers(
    monkeypatch, lane_harness
):
    """The representative proof: the work-start call returns a handle while
    the child is still running, and exactly one completion arrives later."""
    import tools.delegate_lane_tool as lanes

    monkeypatch.setattr(
        "tools.delegate_lane_review.apply_review", lambda spec, task, payload, **kw: payload
    )
    workdir, control = lane_harness

    started_at = time.monotonic()
    out = json.loads(
        lanes.delegate_lane("backend_dev", "implement the retry gate", str(workdir))
    )
    elapsed = time.monotonic() - started_at

    # Returned immediately as a background acceptance envelope…
    assert out["status"] == "dispatched"
    assert out["mode"] == "background"
    assert out["tool"] == "delegate_backend_dev"
    assert out["result_kind"] == "lane_receipt"
    assert out["delegation_id"]
    # …while the lane runner was still blocked (i.e. the child is unfinished).
    assert control["started"].wait(timeout=5), "lane runner never started"
    assert not control.get("finished")
    assert elapsed < 5, "work-start call blocked on the lane run"
    assert process_registry.completion_queue.empty()

    # Finish the work: exactly one completion event carries the receipt.
    control["release"].set()
    evt = _drain_one()
    assert evt is not None, "no completion delivered after the lane finished"
    assert evt["delegation_id"] == out["delegation_id"]
    assert evt["tool"] == "delegate_backend_dev"
    assert evt["result_kind"] == "lane_receipt"
    assert evt["status"] == "completed"
    assert "lane report: done" in (evt.get("summary") or "")
    assert process_registry.completion_queue.empty(), "duplicate completion delivered"


def test_lane_runs_inline_on_finite_session(monkeypatch, lane_harness, finite_session):
    """Safe fallback preserved: no later result consumer -> inline receipt."""
    import tools.delegate_lane_tool as lanes

    monkeypatch.setattr(
        "tools.delegate_lane_review.apply_review", lambda spec, task, payload, **kw: payload
    )
    workdir, control = lane_harness
    control["release"].set()  # inline run must not block on the gate

    out = json.loads(
        lanes.delegate_lane("backend_dev", "implement the retry gate", str(workdir))
    )
    assert out.get("status") != "dispatched"
    assert out["success"] is True
    assert "lane report: done" in out["final_report"]
    assert control.get("finished")
    assert process_registry.completion_queue.empty()


def test_lane_at_capacity_rejected_without_execution(monkeypatch, lane_harness):
    """Interactive dispatch rejection NEVER falls back inline: an interactive
    work-start must not block the turn, and the rejected call must not run
    the lane (no double execution when the caller retries). The error names
    the reason and the action."""
    import tools.delegate_lane_tool as lanes

    monkeypatch.setattr(
        "tools.delegate_lane_review.apply_review", lambda spec, task, payload, **kw: payload
    )
    monkeypatch.setattr(
        ad,
        "dispatch_background_delegation",
        lambda **kw: {"status": "rejected", "error": "pool at capacity"},
    )
    workdir, control = lane_harness
    control["release"].set()  # would let an inline run finish — it must not run

    started_at = time.monotonic()
    out = json.loads(
        lanes.delegate_lane("backend_dev", "implement the retry gate", str(workdir))
    )
    elapsed = time.monotonic() - started_at

    assert out["success"] is False
    assert out["status"] == "dispatch_rejected"
    assert "capacity" in out["error"]
    assert "NO WORK WAS STARTED" in out["error"]
    assert "retry" in out["error"]
    assert not control.get("finished"), "rejected dispatch must not run the lane"
    assert elapsed < 5, "rejection must return immediately, not block inline"
    assert process_registry.completion_queue.empty(), "no completion for work that never ran"


def test_lane_rejection_cleans_up_claude_soul_file(monkeypatch, tmp_path):
    """A rejected dispatch returns before the runner exists, so the claude
    soul temp file written for the dispatch must not leak."""
    import tools.delegate_lane_tool as lanes

    claude_spec = dict(_LANE_SPEC, harness="claude", soul="OWNERSHIP TEXT")
    monkeypatch.setattr(lanes, "resolve_runnable_spec", lambda name, omp_config=None: dict(claude_spec))
    monkeypatch.setattr(
        ad,
        "dispatch_background_delegation",
        lambda **kw: {"status": "rejected", "error": "pool at capacity"},
    )
    workdir = tmp_path / "ws"
    workdir.mkdir()

    before = set(Path(tempfile.gettempdir()).glob("hermes-claude-soul-*"))

    out = json.loads(
        lanes.delegate_lane("backend_dev", "implement the retry gate", str(workdir))
    )

    assert out["success"] is False
    after = set(Path(tempfile.gettempdir()).glob("hermes-claude-soul-*"))
    assert after == before, f"soul temp file leaked: {after - before}"
