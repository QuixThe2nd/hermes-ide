"""Four delegation lane tools, thinly routed over existing backends."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from functools import partial
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from tools.delegate_lane_specs import (
    LANE_NAMES, LANE_TOOL_NAMES, RECEIPT_FIELDS,
    canonical_lane_name, lane_harness_reachable, read_soul, resolve_lane_path,
    resolve_runnable_spec,
)
from tools.delegate_tool_config import _cfg
from tools.delegate_tool_omp import is_quota_error, run_omp_lane
from tools.delegation_ownership import ensure_codebase_ownership
from tools.registry import no_cache_check_fn, registry

logger = logging.getLogger(__name__)


def _soul_material(spec: Mapping[str, Any]) -> str:
    """Ownership guidance, lane instructions, and any injected skill files."""
    sections = []
    if spec.get("soul"):
        sections.append("# Lane instructions\n" + read_soul(spec["soul"]).strip())
    for skill_dir in spec.get("skills", []):
        directory = resolve_lane_path(skill_dir)
        skill_file = directory / "SKILL.md"
        if not skill_file.is_file():
            raise FileNotFoundError(f"lane skill file does not exist: {skill_file}")
        if directory.name == "fork-coding-conventions":
            # The canonical conventions are injected below; this compatibility
            # skill may otherwise contribute an older full copy.
            continue
        sections.append(f"# Injected skill: {skill_dir}\n" + skill_file.read_text(encoding="utf-8-sig"))
    return ensure_codebase_ownership("\n\n".join(sections))


def _task_prompt(task: str, context: str) -> str:
    """Task sections only: optional context plus the task brief."""
    sections = []
    if context.strip():
        sections.append("# Additional context\n" + context.strip())
    sections.append("# Task\n" + task.strip())
    return "\n\n".join(sections)


def _prompt(spec: Mapping[str, Any], task: str, context: str, *, with_soul: bool) -> str:
    soul = _soul_material(spec) if with_soul else ""
    sections = [soul] if soul else []
    sections.append(_task_prompt(task, context))
    return "\n\n".join(sections)


def _run_omp(spec, task, workdir, model, timeout_seconds, _context):
    return run_omp_lane(
        spec, task, workdir, model, timeout_seconds=timeout_seconds,
        omp_config=_cfg().get("omp") or {}, startup_evidence=_context.get("_lane_evidence"),
        resume=_context.get("_lane_resume"),
    )


def _run_external(spec, task, workdir, model, timeout_seconds, context):
    if context.get("_lane_resume"):
        from tools.claude_agent_tool import resume_claude_run
        return resume_claude_run(context["_lane_resume"])
    from tools.delegate_tool import _delegate_agent_handler

    args = {
        "backend": spec["harness"], "goal": task, "workdir": workdir,
        "model": model, "timeout_seconds": timeout_seconds,
    }
    if spec["harness"] == "claude" and spec.get("tools_allowlist"):
        args["allowed_tools"] = ",".join(spec["tools_allowlist"])
    if spec["harness"] == "claude":
        soul_file = context.get("_claude_soul_file") if isinstance(context, dict) else None
        if soul_file:
            args["system_prompt_file"] = soul_file
    forwarded = {key: context[key] for key in ("task_id", "session_id", "tool_call_id") if key in context}
    # The lane contract returns the run's receipt inline; pin the foreground
    # delivery mode through the trusted internal channel (model args would be
    # ignored — there is no public `background` parameter).
    forwarded["background"] = False
    evidence = context.get("_lane_evidence")
    if evidence is not None:
        from tools.async_delegation_handover import record_detached_run
        forwarded["record"] = partial(
            record_detached_run, evidence["delegation_id"], **evidence["detached_run"])
    return _delegate_agent_handler(args, **forwarded)


def _run_subagent(spec, task, workdir, model, _timeout_seconds, context):
    from tools.delegate_tool import delegate_agent

    parent = context.get("parent_agent")
    if parent is None:
        from tools.agent_dispatch_context import get_agent_dispatch_context
        parent = get_agent_dispatch_context()
    kwargs = dict(
        goal=task,
        context=f"Run all workspace operations in this existing directory: {workdir}",
        background=False, parent_agent=parent,
        credentials_cfg={**_cfg(), "model": model},
    )
    ephemeral_soul = context.get("_ephemeral_soul")
    if ephemeral_soul:
        kwargs["ephemeral_system_prompt"] = ephemeral_soul
    return delegate_agent(**kwargs)


_RUNNERS = {
    "omp": _run_omp,
    "claude": _run_external,
    "subagent": _run_subagent,
}


def _payload(result: Any) -> Dict[str, Any]:
    if isinstance(result, dict):
        return result
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return {"success": False, "error": str(result)}
    return parsed if isinstance(parsed, dict) else {"success": False, "error": str(parsed)}


def _succeeded(payload: Mapping[str, Any]) -> bool:
    if "success" in payload:
        return payload.get("success") is True
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return False
    return all(isinstance(item, dict) and item.get("status") == "completed" for item in results)


def _report(payload: Mapping[str, Any]) -> str:
    for key in ("final_report", "summary", "result"):
        if isinstance(payload.get(key), str):
            return payload[key]
    results = payload.get("results")
    if isinstance(results, list):
        return "\n\n".join(
            str(item.get("summary") or "") for item in results
            if isinstance(item, dict) and item.get("summary")
        )
    return ""


def _error(payload: Mapping[str, Any]) -> str:
    error = payload.get("error")
    if error:
        return error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
    results = payload.get("results")
    if isinstance(results, list):
        if any(isinstance(item, dict) and item.get("status") == "interrupted" for item in results):
            return "interrupted"
        failures = [
            str(item.get("error") or item.get("failure_reason") or item.get("summary") or "failed")
            for item in results if isinstance(item, dict) and item.get("status") != "completed"
        ]
        if failures:
            return "; ".join(failures)
    return "" if _succeeded(payload) else "lane backend did not report success"


def _one_line(value: Any) -> str:
    return " ".join(str(value or "unknown").split())[:240]


def _quota_failure(payload: Mapping[str, Any]) -> bool:
    if _succeeded(payload) or payload.get("stopped") or _error(payload) == "interrupted":
        return False  # a stopped run stays stopped, whatever its last output mentions
    return payload.get("quota") is True or is_quota_error(payload) or is_quota_error(_error(payload))


def _format_result(spec, payload, model, attempts):
    success = _succeeded(payload)
    error = None if success else _error(payload)
    verdict = "completed" if success else f"failed: {_one_line(error)}"
    reviewer_value = spec.get("reviewer") or "requesting agent"
    review = payload.get("review") if isinstance(payload, dict) else None
    if isinstance(review, dict) and review.get("status") in ("approved", "blocked", "failed"):
        reviewer_value = f"{reviewer_value} (review: {review['status']})"
    values = {
        "lane": spec["name"], "harness": spec["harness"], "model": model,
        "reviewer": reviewer_value, "verdict": verdict,
    }
    receipt = " | ".join(f"{field}: {_one_line(values[field])}" for field in RECEIPT_FIELDS)
    report = (_report(payload) or error or "No report returned").rstrip()
    final_report = f"{report}\n{receipt}"
    receipt_data = {
        field: values[field] for field in spec.get("receipt_fields", RECEIPT_FIELDS)
        if field in values
    }
    if isinstance(review, dict) and review.get("status") in ("blocked", "failed"):
        receipt_data["review_detail"] = review.get("detail", "")
    out = {
        "success": success, "error": error, "final_report": final_report,
        **values, "receipt": receipt, "receipt_data": receipt_data,
        "attempts": attempts, "backend_result": payload,
    }
    if isinstance(review, dict):
        out["review"] = review
    if payload.get("review_blocked"):
        out["review_blocked"] = True
    return json.dumps(out, ensure_ascii=False)


def _configuration_error(name: str, error: Exception) -> str:
    spec = {
        "name": canonical_lane_name(name), "harness": "unknown",
        "reviewer": "requesting agent", "receipt_fields": list(RECEIPT_FIELDS),
    }
    return _format_result(spec, {"success": False, "error": str(error)}, "none", [])


def delegate_lane(
    lane_name: str, task: str, workdir: str, *, context: str = "",
    timeout_seconds: int = 0, description: str = "", **dispatch_context,
) -> str:
    """Execute a lane's ordered model chain, advancing only on quota failures."""
    try:
        spec = resolve_runnable_spec(lane_name, omp_config=_cfg().get("omp") or {})
    except (OSError, ValueError) as exc:
        return _configuration_error(lane_name, exc)
    if not task.strip() or not workdir.strip():
        return _format_result(
            spec, {"success": False, "error": "task and workdir are required"}, "none", []
        )
    if not Path(workdir).is_absolute() or not Path(workdir).is_dir():
        return _format_result(
            spec, {"success": False, "error": "workdir must be an existing absolute directory"},
            "none", [],
        )
    try:
        soul_material = _soul_material(spec)
        if spec["harness"] == "omp":
            prompt = _prompt(spec, task, context, with_soul=True)
        else:
            prompt = _task_prompt(task, context)
    except (OSError, ValueError) as exc:
        return _format_result(spec, {"success": False, "error": str(exc)}, "none", [])
    claude_soul_file = None
    if spec["harness"] == "claude" and soul_material:
        handle, soul_path = tempfile.mkstemp(prefix="hermes-claude-soul-", suffix=".md")
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(soul_material)
        claude_soul_file = soul_path
        dispatch_context = {**dispatch_context, "_claude_soul_file": soul_path}
    if spec["harness"] == "subagent" and soul_material:
        dispatch_context = {**dispatch_context, "_ephemeral_soul": soul_material}
    from tools import async_delegation as _ad

    if _ad.resolve_work_start_background():
        return _dispatch_lane_background(
            spec, task, prompt, workdir, context, timeout_seconds,
            dispatch_context, claude_soul_file, description,
        )
    return _execute_lane_chain(
        spec, task, prompt, workdir, timeout_seconds, dispatch_context,
        claude_soul_file,
    )


def _execute_lane_chain(
    spec: Mapping[str, Any], task: str, prompt: str, workdir: str,
    timeout_seconds: int, dispatch_context: Dict[str, Any],
    claude_soul_file: Optional[str],
) -> str:
    """Run the lane's ordered model chain inline; returns the receipt JSON.

    Owns the claude soul temp-file lifecycle so the same code path is safe
    whether it runs on the caller's thread or on the async-delegation worker.

    ``_lane_resume`` in the context is the detached run a previous gateway recorded: the chain
    goes on with it, at the model it belongs to, and takes over its soul file.
    """
    resume, evidence = dispatch_context.get("_lane_resume"), dispatch_context.get("_lane_evidence")
    attempts = list(resume["attempts"]) if resume else []
    payload: Dict[str, Any] = {"success": False, "error": "no model attempted"}
    selected = "none"
    try:
        for index, model in enumerate(spec["models"]):
            selected = model
            if evidence is not None:
                # What a gateway that replaces this one needs to go on from here.
                evidence["detached_run"] = {
                    "spec": {**spec, "models": list(spec["models"][index:])}, "prompt": prompt, "workdir": workdir,
                    "timeout_seconds": timeout_seconds, "attempts": list(attempts),
                    "claude_soul_file": claude_soul_file}
            if index:
                dispatch_context = {key: value for key, value in dispatch_context.items() if key != "_lane_resume"}
            try:
                payload = _payload(_RUNNERS[spec["harness"]](
                    spec, prompt, workdir, model, timeout_seconds, dispatch_context
                ))
            except Exception as exc:
                payload = {"success": False, "error": str(exc)}
            error = _error(payload)
            attempts.append({
                "model": model, "success": _succeeded(payload),
                "error": error or None, "quota": _quota_failure(payload),
            })
            if not _quota_failure(payload):
                break
    finally:
        if claude_soul_file:
            try:
                os.unlink(claude_soul_file)
            except OSError:
                pass
    if _succeeded(payload):
        # Successful attempts get an independent reviewer pass before the
        # receipt is issued; failures already carry their own verdict.
        from tools.delegate_lane_review import apply_review

        payload = apply_review(spec, task, payload, timeout_seconds=timeout_seconds)
    return _format_result(spec, payload, selected, attempts)


def _lane_dispatch_routing() -> Dict[str, Any]:
    """Capture the owning session's routing identifiers on the CALLER's thread.
    (The daemon worker carries no contextvars, so this must run before detach.)

    Same capture the subagent dispatch performs
    (``tools.delegate_tool_dispatch._dispatch_background``): the session key
    (or the durable agent session id the CLI drains by), the bound UI session
    id, the parent's durable session id, and the detached-result target for a
    stateless api_server channel. Without these the completion can never
    route back — the CLI ownership filter fails closed on an empty
    ``session_key`` and the gateway cannot enrich platform routing.
    """
    from tools.agent_dispatch_context import get_agent_dispatch_context
    from tools.delegate_tool_dispatch import (
        _resolve_async_session_key, _resolve_async_wake_sid,
    )

    parent_agent = get_agent_dispatch_context()
    session_key, origin_ui_session_id = _resolve_async_session_key(parent_agent, "")
    origin_wake_sid = ""
    history_delivery = False
    try:
        from gateway.session_context import session_history_delivery_supported
        from tools.async_delegation import _current_origin_session_id

        origin_wake_sid = _current_origin_session_id()
        history_delivery = session_history_delivery_supported()
    except Exception:
        pass
    origin_session_id = _resolve_async_wake_sid(origin_wake_sid, history_delivery)
    return {
        "session_key": session_key,
        "parent_session_id": str(getattr(parent_agent, "session_id", "") or "") or None,
        "origin_ui_session_id": origin_ui_session_id,
        # None = the wake resolver refused a detached target (single-query /
        # undeclared stateless channel): the caller falls back to inline.
        "origin_session_id": origin_session_id,
    }


def _background_result(receipt_json: str) -> Dict[str, Any]:
    """Shape a lane receipt for the completion rail."""
    receipt = json.loads(receipt_json)
    error = receipt.get("error")
    return {
        "status": "completed" if receipt.get("success") else "interrupted" if error == "interrupted" else "error",
        "summary": receipt.get("final_report") or error or "",
        "error": error,
        "model": receipt.get("model"),
        "lane_receipt": receipt,
    }


def resume_lane(run: Mapping[str, Any], task: str, evidence: Dict[str, Any]) -> Dict[str, Any]:
    """Finish a lane whose detached *run* outlived the gateway that started it (async_delegation_handover)."""
    soul_file = run.get("claude_soul_file")
    return _background_result(_execute_lane_chain(
        run["spec"], task, run["prompt"], run["workdir"], run["timeout_seconds"],
        {"_lane_evidence": evidence, "_lane_resume": run, "_claude_soul_file": soul_file}, soul_file,
    ))


def _dispatch_lane_background(
    spec: Mapping[str, Any], task: str, prompt: str, workdir: str,
    context: str, timeout_seconds: int, dispatch_context: Dict[str, Any],
    claude_soul_file: Optional[str], description: str = "",
) -> str:
    """Detach the lane run on the async-delegation rail.

    The runner result is shaped for the completion rail: ``summary`` carries
    the final report (receipt line included), ``status`` drives the terminal
    event classification, and the full receipt rides along as
    ``lane_receipt``.

    A dispatch rejection (pool exhausted, no slot) fails CLEARLY with no work
    started: an interactive work-start must neither block the turn on an
    inline run nor execute the lane at all — the caller's retry would
    double-run it. (The finite-session inline fallback lives one level up in
    :func:`delegate_lane`, keyed on the session, never on pool pressure.)
    """
    from tools import async_delegation as _ad

    routing = _lane_dispatch_routing()
    if routing["origin_session_id"] is None:
        # The work-start gate already refused these sessions, so this is
        # unreachable in practice; if the gate and the wake resolver ever
        # disagree, the safe side is the finite-session behavior.
        logger.info(
            "delegate_lane %s: no detached result target; running inline",
            spec["name"],
        )
        return _execute_lane_chain(
            spec, task, prompt, workdir, timeout_seconds, dispatch_context,
            claude_soul_file,
        )

    # Known to the lane before it starts, so that it can name its run on the delegation's row.
    delegation_id = _ad._new_delegation_id()
    evidence: Dict[str, Any] = {"delegation_id": delegation_id}

    def _runner() -> Dict[str, Any]:
        background_lane.set(delegation_id)  # in this run's own copy of the context
        return _background_result(_execute_lane_chain(
            spec, task, prompt, workdir, timeout_seconds, dict(dispatch_context, _lane_evidence=evidence),
            claude_soul_file,
        ))

    from tools import workstart_bridge
    from tools.delegate_tool import _get_max_async_children
    from tools.delegate_tool_registry import background_lane, interrupt_lane_children

    dispatch = _ad.dispatch_background_delegation(
        tool=f"delegate_{spec['name']}",
        result_kind=_ad.RESULT_KIND_LANE,
        goal=task,
        description=description,
        runner=_runner,
        interrupt_fn=partial(interrupt_lane_children, delegation_id),
        delegation_id=delegation_id,
        startup_evidence=evidence,
        context=context or None,
        session_key=routing["session_key"],
        parent_session_id=routing["parent_session_id"],
        origin_ui_session_id=routing["origin_ui_session_id"],
        origin_session_id=routing["origin_session_id"],
        max_async_children=_get_max_async_children(),
        note=workstart_bridge.lane_acceptance_note(),
    )
    if dispatch.get("status") == "dispatched":
        return json.dumps(dispatch, ensure_ascii=False)
    logger.info(
        "delegate_lane %s: background dispatch rejected (%s); no work started",
        spec["name"], dispatch.get("error"),
    )
    if claude_soul_file:
        # The runner that would own the temp-file lifecycle never started.
        try:
            os.unlink(claude_soul_file)
        except OSError:
            pass
    # The outcome mapping and its refusal text are owned by
    # internal/workstart.DecideLaneOutcome; a missing helper degrades to the
    # bridge's generic-but-actionable fallback, never to a silent inline run.
    outcome = workstart_bridge.lane_outcome(
        str(dispatch.get("status") or ""), str(dispatch.get("error") or "")
    )
    error_text = (outcome or {}).get("error") or workstart_bridge.lane_rejection_error(
        str(dispatch.get("error") or "")
    )
    return json.dumps({
        "success": False,
        "status": "dispatch_rejected",
        "lane": spec["name"],
        "error": error_text,
    }, ensure_ascii=False)


def _handle_registered_lane(lane_name, args, **kwargs):
    return delegate_lane(
        lane_name, str(args.get("task") or args.get("goal") or ""),
        str(args.get("workdir") or ""), context=str(args.get("context") or ""),
        timeout_seconds=args.get("timeout_seconds", 0),
        description=str(args.get("description") or ""), **kwargs,
    )


def check_lane_requirements(lane_name: str) -> bool:
    """A lane is visible whenever its resolved harness can actually run."""
    return lane_harness_reachable(lane_name, omp_config=_cfg().get("omp") or {})


_DESCRIPTIONS = {
    "ui_dev": (
        "Delegate interface visuals, responsive layout, accessibility, and pixel-polish work. "
        "Runs on the configured harness with the model chain resolved by the LiteLLM gateway from "
        "the lane's fallback order; soul, skills, and an independent reviewer are baked in and the "
        "call returns a receipt with lane|model|reviewer verdict. "
        "Preferred over delegate_agent(backend=...) for this work class."
    ),
    "client_dev": (
        "Delegate frontend state, hooks, interactions, and client-side data-flow work. "
        "Runs on the configured harness with the model chain resolved by the LiteLLM gateway from "
        "the lane's fallback order; soul, skills, and an independent reviewer are baked in and the "
        "call returns a receipt with lane|model|reviewer verdict. "
        "Preferred over delegate_agent(backend=...) for this work class."
    ),
    "backend_dev": (
        "Delegate APIs, data layers, migrations, and backend contract work. "
        "Runs on the configured harness with the model chain resolved by the LiteLLM gateway from "
        "the lane's fallback order; soul, skills, and an independent reviewer are baked in and the "
        "call returns a receipt with lane|model|reviewer verdict. "
        "Preferred over delegate_agent(backend=...) for this work class."
    ),
    "reverse_engineer": (
        "Delegate static-only binary, APK, and protocol analysis with evidence-backed findings. "
        "Runs on the configured harness with the model chain resolved by the LiteLLM gateway from "
        "the lane's fallback order; soul, skills, and an independent reviewer are baked in and the "
        "call returns a receipt with lane|model|reviewer verdict. "
        "Preferred over delegate_agent(backend=...) for this work class."
    ),
}


def _schema(lane_name: str) -> dict:
    return {
        "name": f"delegate_{lane_name}",
        "description": _DESCRIPTIONS[lane_name],
        "parameters": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Self-contained, verifiable task brief."},
                "workdir": {"type": "string", "description": "Existing absolute workspace directory."},
                "context": {"type": "string", "description": "Optional constraints, evidence, and background."},
                "description": {
                    "type": "string",
                    "description": (
                        "One short phrase (max ~80 chars) saying WHAT the agent is doing, "
                        "e.g. 'implementing the retry gate'. Shown to the user as progress. Optional."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer", "default": 0,
                    "description": "Optional per-model-attempt wall-clock limit; 0 means no limit.",
                },
            },
            "required": ["task", "workdir"],
        },
    }


for _lane_name in LANE_NAMES:
    registry.register(
        name=f"delegate_{_lane_name}", toolset="delegation", schema=_schema(_lane_name),
        handler=partial(_handle_registered_lane, _lane_name),
        check_fn=no_cache_check_fn(partial(check_lane_requirements, _lane_name)),
        emoji="🔀", max_result_size_chars=100_000,
    )

__all__ = ["LANE_TOOL_NAMES", "check_lane_requirements", "delegate_lane"]
