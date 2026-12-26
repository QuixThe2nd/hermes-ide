"""Drive one ``omp --mode rpc`` goal run over its pipes until OMP reports the goal terminal.

OMP exits when its stdin closes, so a goal run cannot outlive the process that holds that pipe. A
gateway whose restart would end the run therefore starts this file as a program, in a system service of
its own: the service holds the pipe, and the gateway reads the state it prints. The timeout is kept
here too, so it holds while no gateway lives.

Standard library only: as a program it runs without the repository on its import path.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

# GoalStatus values from OMP's RPC wire: terminal statuses other than
# ``complete`` mean the goal stopped early and the run failed.
_GOAL_COMPLETED = "complete"
_GOAL_STOPPED = frozenset({"paused", "budget-limited", "dropped"})


def integer_status(value: Any) -> Optional[int]:
    if isinstance(value, Mapping):
        value = value.get("status", value.get("code"))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def read_event_error(event: Mapping[str, Any]) -> tuple[Optional[str], Optional[int]]:
    error = event.get("error")
    nested = error if isinstance(error, Mapping) else {}
    status = integer_status(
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


def drive_goal(
    argv: List[str], objective: str, *, timeout_seconds: int = 0,
    on_state: Callable[[Dict[str, Any]], None] = lambda state: None, **popen: Any,
) -> Dict[str, Any]:
    """Run OMP until the goal is terminal, then end it. Returns ``{final_report, error, completed, active}``.

    ``timeout_seconds`` > 0 bounds the run. ``on_state`` sees the state after each frame."""
    process = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1, **popen,
    )
    state = {"final_report": "", "error": None, "completed": False, "active": False}
    try:
        deadline = time.monotonic() + int(timeout_seconds) if int(timeout_seconds) > 0 else None
        _goal_session(process, objective, deadline, state, on_state)
    finally:
        _terminate(process)
    return state


def _goal_session(process: subprocess.Popen, task: str, deadline, state: dict, on_state) -> None:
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
            over = _handle_goal_frame(process, frame, command_id, task, state)
            on_state(state)
            if over is not None:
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
    frame_error, _status = read_event_error(frame)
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
    status = goal.get("status") if isinstance(goal, Mapping) else None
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


def driver_argv(objective_file: Path, timeout_seconds: int, argv: List[str]) -> List[str]:
    """The command that runs this file as a program, isolated from the modules next to it."""
    return [sys.executable, "-I", __file__, str(objective_file), str(int(timeout_seconds)), *argv]


def last_state(printed: str) -> Dict[str, Any]:
    """The last whole state a driver printed; a driver that was killed may leave half a line."""
    for line in reversed(printed.splitlines()):
        try:
            state = json.loads(line)
        except ValueError:
            continue
        if isinstance(state, dict):
            return state
    return {"final_report": "", "error": None, "completed": False}


def main(objective_file: str, timeout_seconds: str, *argv: str) -> None:
    printed = ""

    def print_state(state: Dict[str, Any]) -> None:
        nonlocal printed
        line = json.dumps(state)
        if line != printed:
            print(line, flush=True)
            printed = line

    try:
        state = drive_goal(
            list(argv), Path(objective_file).read_text(encoding="utf-8"),
            timeout_seconds=int(timeout_seconds), on_state=print_state)
    except OSError as exc:
        state = {"final_report": "", "error": str(exc), "completed": False}
    print_state(state)


if __name__ == "__main__":
    main(*sys.argv[1:])
