"""Synchronous OMP subprocess backend for configured delegation lanes.

Each run's workdir is also recorded in the per-home run registry
(``plugins/omp_viewer/runs.py``) the moment its live session is written,
so the omp-viewer web UI discovers runs wherever their workdir lives.
"""

from __future__ import annotations

import json
import logging
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from agent.secret_scope import load_env_file
from tools.delegate_lane_specs import resolve_lane_path, soul_path
from tools.delegate_tool_config import _cfg
from tools.environments.local import build_subprocess_env
from tools.harness_persist import (
    caller_killed_service_cgroup,
    finish_surviving_harness,
    launch_detached_service,
    new_harness_unit,
    recorded_exit_code,
    register_surviving_harness,
    wait_service,
)
from tools.interrupt import is_interrupted

logger = logging.getLogger(__name__)

_QUOTA_STATUSES = {403, 429}
_QUOTA_MARKERS = (
    "429", "rate limit", "rate-limit", "rate_limit", "quota",
    "too many requests", "too_many_requests",
)


def _integer_status(value: Any) -> Optional[int]:
    if isinstance(value, Mapping):
        value = value.get("status", value.get("code"))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def is_quota_error(payload: Any) -> bool:
    """Classify only transport/quota failures as eligible for model fallback."""
    if isinstance(payload, Mapping):
        status = _integer_status(
            payload.get("errorStatus", payload.get("error_status"))
        )
        if status in _QUOTA_STATUSES:
            return True
        text = str(payload.get("error") or payload.get("message") or "")
    else:
        text = str(payload or "")
    lowered = text.lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _event_error(event: Mapping[str, Any]) -> tuple[Optional[str], Optional[int]]:
    error = event.get("error")
    nested = error if isinstance(error, Mapping) else {}
    status = _integer_status(
        event.get("errorStatus", nested.get("errorStatus", nested.get("status")))
    )
    is_error = bool(error) or status is not None or event.get("type") == "error"
    if not is_error:
        return None, None
    if isinstance(error, str):
        message = error
    elif isinstance(nested.get("message"), str):
        message = nested["message"]
    elif isinstance(event.get("message"), str):
        message = event["message"]
    else:
        message = f"OMP error event (status {status})" if status else "OMP error event"
    return message, status


def _message_error(message: Mapping[str, Any]) -> tuple[Optional[str], Optional[int]]:
    """A failed model request; print mode reports it on the assistant message alone."""
    if message.get("stopReason") != "error":
        return None, None
    text = str(message.get("errorMessage") or "OMP model request failed")
    return text, _integer_status(message.get("errorStatus"))


def parse_omp_events(stdout: str) -> Dict[str, Any]:
    """Read OMP JSONL, taking the last ``turn_end`` assistant text and error."""
    final_parts: list[str] = []
    error: Optional[str] = None
    status: Optional[int] = None
    request_error: Optional[str] = None
    request_status: Optional[int] = None
    dropped = False
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        event_error, event_status = _event_error(event)
        if event_error:
            error, status = event_error, event_status
        if event.get("type") != "turn_end":
            continue
        message = event.get("message")
        if not isinstance(message, Mapping):
            continue
        # omp retries failed requests itself, so only the last message's error stands.
        request_error, request_status = _message_error(message)
        dropped = dropped or _mentions(request_error, _DROP_MARKERS)
        content = message.get("content")
        if not isinstance(content, list):
            continue
        texts = [
            str(part.get("text"))
            for part in content
            if isinstance(part, Mapping) and part.get("text") is not None
        ]
        if texts:
            final_parts = texts
    if error is None:
        error, status = request_error, request_status
    result: Dict[str, Any] = {
        "final_report": "".join(final_parts), "error": error, "dropped": dropped,
    }
    if status is not None:
        result["errorStatus"] = status
    result["quota"] = bool(error) and is_quota_error(result)
    return result


_MAX_RESTORES = 2
# A restarting model router refuses connections for 18-30 seconds after dropping
# them; resuming any sooner spends the restores on refused connections.
_ROUTER_RETURN_SECONDS = 45
_NON_RECOVERABLE_MARKERS = (
    "in cooldown",
    "invalid api key",
    "invalid_api_key",
)
_REFUSED_MARKERS = ("connection refused", "econnrefused")
_DROP_MARKERS = (
    "connection closed",
    "timeout on reading data from socket",
    "econnreset",
    "connection reset",
    "socket connection was closed",
    "socket hang up",
    "other side closed",
    "stream ended before message_stop",
)
_STATUS_TOKEN = re.compile(r"(?<!\d)(401|429)(?!\d)")
_LOG_NAME = re.compile(r"^omp\..+\.(\d+)\.log$")
_MISSING_FINAL = "no final assistant text"
_LOG_SIGNALS = _DROP_MARKERS + _REFUSED_MARKERS + _NON_RECOVERABLE_MARKERS + ("429", "401", "error")


def _mentions(error: Any, markers: Iterable[str]) -> bool:
    lowered = str(error or "").lower()
    return any(marker in lowered for marker in markers)


def recoverable_lane_failure(
    error: Any, returncode: Optional[int], session_exists: bool, *, dropped: bool = False,
) -> bool:
    """Interruptions can resume; quota and auth failures cannot.

    A refused connection is a router still restarting when the run ``dropped``
    one before, and a router that is not there when it did not.
    """
    text = "" if error is None else str(error)
    lowered = text.lower()
    if _STATUS_TOKEN.search(lowered) or _mentions(text, _NON_RECOVERABLE_MARKERS):
        return False
    if _mentions(text, _REFUSED_MARKERS):
        return dropped
    if _mentions(text, _DROP_MARKERS):
        return True
    if not session_exists:
        return False
    if returncode is None:
        return True
    return error is None or not text.strip() or _MISSING_FINAL in lowered


# The transcript already holds the task, so a resumed run is only told to go on.
_CONTINUE_PROMPT = (
    "The previous run was interrupted. Continue the task from where it stopped; "
    "do not redo finished work."
)


def build_omp_argv(
    model: str,
    prompt: str,
    *,
    binary: str = "omp",
    soul: Optional[Path] = None,
    tools_allowlist: Optional[Iterable[str]] = None,
    session_dir: Optional[Path] = None,
    restore: Optional[Path] = None,
) -> list[str]:
    """Build the non-interactive argv; credentials never appear in arguments."""
    argv = [
        binary, "-p", "--mode", "json", "--auto-approve", "--model", model,
    ]
    if session_dir is not None:
        argv.extend(["--session-dir", str(session_dir)])
    if restore is not None:
        # omp accepts --restore only in an interactive terminal.
        argv.extend(["--resume", str(restore)])
    if soul is not None:
        argv.extend(["--append-system-prompt", str(soul)])
    tools = [str(tool).strip() for tool in (tools_allowlist or []) if str(tool).strip()]
    if tools:
        argv.extend(["--tools", ",".join(tools)])
    argv.append(prompt if restore is None else _CONTINUE_PROMPT)
    return argv


# --- RPC goal mode ------------------------------------------------------------
#
# Open-ended lanes (reverse engineering) must keep working past one model turn.
# OMP's print mode exits after a single turn and ``--goal`` is interactive-only,
# so the goal path drives ``omp --mode rpc`` over JSONL instead: a temp config
# overlay enables goal continuation for RPC hosts, then one ``goal create``
# command owns the whole run and OMP itself decides when to continue and stop.

_GOAL_OVERLAY_YAML = "goal:\n  enabled: true\n  continuationModes:\n    - rpc\n"
# GoalStatus values from OMP's RPC wire: terminal statuses other than
# ``complete`` mean the goal stopped early and the run failed.
_GOAL_COMPLETED = "complete"
_GOAL_STOPPED = frozenset({"paused", "budget-limited", "dropped"})


def build_omp_goal_argv(
    model: str,
    *,
    binary: str = "omp",
    soul: Optional[Path] = None,
    tools_allowlist: Optional[Iterable[str]] = None,
    config_overlay: Optional[Path] = None,
    session_dir: Optional[Path] = None,
) -> list[str]:
    """Build the RPC goal-mode argv; the objective rides JSONL, not arguments."""
    argv = [binary, "--mode", "rpc", "--no-ui", "--auto-approve", "--model", model]
    if config_overlay is not None:
        argv.extend(["--config", str(config_overlay)])
    if session_dir is not None:
        argv.extend(["--session-dir", str(session_dir)])
    if soul is not None:
        argv.extend(["--append-system-prompt", str(soul)])
    tools = [str(tool).strip() for tool in (tools_allowlist or []) if str(tool).strip()]
    if tools:
        argv.extend(["--tools", ",".join(tools)])
    return argv


def _assistant_text(message: Any) -> str:
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        str(part.get("text"))
        for part in content
        if isinstance(part, Mapping) and part.get("text") is not None
    )


def _goal_status(goal: Any) -> Optional[str]:
    return goal.get("status") if isinstance(goal, Mapping) else None


def run_omp_goal(
    spec: Mapping[str, Any],
    task: str,
    workdir: str,
    model: str,
    *,
    timeout_seconds: int = 0,
    omp_config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one goal-mode attempt: continue until OMP reports the goal terminal.

    Success requires the goal to complete (status ``complete`` or a null goal
    after activation). A stopped goal (paused / budget-limited / dropped), a
    refused create, or process exit before completion all fail, keeping the
    last assistant text as the wrap-up report.
    """
    started = time.monotonic()
    base = {"model": model, "success": False, "final_report": ""}
    directory = Path(workdir)
    if not directory.is_absolute() or not directory.is_dir():
        return {**base, "error": f"workdir must be an existing absolute directory: {workdir}"}
    config = dict(omp_config if omp_config is not None else (_cfg().get("omp") or {}))
    try:
        api_key = _litellm_api_key(config)
        with _soul_file(str(spec.get("soul") or "")) as soul:
            return _run_omp_goal_process(
                spec, task, directory, model, str(config.get("binary") or "omp"),
                soul, api_key, timeout_seconds,
            )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {**base, "error": str(exc), "duration_seconds": round(time.monotonic() - started, 3)}


def _run_omp_goal_process(
    spec, task, directory, model, binary, soul, api_key, timeout_seconds,
) -> Dict[str, Any]:
    started = time.monotonic()
    base = {"model": model, "success": False, "final_report": ""}
    omp_dir = directory / ".omp"
    omp_dir.mkdir(parents=True, exist_ok=True)
    # Temp config overlay: continuation is enabled per-run, never by writing
    # the user's omp config.
    overlay = omp_dir / "goal-overlay.yml"
    overlay.write_text(_GOAL_OVERLAY_YAML, encoding="utf-8")
    session_dir = omp_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    mcp_path = stage_mcp_config(directory, spec.get("mcp"))
    argv = build_omp_goal_argv(
        model, binary=binary, soul=soul,
        tools_allowlist=spec.get("tools_allowlist"),
        config_overlay=overlay, session_dir=session_dir,
    )
    env = build_subprocess_env(extra={"LITELLM_API_KEY": api_key})
    process = subprocess.Popen(
        argv, cwd=str(directory), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    state = {"final_report": "", "error": None, "completed": False, "active": False}
    try:
        # timeout_seconds > 0 bounds the process; 0 means no subprocess timeout.
        deadline = time.monotonic() + int(timeout_seconds) if int(timeout_seconds) > 0 else None
        _goal_session(process, task, deadline, state)
    finally:
        _terminate(process)
    error = state["error"]
    if state["completed"] and not error and not state["final_report"]:
        error = "OMP goal completed without a final assistant text"
    result = {
        **base,
        "success": state["completed"] and not error,
        "final_report": state["final_report"] or "",
        "error": error,
        "duration_seconds": round(time.monotonic() - started, 3),
        "quota": bool(error) and is_quota_error({"error": error}),
    }
    if mcp_path is not None:
        result["mcp_path"] = str(mcp_path)
    return result


def _goal_session(process: subprocess.Popen, task: str, deadline, state: dict) -> None:
    """Speak JSONL with the RPC child until the goal reaches a terminal state.

    Mutates ``state`` (final_report / error / completed / active). One command
    is sent — ``goal create`` with the objective — after the ready frame, and
    no user prompt; the last ``turn_end`` assistant text is kept as the
    wrap-up report whatever the outcome.
    """
    command_id = 1
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    buffer = ""
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                state["error"] = state["error"] or "OMP goal run exceeded timeout_seconds"
                return
            events = selector.select(remaining)
        else:
            events = selector.select()
        if not events:
            continue
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            try:
                ending = f"exited with code {process.wait(timeout=5)}"  # a little after its output closed
            except subprocess.TimeoutExpired:
                ending = "closed its output"
            state["error"] = state["error"] or f"OMP {ending} before the goal completed"
            return
        buffer += chunk.decode("utf-8", errors="replace")
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(frame, dict):
                continue
            if _handle_goal_frame(process, frame, command_id, task, state) is not None:
                return


def _handle_goal_frame(process, frame, command_id, task, state) -> Optional[bool]:
    """Apply one RPC frame; return a truthy sentinel when the drive is over."""
    kind = frame.get("type")
    if kind == "ready":
        _send_goal_create(process, command_id, task)
        return None
    if kind == "turn_end":
        text = _assistant_text(frame.get("message"))
        if text:
            state["final_report"] = text
        return None
    if kind == "response" and frame.get("id") == command_id:
        if frame.get("success") is False:
            message = frame.get("message") or frame.get("error") or "unknown error"
            state["error"] = state["error"] or f"OMP goal create refused: {message}"
            return True
        data = frame.get("data")
        goal = data.get("goal") if isinstance(data, Mapping) else None
        return _apply_goal_status(goal, state)
    if kind == "goal_updated":
        return _apply_goal_status(frame.get("goal"), state)
    frame_error, _status = _event_error(frame)
    if frame_error and not state["error"]:
        # Sticky: the run may still complete, but a failing exit keeps it.
        state["error"] = frame_error
    return None


def _apply_goal_status(goal: Any, state: dict) -> Optional[bool]:
    """Classify one goal sighting; truthy return ends the drive."""
    if goal is None:
        if state["active"]:
            # The goal object goes null once goal mode exits after completion.
            state["completed"] = True
            return True
        return None
    status = _goal_status(goal)
    if status == "active":
        state["active"] = True
        return None
    if status == _GOAL_COMPLETED:
        state["completed"] = True
        return True
    if status in _GOAL_STOPPED:
        state["error"] = state["error"] or f"OMP goal stopped early: {status}"
        return True
    return None


def _send_goal_create(process: subprocess.Popen, command_id: int, objective: str) -> None:
    command = {"id": command_id, "type": "goal", "op": "create", "objective": objective}
    process.stdin.write(json.dumps(command, ensure_ascii=False) + "\n")
    process.stdin.flush()


def _terminate(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def stage_mcp_config(workdir: Path, mcp: Any) -> Optional[Path]:
    """Stage only a declared config-named MCP source into ``.omp/mcp.json``."""
    if not mcp:
        return None
    source_value = mcp.get("source") if isinstance(mcp, Mapping) else mcp
    if not isinstance(source_value, str) or not source_value.strip():
        raise ValueError("lane mcp must be a source file path or {'source': path}")
    source = resolve_lane_path(source_value)
    if not source.is_file():
        raise FileNotFoundError(f"lane MCP source file does not exist: {source}")
    target = workdir / ".omp" / "mcp.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    os.chmod(target, 0o600)
    return target


def _litellm_api_key(omp_config: Mapping[str, Any]) -> str:
    configured = omp_config.get("secrets_file")
    if not configured:
        raise ValueError(
            "delegation.omp.secrets_file must name a dotenv file containing LITELLM_API_KEY"
        )
    path = resolve_lane_path(str(configured))
    key = load_env_file(path).get("LITELLM_API_KEY", "").strip()
    if not key:
        raise ValueError(f"LITELLM_API_KEY is missing or empty in {path}")
    return key


@contextmanager
def _soul_file(soul: str):
    path = soul_path(soul)
    if path is not None or not soul:
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="hermes-omp-soul-") as temp_dir:
        literal = Path(temp_dir) / "soul.md"
        literal.write_text(soul, encoding="utf-8")
        yield literal



class _Completed:
    stopped = False  # the whole unit was ended from outside, before the run's exit code was recorded
    interrupted = False  # it was ended because this delegation was told to stop
    ended_at: Optional[float] = None  # wall clock time of that exit code

    def __init__(self, returncode, stdout: str, stderr: str, pid: Optional[int] = None, pids=()) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.pid = pid
        self.pids = tuple(pids)


class _PidPopen(subprocess.Popen):
    latest: Optional[int] = None

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        type(self).latest = self.pid


def omp_log_dir() -> Path:
    """Directory omp writes ``omp.<date>.<pid>.log`` into. Date is not fixed."""
    config_name = os.environ.get("PI_CONFIG_DIR") or ".omp"
    config_root = Path(config_name)
    if not config_root.is_absolute():
        config_root = Path.home() / config_name
    profile = (os.environ.get("OMP_PROFILE") or os.environ.get("PI_PROFILE") or "").strip()
    if profile:
        config_root = config_root / "profiles" / profile
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        xdg_root = Path(xdg) / "omp"
        if profile:
            profile_root = xdg_root / "profiles" / profile
            if profile_root.is_dir():
                return profile_root / "logs"
        if xdg_root.is_dir():
            return xdg_root / "logs"
    return config_root / "logs"


def omp_log_for_pid(pid: int, *, directory: Optional[Path] = None) -> Optional[Path]:
    root = directory or omp_log_dir()
    if not root.is_dir():
        return None
    matches = []
    for path in root.glob(f"omp.*.{pid}.log"):
        match = _LOG_NAME.match(path.name)
        if match and int(match.group(1)) == int(pid) and path.is_file():
            matches.append(path)
    if not matches:
        return None
    return max(matches, key=lambda item: item.stat().st_mtime)


def _lane_session_dir(workdir: Path, model: str) -> Path:
    root = (workdir / ".hermes-lane").resolve()
    relative = Path(model)
    parts = relative.parts
    if not parts or relative.is_absolute() or any(part in ("", ".", "..") for part in parts):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", model).strip("._") or "model"
        parts = (safe,)
    session_dir = root.joinpath(*parts).resolve()
    if session_dir != root and root not in session_dir.parents:
        raise ValueError(f"model escapes lane session dir: {model}")
    session_dir.mkdir(parents=True, exist_ok=True)
    return session_dir


def _write_live(workdir: Path, session_dir: Path, model: str) -> None:
    lane = workdir / ".hermes-lane"
    lane.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"session_dir": str(session_dir), "model": model}, ensure_ascii=False)
    temporary = lane / ".live.json.tmp"
    temporary.write_text(payload + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(lane / "live.json")
    try:
        from plugins.omp_viewer.runs import record_lane_run

        record_lane_run(workdir, session_dir, model)
    except Exception:
        # A viewer-registry failure must never fail the lane run itself.
        logger.debug("omp lane run registry record failed", exc_info=True)


def _session_transcripts(session_dir: Path) -> set[Path]:
    """The lane's own transcripts; omp keeps its subagents' in subdirectories."""
    return set(session_dir.glob("*.jsonl"))


def _child_pids(completed) -> list[int]:
    pids = []
    raw = getattr(completed, "pids", None) or ()
    for value in (*raw, getattr(completed, "pid", None)):
        try:
            pid = int(value)
        except (TypeError, ValueError):
            continue
        if pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def _descendant_pids(pid: Optional[int]) -> list[int]:
    if not pid:
        return []
    found = []
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        rparen = stat.rfind(")")
        fields = stat[rparen + 2:].split() if rparen >= 0 else []
        if len(fields) > 1 and fields[1] == str(pid):
            child = int(entry.name)
            found.append(child)
            found.extend(_descendant_pids(child))
    return found


def _diagnostic_line(path: Path) -> Optional[str]:
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines() if line.strip()]
    except OSError:
        return None
    if not lines:
        return None
    for line in reversed(lines):
        lowered = line.lower()
        if any(signal in lowered for signal in _LOG_SIGNALS):
            return line[-2000:]
    return lines[-1][-2000:]


def _log_error_for_pids(pids) -> Optional[str]:
    chosen = None
    chosen_mtime = -1.0
    for pid in pids:
        path = omp_log_for_pid(pid)
        if path is None:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime >= chosen_mtime:
            chosen = path
            chosen_mtime = mtime
    if chosen is None:
        return None
    return _diagnostic_line(chosen)


def _attach_pid(completed, pid: Optional[int], pids=()):
    try:
        if getattr(completed, "pid", None) is None and pid:
            completed.pid = pid
        if pids and not getattr(completed, "pids", None):
            completed.pids = tuple(pids)
        return completed
    except Exception:
        wrapped = _Completed(completed.returncode, completed.stdout, completed.stderr, pid=pid, pids=pids)
        return wrapped


def _run_in_process(argv, directory: Path, env: dict, timeout_seconds: int):
    runner = subprocess.run
    kwargs = dict(
        cwd=str(directory), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        timeout=timeout_seconds or None, check=False,
    )
    if getattr(runner, "__module__", "") != "subprocess":
        return runner(argv, **kwargs)
    original = subprocess.Popen
    subprocess.Popen = _PidPopen
    try:
        completed = runner(argv, **kwargs)
    finally:
        subprocess.Popen = original
    return _attach_pid(completed, _PidPopen.latest)


def _run_omp_process(
    argv, directory: Path, env: dict, *, timeout_seconds: int, output_dir: Optional[Path] = None,
    record: Optional[Callable[..., bool]] = None,
):
    """Run omp in-process, or outside the gateway cgroup when a unit stop would kill it.

    An outside run writes its output to *output_dir* (default: *directory*), which it must not share
    with another one: each launch starts these files anew. *record* notes the run for the gateway
    that replaces this one and tells whether that gateway will report its result."""
    if not caller_killed_service_cgroup():
        return _run_in_process(argv, directory, env, timeout_seconds)
    output_dir = output_dir or directory
    stdout_path = output_dir / ".hermes-harness.stdout"
    stderr_path = output_dir / ".hermes-harness.stderr"
    run = {"unit": new_harness_unit(), "stdout": str(stdout_path)}
    # Before the launch: a gateway that dies during it leaves no run nobody knows of.
    recorded = record is not None and record(**run)
    launched = launch_detached_service(
        argv, cwd=str(directory), env=env, stdout_path=stdout_path, stderr_path=stderr_path, unit=run["unit"],
    )
    wrapper_pid = launched.get("pid")
    descendants = _descendant_pids(wrapper_pid)
    if recorded:
        record(**run, pid=wrapper_pid, pids=list(descendants))  # they name omp's own log
    register_surviving_harness(
        command=" ".join(argv[:8]), pid=wrapper_pid, unit=launched["unit"], cwd=str(directory), notify=not recorded,
        output_path=str(stdout_path),
    )
    return _collect_detached_run(
        launched["unit"], stdout_path, timeout_seconds=timeout_seconds, pid=wrapper_pid, pids=descendants,
        # Only a recorded run: a closing gateway interrupts the turns that wait for the others, whose run goes on.
        interrupted=is_interrupted if recorded else lambda: False)


def _collect_detached_run(
    unit: str, stdout_path: Path, *, timeout_seconds: int, elapsed_seconds: float = 0, pid=None, pids=(),
    interrupted: Callable[[], bool] = is_interrupted,
) -> _Completed:
    """Wait for the omp run in *unit* and read what it left. ``returncode`` is None if it left no exit code.

    The run is ended once *interrupted* says so."""
    code_path = Path(str(stdout_path) + ".code")
    try:
        code = wait_service(
            unit, timeout_seconds=timeout_seconds, code_path=code_path, elapsed_seconds=elapsed_seconds,
            interrupted=interrupted)
    finally:
        recorded = recorded_exit_code(code_path)
        finish_surviving_harness(unit, recorded)
    stdout, stderr = (
        path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
        for path in (stdout_path, stdout_path.with_suffix(".stderr")))
    completed = _Completed(code, stdout, stderr, pid=pid, pids=pids)
    if recorded is None:
        completed.stopped = True
        completed.interrupted = interrupted()
        # systemd forgets a stopped unit, and answers 0 for the status of one it does not know.
        completed.returncode = code or None
    else:
        completed.ended_at = code_path.stat().st_mtime
    return completed


def _cancelled_while_waiting(seconds: float) -> bool:
    """Sleep in short steps, so that cancelling the lane ends the wait at once."""
    deadline = time.monotonic() + seconds
    while not is_interrupted():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.5))
    return True


def _result_from_completed(base, completed, parsed, started, mcp_path) -> Dict[str, Any]:
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    code = completed.returncode
    stopped = getattr(completed, "stopped", False)
    error = "interrupted" if getattr(completed, "interrupted", False) else parsed.get("error")
    if not stdout.strip() and not stderr.strip() and code in (0, None) and not error:
        log_error = _log_error_for_pids(_child_pids(completed))
        if log_error:
            error = log_error
    detail = stderr.strip()[-2000:]
    if code not in (0, None) and not error:
        error = f"OMP exited with code {code}" + (f": {detail}" if detail else "")
    elif code is None and not error:
        error = "OMP ended without recording an exit code; its outcome is unknown" + (f": {detail}" if detail else "")
    elif not error and not (parsed.get("final_report") or "").strip():
        error = detail or "OMP returned no final assistant text"
    result = {
        **base,
        "success": code == 0 and not error,
        "final_report": parsed.get("final_report") or "",
        "error": error,
        "duration_seconds": round(time.monotonic() - started, 3),
        "quota": bool(error) and not stopped and is_quota_error({**parsed, "error": error}),
    }
    if stopped:
        result["stopped"] = True
    if parsed.get("errorStatus") is not None:
        result["errorStatus"] = parsed["errorStatus"]
    if mcp_path is not None:
        result["mcp_path"] = str(mcp_path)
    return result


def _lane_output_time(directory: Path) -> float:
    latest = 0.0
    with os.scandir(directory) as files:
        for entry in files:
            if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                info = entry.stat(follow_symlinks=False)
                if info.st_size:
                    latest = max(latest, info.st_mtime)
    return latest


def run_omp_lane(
    spec: Mapping[str, Any],
    task: str,
    workdir: str,
    model: str,
    *,
    timeout_seconds: int = 0,
    omp_config: Optional[Mapping[str, Any]] = None,
    startup_evidence: Optional[Dict[str, Any]] = None,
    resume: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one model attempt, resuming the same omp session after an interruption.

    ``timeout_seconds`` bounds the whole attempt: every resume and wait included.

    *resume* is a run a previous gateway launched and recorded (async_delegation_handover). It takes
    the place of the first launch; from there on nothing differs."""
    started, started_at = time.monotonic(), time.time()
    if resume is not None:
        started -= started_at - resume["started_at"]
        started_at = resume["started_at"]
    base = {"model": model, "success": False, "final_report": ""}
    directory = Path(workdir)
    if not directory.is_absolute() or not directory.is_dir():
        return {**base, "error": f"workdir must be an existing absolute directory: {workdir}"}
    if resume is not None:
        session_dir = Path(resume["session_dir"])
    elif startup_evidence is not None and spec.get("goal") is not True:
        # Two sessions can use the same workspace and model. Never sample
        # the shared live.json pointer or a previous run's transcript.
        root = directory / ".hermes-lane"
        root.mkdir(exist_ok=True)
        prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", model)
        session_dir = Path(tempfile.mkdtemp(dir=root, prefix=prefix + "-"))
    else:
        session_dir = _lane_session_dir(directory, model)
    if startup_evidence is not None and spec.get("goal") is not True:
        startup_evidence["output_time"] = lambda: _lane_output_time(session_dir)
    base["session_dir"] = str(session_dir)
    if resume is None:
        _write_live(directory, session_dir, model)
        try:
            # Best-effort: a viewer-notice failure must never fail the lane run.
            from plugins.omp_viewer.watch import emit_lane_watch_notice

            emit_lane_watch_notice(session_dir)
        except Exception:
            logger.debug("omp lane watch notice failed", exc_info=True)
    config = dict(omp_config if omp_config is not None else (_cfg().get("omp") or {}))
    if spec.get("goal") is True:
        return run_omp_goal(
            spec, task, workdir, model,
            timeout_seconds=timeout_seconds, omp_config=config,
        )
    budget = max(int(timeout_seconds), 0)
    timeout = budget
    restore_path = None
    restores = 0
    dropped = False
    try:
        # Runs of the same model share a directory; never resume another run's session.
        # A recorded run has a directory of its own, so what is in there is its session.
        earlier = _session_transcripts(session_dir) if resume is None else set()
        if resume is not None:
            restores, dropped = resume["restores"], resume.get("dropped", False)
        while True:
            if resume is not None:
                # Before anything a launch needs: a finished run must not fail for a missing key.
                mcp_path = resume["mcp_path"]
                completed = _collect_detached_run(
                    resume["unit"], Path(resume["stdout"]), timeout_seconds=budget,
                    elapsed_seconds=time.monotonic() - started, pid=resume.get("pid"), pids=resume.get("pids", ()))
                resume = None
            else:
                api_key = _litellm_api_key(config)
                with _soul_file(str(spec.get("soul") or "")) as soul:
                    mcp_path = stage_mcp_config(directory, spec.get("mcp"))
                    env = build_subprocess_env(extra={"LITELLM_API_KEY": api_key})
                    argv = build_omp_argv(
                        model, task, binary=str(config.get("binary") or "omp"), soul=soul,
                        tools_allowlist=spec.get("tools_allowlist"),
                        session_dir=session_dir, restore=restore_path,
                    )
                    record = None
                    if startup_evidence is not None:
                        from tools.async_delegation_handover import record_detached_run

                        record = partial(
                            record_detached_run, startup_evidence.get("delegation_id", ""),
                            **startup_evidence.get("detached_run", {}), session_dir=str(session_dir),
                            started_at=started_at, restores=restores, dropped=dropped,
                            mcp_path=str(mcp_path) if mcp_path else None)
                    completed = _run_omp_process(
                        argv, directory, env, timeout_seconds=timeout,
                        output_dir=session_dir if startup_evidence is not None else None, record=record)
            parsed = parse_omp_events(completed.stdout or "")
            result = _result_from_completed(base, completed, parsed, started, mcp_path)
            error = result["error"]
            dropped = dropped or parsed["dropped"] or _mentions(error, _DROP_MARKERS)
            transcript = max(
                _session_transcripts(session_dir) - earlier,
                key=lambda path: path.stat().st_mtime, default=None,
            )
            if (
                result["success"]
                or restores >= _MAX_RESTORES
                # Whoever stopped a whole unit wants it to stay stopped.
                or result.get("stopped")
                or transcript is None
                or not recoverable_lane_failure(error, completed.returncode, True, dropped=dropped)
            ):
                return result
            wait = 0
            if _mentions(error, _DROP_MARKERS + _REFUSED_MARKERS):
                # Counted from the run's end: a gateway that is gone may have waited part of it.
                now = time.time()
                wait = max((getattr(completed, "ended_at", None) or now) + _ROUTER_RETURN_SECONDS - now, 0)
            if budget:
                timeout = int(started + budget - time.monotonic() - wait)
                if timeout <= 0:
                    return result
            logger.info("omp lane interrupted (%s); resuming %s in %.0fs", error, transcript, wait)
            if _cancelled_while_waiting(wait):
                return result
            restores += 1
            restore_path = transcript
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {**base, "error": str(exc), "duration_seconds": time.monotonic() - started, "quota": False}
