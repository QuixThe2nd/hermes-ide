"""Shared-contract parity for delegate_* work-start delivery-mode resolution.

``internal/workstart`` (Go) owns the decisions and the user/model-visible
strings; the Python runtime — ``tools/async_delegation.py``
(``resolve_background_arg`` / ``resolve_work_start_background`` /
``background_delivery_supported`` / the dispatch capacity refusal),
``tools/delegate_lane_tool._dispatch_lane_background``,
``tools/claude_agent_tool._dispatch_claude_background`` and
``plugins/missions._register_background_mission`` — routes every one of them
through ``tools/workstart_bridge`` into the Go engine. Every case in the
shared table (``internal/workstart/testdata/workstart_cases.json``) is
replayed three ways and all transcripts must be identical: through the
production Python call paths, through the bridge surface directly, and
through the Go twin's shared-table replay. The whole file is gated on a
reachable engine (Go toolchain or cached binary) — without one the runtime
runs on its documented degraded postures, not on the table.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools import async_delegation as ad

_REPO = Path(__file__).resolve().parents[2]
_MODULE = _REPO / "internal" / "workstart"
_TABLE = _MODULE / "testdata" / "workstart_cases.json"

_CASES = json.loads(_TABLE.read_text(encoding="utf-8"))["cases"]


@pytest.fixture(autouse=True)
def _require_workstart_engine():
    """The runtime decisions route through the Go engine; without a way to
    build it the table replay is meaningless, not failing."""
    from tools import workstart_bridge

    if not workstart_bridge.helper_reachable():
        pytest.skip("Go toolchain unavailable — the workstart engine cannot be built")


# ---------------------------------------------------------------------------
# Session seams: bind one shared-table Session onto gateway.session_context
# ---------------------------------------------------------------------------

def _bind_session(monkeypatch, session: dict):
    """Make the session-context seams report exactly what the case declares."""
    if not session.get("context_available", True):
        # The Python gates fall back to "capable" when the session context
        # cannot be imported at all.
        monkeypatch.setitem(sys.modules, "gateway.session_context", None)
        return
    import gateway.session_context as sc

    monkeypatch.setattr(
        sc, "async_delivery_supported",
        lambda: bool(session.get("async_delivery_supported")),
    )
    monkeypatch.setattr(
        sc, "session_history_delivery_supported",
        lambda: bool(session.get("session_history_delivery_declared")),
    )
    env = {
        "HERMES_SINGLE_QUERY_SESSION": "1" if session.get("single_query_session") else "",
    }
    monkeypatch.setattr(
        sc, "get_session_env", lambda name, default="": env.get(name, default)
    )
    monkeypatch.setattr(
        ad, "_current_origin_session_id",
        lambda: str(session.get("origin_session_id") or ""),
    )


def _transcript(**fields) -> dict:
    """Build the transcript with the same omitempty shape as the Go twin."""
    return {key: value for key, value in fields.items() if value not in (None, "")}


# ---------------------------------------------------------------------------
# Per-kind replay through the runtime implementation
# ---------------------------------------------------------------------------

def _replay_resolve(monkeypatch, case) -> dict:
    _bind_session(monkeypatch, case.get("session") or {"context_available": False})
    args = {}
    if case.get("has_explicit"):
        args["background"] = case.get("explicit")
    return _transcript(background=ad.resolve_background_arg(args))


def _replay_work_start(monkeypatch, case) -> dict:
    _bind_session(monkeypatch, case.get("session") or {"context_available": False})
    return _transcript(background=ad.resolve_work_start_background())


def _replay_delivery_gate(monkeypatch, case) -> dict:
    _bind_session(monkeypatch, case.get("session") or {"context_available": False})
    supported, reason = ad.background_delivery_supported()
    return _transcript(supported=supported, reason=reason)


def _replay_capacity_message(case) -> dict:
    """The capacity refusal text, taken from a REAL rejected dispatch."""
    dispatch = ad.dispatch_async_delegation(
        goal="probe",
        context=None,
        toolsets=None,
        role="",
        model=None,
        session_key="",
        runner=lambda: {"status": "completed"},
        max_async_children=case["running"],  # full pool: refuses before any work
        tool="delegate_agent",
        result_kind=ad.RESULT_KIND_SUBAGENT,
    )
    assert dispatch["status"] == "rejected", dispatch
    return _transcript(error=dispatch["error"])


def _lane_spec() -> dict:
    return {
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


def _replay_lane_outcome(monkeypatch, tmp_path, case) -> dict:
    """Replay one lane dispatch outcome through delegate_lane for real."""
    import tools.delegate_lane_tool as lanes

    session = case.get("session") or {"context_available": False}
    _bind_session(monkeypatch, session)
    monkeypatch.setattr(
        lanes, "resolve_runnable_spec", lambda name, omp_config=None: _lane_spec()
    )
    monkeypatch.setattr(
        "tools.delegate_lane_review.apply_review",
        lambda spec, task, payload, **kw: payload,
    )
    ran = {"called": False}

    def _runner(spec, task, workdir, model, timeout_seconds, context):
        ran["called"] = True
        return {"success": True, "final_report": "report"}

    monkeypatch.setitem(lanes._RUNNERS, "subagent", _runner)
    dispatch = case.get("dispatch") or {}
    monkeypatch.setattr(
        ad,
        "dispatch_background_delegation",
        lambda **kw: dict(dispatch),
    )
    workdir = tmp_path / "ws"
    workdir.mkdir(exist_ok=True)
    out = json.loads(lanes.delegate_lane("backend_dev", "the task", str(workdir)))

    if out.get("status") == "dispatched":
        return _transcript(mode="envelope", work_started=True)
    if out.get("status") == "dispatch_rejected":
        assert not ran["called"], "rejected dispatch must not run the lane"
        return _transcript(mode="error", work_started=False, error=out["error"])
    # Finite-session fallback: the lane ran inline and returned the receipt.
    assert ran["called"], "finite session must run the lane inline"
    assert out.get("success") is True
    return _transcript(mode="inline", work_started=True)


def _replay_claude_rejection(monkeypatch, tmp_path, case) -> dict:
    import tools.claude_agent_tool as claude

    monkeypatch.setattr(
        ad,
        "dispatch_background_delegation",
        lambda **kw: {"status": "rejected", "error": case.get("reason") or ""},
    )
    out = json.loads(
        claude._dispatch_claude_background(
            ["claude"],
            workdir=str(tmp_path),
            clamped_timeout=0,
            log_dir=tmp_path,
            run_timestamp="t0",
            goal_brief_path=None,
            goal="the task",
            model_name="test-model",
        )
    )
    assert out["success"] is False
    return _transcript(error=out["error"])


def _replay_mission_rejection(monkeypatch, case) -> dict:
    import plugins.missions as pm

    monkeypatch.setattr(pm, "_load_mission", lambda mission_id: {})
    monkeypatch.setattr(pm, "_rollback_mission", lambda mission: None)
    monkeypatch.setattr(
        ad,
        "register_background_delegation",
        lambda **kw: {"status": "rejected", "error": case.get("reason") or ""},
    )
    out = json.loads(pm._register_background_mission("m-contract", "the goal"))
    assert out["ok"] is False and out["error"] == "background_rejected"
    return _transcript(error=out["message"])


def _replay_python(monkeypatch, tmp_path, case) -> dict:
    kind = case["kind"]
    if kind == "resolve":
        return _replay_resolve(monkeypatch, case)
    if kind == "work_start":
        return _replay_work_start(monkeypatch, case)
    if kind == "delivery_gate":
        return _replay_delivery_gate(monkeypatch, case)
    if kind == "capacity_message":
        return _replay_capacity_message(case)
    if kind == "lane_outcome":
        return _replay_lane_outcome(monkeypatch, tmp_path, case)
    if kind == "claude_rejection":
        return _replay_claude_rejection(monkeypatch, tmp_path, case)
    if kind == "mission_rejection":
        return _replay_mission_rejection(monkeypatch, case)
    raise AssertionError(f"unknown case kind: {kind}")


# ---------------------------------------------------------------------------
# Bridge-surface replay (the runtime's own path into the engine)
# ---------------------------------------------------------------------------

def _replay_bridge(case) -> dict:
    """Replay one case through the bridge surface directly — the production
    runtime's path into the decision engine, minus the call-site wrappers."""
    from tools import workstart_bridge

    kind = case["kind"]
    session = case.get("session") or {"context_available": False}
    if kind == "resolve":
        kwargs = {"explicit": case.get("explicit")} if case.get("has_explicit") else {}
        verdict = workstart_bridge.decide(facts=session, **kwargs)
        return _transcript(background=verdict["background"])
    if kind == "work_start":
        verdict = workstart_bridge.decide(facts=session)
        return _transcript(background=verdict["background"])
    if kind == "delivery_gate":
        verdict = workstart_bridge.decide(facts=session)
        return _transcript(
            supported=verdict["delivery_supported"],
            reason=verdict.get("unsupported_reason") or "",
        )
    if kind == "capacity_message":
        return _transcript(
            error=workstart_bridge.format_string(
                "capacity_error", running=case["running"]
            )
        )
    if kind == "lane_outcome":
        dispatch = case.get("dispatch") or {}
        reply = workstart_bridge.lane_outcome(
            str(dispatch.get("status") or ""),
            str(dispatch.get("error") or ""),
            facts=session,
        )
        return _transcript(
            mode=reply["mode"],
            work_started=reply["work_started"],
            error=reply.get("error") or "",
        )
    if kind == "claude_rejection":
        return _transcript(
            error=workstart_bridge.format_string(
                "claude_rejection", reason=case.get("reason") or ""
            )
        )
    if kind == "mission_rejection":
        return _transcript(
            error=workstart_bridge.format_string(
                "mission_rejection", reason=case.get("reason") or ""
            )
        )
    raise AssertionError(f"unknown case kind: {kind}")

# ---------------------------------------------------------------------------
# Go binary replay (when a toolchain is available)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def workstart_binary(tmp_path_factory):
    go = shutil.which("go")
    if go is None:
        return None
    binary = tmp_path_factory.mktemp("workstart-bin") / "workstart"
    build = subprocess.run(
        [go, "build", "-o", str(binary), "./cmd/workstart"],
        cwd=_MODULE, capture_output=True, text=True, timeout=300,
    )
    assert build.returncode == 0, f"go build failed: {build.stderr}"
    return str(binary)


def _replay_go(binary: str, case) -> dict:
    proc = subprocess.run(
        [binary], input=json.dumps(case), capture_output=True, text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"go replay failed: {proc.stderr}"
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# The contract
# ---------------------------------------------------------------------------

def _case_ids():
    return [c["name"] for c in _CASES]


@pytest.mark.parametrize("case", _CASES, ids=_case_ids())
def test_python_matches_shared_table(monkeypatch, tmp_path, case):
    """The Python runtime replays each case to the table's transcript."""
    transcript = _replay_python(monkeypatch, tmp_path, case)
    assert transcript == case["want"]


@pytest.mark.parametrize("case", _CASES, ids=_case_ids())
def test_bridge_matches_shared_table(case):
    """The bridge surface replays the table — owner decisions verbatim."""
    transcript = _replay_bridge(case)
    assert transcript == case["want"]


@pytest.mark.parametrize("case", _CASES, ids=_case_ids())
def test_go_twin_matches_python(monkeypatch, tmp_path, workstart_binary, case):
    """Both implementations produce the SAME transcript for each case."""
    if workstart_binary is None:
        pytest.skip("no Go toolchain available")
    python_transcript = _replay_python(monkeypatch, tmp_path, case)
    go_transcript = _replay_go(workstart_binary, case)
    assert go_transcript == python_transcript == case["want"]
