#!/usr/bin/env python3
"""Delegate dev tasks to the OpenCode CLI (Zen / OpenCode Go free models).

The requested ``model`` is a ``provider/model`` id. Bare ids resolve to the
``opencode-go`` provider, which carries the free models the model allowlist
permits (subq-savant-1.4-free, beam-contributor, iceman-contributor-free)
plus the cheapest deepseek. The default model comes from the free-model
state file the sync script maintains, falling back to the primary free id.

Gating
------
The tool registers only when the opencode binary resolves — ``OPENCODE_BIN``
env override, ``~/.local/bin/opencode``, or ``opencode`` on PATH.

Credentials
-----------
OpenCode reads ``OPENCODE_API_KEY`` from the environment itself (it covers
both the Zen and the OpenCode Go provider on this host). This tool never
places credentials in argv or env additions.

Log format
----------
Stdout (``opencode run --format json``) streams to
``<HERMES_HOME>/opencode-runs/<timestamp>-<pid>.jsonl`` — one JSON event
per line (step_start, text, tool_use, step_finish). The handler joins the
text parts into the final report and sums step_finish costs/tokens.

Receipts
--------
A spawn receipt (same fixed shape as the Claude lanes, plus ``harness``)
lands in ``opencode-runs/receipts/`` so the delegate-log plugin can post
the finished run to Discord exactly like a Claude run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from hermes_constants import get_hermes_home
from tools.agent_cli_runner import (
    _clamp_timeout_seconds as _clamp_timeout_seconds_impl,
    run_agent_cli,
)
from tools.delegate_evidence_gate import apply_evidence_gate
from tools.delegate_tool_config import _cfg

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 0
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 3600
_clamp_timeout_seconds = partial(
    _clamp_timeout_seconds_impl,
    default=DEFAULT_TIMEOUT_SECONDS,
    minimum=MIN_TIMEOUT_SECONDS,
    maximum=MAX_TIMEOUT_SECONDS,
)
STALL_WATCHDOG_SECONDS = 0

RUNS_DIR_NAME = "opencode-runs"
RECEipts_DIR_NAME = "receipts"
HARNESS = "opencode"
DEFAULT_MODEL_FALLBACK = "opencode-go/subq-savant-1.4-free"
STATE_FILE = Path.home() / ".hermes-ide" / "state" / "opencode-free-models.json"
BRIEF_FILENAME = ".hermes-opencode-brief.md"
BRIEF_MAX_CHARS = 4000
_BRIEF_SUFFIX = f" Full brief (must follow): {BRIEF_FILENAME}"
_BRIEF_FALLBACK = "the task described in the brief file is complete"

_RUN_STEM_RE = re.compile(r"\d{8}-\d{6}-\d+")


def opencode_runs_dir(home: Optional[os.PathLike] = None) -> Path:
    root = Path(home) if home is not None else get_hermes_home()
    return root / RUNS_DIR_NAME


def resolve_opencode_binary() -> Optional[str]:
    """OPENCODE_BIN override, ~/.local/bin/opencode, then PATH."""
    try:
        override = os.environ.get("OPENCODE_BIN")
        if override:
            p = Path(override).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        local = Path.home() / ".local" / "bin" / "opencode"
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
        return shutil.which("opencode")
    except Exception:
        return None


def check_opencode_requirements() -> bool:
    try:
        return resolve_opencode_binary() is not None
    except Exception:
        return False


def default_opencode_model() -> str:
    """Primary free model from the sync state file, else the fallback id."""
    try:
        env_model = os.environ.get("OPENCODE_DELEGATE_MODEL", "").strip()
        if env_model:
            return normalize_opencode_model(env_model)
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        primary = str(state.get("primary") or "").strip()
        if primary:
            return normalize_opencode_model(primary)
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_MODEL_FALLBACK


def normalize_opencode_model(model: Optional[str]) -> str:
    """Bare id -> opencode-go/<id>; 'provider/model' passes through."""
    value = str(model or "").strip()
    if not value:
        return default_opencode_model()
    if "/" not in value:
        return "opencode-go/" + value
    return value


# ---------------------------------------------------------------------------
# Receipts (opencode-runs/receipts/<hash>.json)
# ---------------------------------------------------------------------------

def _receipt_path(session_id: str, tool_call_id: str, home=None) -> Path:
    digest = hashlib.sha256(("%s\0%s" % (session_id, tool_call_id)).encode("utf-8")).hexdigest()
    return opencode_runs_dir(home) / RECEipts_DIR_NAME / (digest + ".json")


def write_opencode_receipt(
    session_id: Optional[str],
    tool_call_id: Optional[str],
    log_path: os.PathLike | str,
    workdir: Optional[str] = None,
    model: Optional[str] = None,
) -> Optional[Path]:
    """Persist the spawn correlation receipt; best-effort, never raises."""
    sid = str(session_id or "").strip()
    tcid = str(tool_call_id or "").strip()
    if not sid or len(sid) > 256 or not tcid or len(tcid) > 256:
        return None
    stem = Path(log_path).stem
    if not _RUN_STEM_RE.fullmatch(stem):
        return None
    payload = {
        "schema_version": 1,
        "harness": HARNESS,
        "session_id": sid,
        "tool_call_id": tcid,
        "run_stem": stem,
        "workdir": str(workdir or "")[:512],
        "model": str(model or "")[:128],
        "viewer_url": "",
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    try:
        path = _receipt_path(sid, tcid)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
            os.chmod(path, 0o600)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return path
    except Exception:
        logger.debug("opencode run receipt write failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Log parsing (opencode run --format json)
# ---------------------------------------------------------------------------

def parse_opencode_log(log_text: str) -> Dict[str, Any]:
    """Join text parts; sum step_finish cost/tokens; count steps."""
    texts: List[str] = []
    session_ids: List[str] = []
    total_cost = 0.0
    total_input = 0
    total_output = 0
    num_steps = 0
    finished = False
    for raw_line in (log_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        sid = event.get("sessionID")
        if isinstance(sid, str) and sid and sid not in session_ids:
            session_ids.append(sid)
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        etype = str(event.get("type") or part.get("type") or "")
        if etype == "text":
            text = str(part.get("text") or "")
            if text:
                texts.append(text)
        elif etype in ("step_finish", "step-finish"):
            num_steps += 1
            finished = True
            try:
                total_cost += float(part.get("cost") or 0)
            except (TypeError, ValueError):
                pass
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            for key, acc in (("input", "in"), ("output", "out")):
                try:
                    value = int(tokens.get(key) or 0)
                except (TypeError, ValueError):
                    value = 0
                if acc == "in":
                    total_input += value
                else:
                    total_output += value
    report = "\n".join(t.strip() for t in texts if t.strip()).strip()
    return {
        "result": report,
        "session_id": session_ids[0] if session_ids else None,
        "num_turns": num_steps or None,
        "total_cost_usd": total_cost,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "finished": finished,
    }


def _make_result(*, success: bool, final_report: str = "", error=None, **extra: Any) -> str:
    payload: Dict[str, Any] = {
        "success": success,
        "error": error,
        "final_report": final_report,
        "harness": HARNESS,
        "session_id": None,
        "duration_seconds": 0.0,
        "num_turns": None,
        "cost_usd": None,
        "models_used": [],
        "permission_denials": [],
        "log_path": None,
        "warnings": [],
    }
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _brief_spill(prompt: str, workdir_path: Path) -> Tuple[str, Optional[str]]:
    """Long tasks spill to a brief file; prompt becomes a short pointer."""
    if len(prompt) <= BRIEF_MAX_CHARS:
        return prompt, None
    brief_path = workdir_path / BRIEF_FILENAME
    brief_path.write_text(prompt, encoding="utf-8")
    os.chmod(brief_path, 0o644)
    first_line = prompt.split("\n", 1)[0].strip()
    if len(first_line) + len(_BRIEF_SUFFIX) > BRIEF_MAX_CHARS:
        first_line = _BRIEF_FALLBACK
    return first_line + _BRIEF_SUFFIX, str(brief_path)


def _run_and_stream(cmd, *, workdir, timeout_seconds, log_dir, run_timestamp, on_spawn=None):
    return run_agent_cli(
        cmd,
        workdir=workdir,
        timeout_seconds=timeout_seconds,
        stall_watchdog_seconds=STALL_WATCHDOG_SECONDS,
        log_dir=log_dir,
        run_timestamp=run_timestamp,
        on_spawn=on_spawn,
    )


def delegate_opencode_agent(
    task: str,
    workdir: str,
    model: str | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    allowed_tools: str | None = None,
    permission_mode: str | None = None,
    task_id: str | None = None,
    background: bool = False,
    session_id: str | None = None,
    tool_call_id: str | None = None,
    description: str | None = None,
    **_extra: Any,
) -> str:
    """Delegate one dev task to the OpenCode CLI on a free Zen/Go model.

    ``allowed_tools`` / ``permission_mode`` are accepted for parity with the
    Claude backend and ignored in v1: OpenCode permissions live in the
    OpenCode config (opencode.json permissions), not in run flags.
    Background runs dispatch through the shared async registry.
    """
    del task_id, allowed_tools, permission_mode
    if not task or not str(task).strip():
        return _make_result(success=False, error="task is required for delegate_opencode_agent")
    workdir_path = Path(workdir)
    if not workdir_path.is_absolute():
        return _make_result(success=False, error="workdir must be an absolute path")
    if not workdir_path.is_dir():
        return _make_result(success=False, error=f"workdir does not exist or is not a directory: {workdir}")

    if background:
        from tools.async_delegation import background_delivery_supported
        bg_ok, bg_reason = background_delivery_supported()
        if not bg_ok:
            return _make_result(success=False, error=bg_reason)

    model_name = normalize_opencode_model(model)
    binary = resolve_opencode_binary()
    if not binary:
        return _make_result(
            success=False,
            error=(
                "OpenCode binary not found. Install opencode (npm i -g "
                "opencode-ai@latest, or ~/.local/bin/opencode) or set OPENCODE_BIN."
            ),
        )

    prompt = str(task).strip()
    goal_brief_path: Optional[str] = None
    try:
        prompt, goal_brief_path = _brief_spill(prompt, workdir_path)
    except OSError as exc:
        return _make_result(success=False, error=f"failed to write brief file: {exc}")

    clamped_timeout = _clamp_timeout_seconds(timeout_seconds)
    log_dir = opencode_runs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    run_timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    title = str(description or task).strip().splitlines()[0][:80] if str(task).strip() else "delegate"

    cmd = [
        binary, "run",
        "--format", "json",
        "--model", model_name,
        "--dir", str(workdir_path),
        "--title", title,
        prompt,
    ]

    def _on_spawn(log_path: Path) -> None:
        if session_id and tool_call_id:
            write_opencode_receipt(session_id, tool_call_id, log_path, str(workdir_path), model_name)

    if background:
        return _dispatch_opencode_background(
            cmd, workdir=str(workdir_path), clamped_timeout=clamped_timeout,
            log_dir=log_dir, run_timestamp=run_timestamp,
            goal_brief_path=goal_brief_path, model_name=model_name,
            on_spawn=_on_spawn, task_text=str(task),
        )
    return _run_opencode_agent_sync(
        cmd, workdir=str(workdir_path), clamped_timeout=clamped_timeout,
        log_dir=log_dir, run_timestamp=run_timestamp,
        goal_brief_path=goal_brief_path, on_spawn=_on_spawn,
        model_name=model_name, task_text=str(task),
    )


def _run_opencode_agent_sync(cmd, *, workdir, clamped_timeout, log_dir, run_timestamp,
                             goal_brief_path=None, on_spawn=None, model_name="", task_text="") -> str:
    try:
        watchdog_error, log_path, log_text, duration, returncode = _run_and_stream(
            cmd, workdir=workdir, timeout_seconds=clamped_timeout,
            log_dir=log_dir, run_timestamp=run_timestamp, on_spawn=on_spawn,
        )
    except Exception as exc:
        logger.error("delegate_opencode_agent spawn failed: %s", exc, exc_info=True)
        return _make_result(success=False, error=str(exc), duration_seconds=0.0)

    parsed = parse_opencode_log(log_text)
    base: Dict[str, Any] = {
        "final_report": parsed.get("result") or "",
        "session_id": parsed.get("session_id"),
        "duration_seconds": round(duration, 3),
        "num_turns": parsed.get("num_turns"),
        "cost_usd": parsed.get("total_cost_usd"),
        "input_tokens": parsed.get("input_tokens"),
        "output_tokens": parsed.get("output_tokens"),
        "models_used": [model_name] if model_name else [],
        "log_path": log_path,
        "goal_brief_path": goal_brief_path,
    }
    if watchdog_error:
        return _make_result(success=False, error=watchdog_error, **base)
    if returncode != 0:
        tail = log_text.strip()[-2000:] if log_text.strip() else ""
        error = f"OpenCode exited with code {returncode}" + (f": {tail}" if tail else "")
        return _make_result(success=False, error=error, **base)
    if not parsed.get("finished"):
        return _make_result(
            success=False,
            error="no step_finish event in OpenCode output (run did not finish)",
            **base,
        )
    if not base["final_report"].strip():
        return _make_result(
            success=False,
            error="OpenCode reported success but returned an empty final report",
            **base,
        )
    result_json = _make_result(success=True, **base)
    try:
        payload = json.loads(result_json)
        gated = apply_evidence_gate(payload, task_text=task_text, config=_cfg())
        if gated is not payload:
            return json.dumps(gated, ensure_ascii=False)
    except Exception:
        logger.debug("opencode evidence gate failed", exc_info=True)
    return result_json


def _dispatch_opencode_background(cmd, *, workdir, clamped_timeout, log_dir, run_timestamp,
                                  goal_brief_path, model_name, on_spawn=None, task_text="") -> str:
    from tools.async_delegation import (
        RESULT_KIND_CLI_AGENT,
        _new_delegation_id,
        dispatch_background_delegation,
        record_spawn_log_path,
    )

    delegation_id = _new_delegation_id()
    spawn_hook = on_spawn

    def _spawn_with_log_record(log_path: Path) -> None:
        if spawn_hook is not None:
            spawn_hook(log_path)
        record_spawn_log_path(delegation_id, str(log_path))

    def _runner() -> Dict[str, Any]:
        out = _run_opencode_agent_sync(
            cmd, workdir=workdir, clamped_timeout=clamped_timeout,
            log_dir=log_dir, run_timestamp=run_timestamp,
            goal_brief_path=goal_brief_path, on_spawn=_spawn_with_log_record,
            model_name=model_name, task_text=task_text,
        )
        try:
            payload = json.loads(out)
        except (ValueError, json.JSONDecodeError):
            payload = {"success": False, "error": out[:500]}
        status = "completed" if payload.get("success") else "error"
        if payload.get("error") in ("interrupted", "timeout"):
            status = payload["error"]
        return {
            "status": status,
            "result_kind": RESULT_KIND_CLI_AGENT,
            "summary": (payload.get("final_report") or payload.get("error") or "")[:2000],
            "payload": payload,
        }

    return dispatch_background_delegation(
        delegation_id=delegation_id,
        runner=_runner,
        kind="cli-agent-opencode",
        label=f"opencode:{model_name}",
    )


def _handle_delegate_opencode_agent(args: dict, **kw) -> str:
    """Registry handler: args use task/workdir (goal mapped by the router)."""
    return delegate_opencode_agent(
        task=str(args.get("task") or args.get("goal") or ""),
        workdir=str(args.get("workdir") or ""),
        model=args.get("model"),
        timeout_seconds=int(args.get("timeout_seconds") or 0),
        allowed_tools=args.get("allowed_tools"),
        permission_mode=args.get("permission_mode"),
        background=_coerce_background(args.get("background", False)),
        session_id=kw.get("session_id") or args.get("_session_id"),
        tool_call_id=kw.get("tool_call_id") or args.get("_tool_call_id"),
        description=args.get("description"),
    )


def _coerce_background(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes")
