"""Independent reviewer pass for delegation lanes.

A lane that reports success gets its report judged by a second model before
the receipt is issued. The reviewer decides ONLY whether the report shows
task completion; a BLOCKED verdict fails the lane, while a reviewer transport
error never does — the requesting agent can still judge the report itself.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

from hermes_cli.lanereview import build_prompt, parse_slot, parse_verdict

_HARNESS_TOOLS = ["read", "glob", "grep", "bash"]


def _parse_reviewer(raw: Any) -> Optional[Dict[str, str]]:
    """Thin wrapper over the shared twin; None when the value is no reviewer."""
    slot, ok = parse_slot(raw)
    return slot if ok else None


def _parse_verdict(text: str) -> Tuple[str, str]:
    """Thin wrapper over the shared twin."""
    return parse_verdict(text)


def _harness_review(
    slot: Dict[str, str], task: str, report: str, timeout_seconds: int, workdir: str
) -> Dict[str, str]:
    """Run the reviewer as a real agent inside the lane workdir.

    A harness reviewer can read the diff and run tests, so its prose is
    parsed exactly like the model-only path. Any failure here is a reviewer
    transport failure and must never fail the lane.
    """
    model = slot["model"]
    harness = slot["harness"]
    from tools import delegate_lane_tool

    runner = delegate_lane_tool._RUNNERS.get(harness)
    if runner is None:
        return {
            "status": "failed",
            "detail": f"unknown reviewer harness: {harness}",
            "model": model,
        }
    spec = {
        "harness": harness,
        "tools_allowlist": list(_HARNESS_TOOLS),
        "skills": [],
        "soul": "",
    }
    prompt = build_prompt(task, report, True)
    try:
        result = runner(
            spec, prompt, workdir, model, timeout_seconds or 300, {}
        )
        payload = delegate_lane_tool._payload(result)
        text = delegate_lane_tool._report(payload) or str(payload.get("error") or "")
        status, detail = parse_verdict(text)
        return {"status": status, "detail": detail, "model": model}
    except Exception as exc:  # reviewer transport failures must not fail the lane
        return {"status": "failed", "detail": str(exc)[:500], "model": model}


def review_attempt(
    reviewer: Any, task: str, report: str, timeout_seconds: int = 0, workdir: str = ""
) -> Dict[str, str]:
    """Run one reviewer judgment; never raises."""
    slot, ok = parse_slot(reviewer)
    if not ok:
        return {
            "status": "skipped",
            "detail": "no reviewer model configured",
            "model": "",
        }
    if slot.get("harness"):
        return _harness_review(slot, task, report, timeout_seconds, workdir)
    message = build_prompt(task, report, False)
    try:
        from agent.auxiliary_client import call_llm
        from agent.moa_loop import _extract_text, _slot_reasoning_config, _slot_runtime

        try:
            runtime = dict(_slot_runtime(slot))
        except Exception:
            runtime = {"provider": slot["provider"], "model": slot["model"]}
        kwargs: Dict[str, Any] = {
            **runtime,
            "task": "lane_review",
            "messages": [{"role": "user", "content": message}],
            "max_tokens": 512,
            "timeout": float(timeout_seconds) if timeout_seconds else 300.0,
        }
        reasoning_config = _slot_reasoning_config(slot)
        if reasoning_config:
            kwargs["reasoning_config"] = reasoning_config
        status, detail = parse_verdict(_extract_text(call_llm(**kwargs)))
        return {"status": status, "detail": detail, "model": slot["model"]}
    except Exception as exc:  # reviewer transport failures must not fail the lane
        return {"status": "failed", "detail": str(exc)[:500], "model": slot["model"]}


def apply_review(
    spec: Mapping[str, Any], task: str, payload: Dict[str, Any],
    timeout_seconds: int = 0, workdir: str = "",
) -> Dict[str, Any]:
    """Judge a successful lane payload; a BLOCKED verdict flips success off.

    Reviewer transport failures and skipped reviews leave ``success`` alone;
    the review dict is attached to the payload either way. Failed attempts are
    not reviewed at all — they already carry their own verdict.
    """
    if payload.get("success") is not True:
        payload.setdefault("review", {
            "status": "skipped", "detail": "attempt failed; no review", "model": "",
        })
        return payload
    from tools.delegate_lane_tool import _report

    review = review_attempt(
        spec.get("reviewer"), task, _report(payload), timeout_seconds, workdir
    )
    payload = dict(payload)
    payload["review"] = review
    if review["status"] == "blocked":
        payload["success"] = False
        payload["error"] = f"reviewer blocked: {review['detail']}"
        payload["review_blocked"] = True
    return payload
