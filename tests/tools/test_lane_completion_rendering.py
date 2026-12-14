"""Lane completion rendering vocabulary.

A finished lane delegation (``result_kind="lane_receipt"``) must be labelled
as a *lane run* on every surface that renders the completion to the user or
the model — the gateway notification header, the compact UI title, and the
runtime note — never with the generic subagent/mission vocabulary. The
harness behind a lane may be omp or the Claude CLI, so the label keys off
the lane identity, not the harness.

The generic headers for the other result kinds are pinned in
tests/tools/test_async_delegation_delivery_mode.py; this file owns only the
lane vocabulary.
"""

import time

import pytest

from tools.process_registry import format_process_notification


@pytest.mark.parametrize(
    "kind,tool,expected",
    [
        ("lane_receipt", "delegate_backend_dev", "DELEGATION LANE RUN COMPLETE"),
        ("lane_receipt", None, "DELEGATION LANE RUN COMPLETE"),
        (None, "delegate_ui_dev", "DELEGATION LANE RUN COMPLETE"),
    ],
)
def test_lane_completion_header_names_lane_run(kind, tool, expected):
    evt = {
        "type": "async_delegation",
        "delegation_id": "deleg_lane_render1",
        "status": "completed",
        "summary": "the outcome",
        "dispatched_at": time.time(),
        "completed_at": time.time(),
    }
    if kind:
        evt["result_kind"] = kind
    if tool:
        evt["tool"] = tool
    text = format_process_notification(evt)
    assert text is not None
    assert f"[{expected} — deleg_lane_render1]" in text
    assert "the outcome" in text


def test_lane_completion_display_text_names_lane_run():
    """The compact UI title for a lane completion says Lane Run, not
    Subagent Task — the harness may be omp or the Claude CLI."""
    from tools.process_registry_notifications import async_delegation_display_text

    evt = {
        "type": "async_delegation",
        "delegation_id": "deleg_lane_render2",
        "result_kind": "lane_receipt",
        "tool": "delegate_backend_dev",
        "status": "completed",
        "goal": "implement the retry gate",
    }
    assert async_delegation_display_text(evt) == "Lane Run Completed: implement the retry gate"

    # Subagent vocabulary is untouched for non-lane kinds.
    evt["result_kind"] = "subagent_batch"
    assert async_delegation_display_text(evt).startswith("Subagent Task Completed:")


def test_runtime_note_labels_lane_backend():
    """build_delegation_runtime_note labels a live lane delegation by its
    lane name, not as a generic subagent."""
    from tools.delegation_runtime_note import _backend_label

    assert _backend_label(
        {"tool": "delegate_backend_dev", "result_kind": "lane_receipt"}
    ) == "backend_dev lane"
    assert _backend_label({"tool": "", "result_kind": "lane_receipt"}) == "delegation lane"
    # Existing labels unchanged.
    assert _backend_label({"tool": "", "result_kind": "subagent_batch"}) == "native subagent"
