"""Drive one ``omp --mode rpc`` goal run over its pipes until OMP is done with the goal.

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

# How long OMP may go on once the goal is complete. The model still writes its report then, which takes a
# slow one a few minutes; an OMP that went quiet holds back the finished run's result no longer than this.
_REPORT_SECONDS = 300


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
    on_state: Callable[[Dict[str, Any]], None] = lambda state: None,
    interrupted: Optional[Callable[[], bool]] = None, **popen: Any,
) -> Dict[str, Any]:
    """Run OMP until it is done with the goal, then end it. Returns the state: ``final_report``, ``error``,
    ``completed``, ``active`` and ``report``, the texts of the turns after the one that completed the goal.

    ``timeout_seconds`` > 0 bounds the run. ``on_state`` sees the state after each frame. The run is ended once
    *interrupted* says so; unless the goal was complete by then, the state gets ``stopped``."""
    process = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1, **popen,
    )
    state = {"final_report": "", "error": None, "completed": False, "active": False, "report": None}
    try:
        deadline = time.monotonic() + int(timeout_seconds) if int(timeout_seconds) > 0 else None
        _goal_session(process, objective, deadline, state, on_state, interrupted)
    finally:
        _terminate(process)
    return state


def _goal_session(process: subprocess.Popen, task: str, deadline, state: dict, on_state, interrupted) -> None:
    """Speak JSONL with the RPC child until it is done with the goal.

    Mutates ``state``. One command is sent — ``goal create`` with the objective — after the ready frame, and
    no user prompt. The model completes the goal with a tool call and writes its report after the result of
    that call, so a completed goal is read on until OMP finished its work. Nothing that happens during that
    wait makes the run a failure.
    """
    command_id = 1
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    buffer = b""  # a read may end in the middle of a character, a line does not
    while True:
        if interrupted is not None and interrupted():
            if state["error"] or not state["completed"]:
                state.update(completed=False, stopped=True, error="interrupted")
            return
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            _fail(state, "OMP goal run exceeded timeout_seconds")
            return
        if interrupted is not None:
            remaining = 0.5 if remaining is None else min(remaining, 0.5)
        if not selector.select(remaining):
            continue
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            try:
                ending = f"exited with code {process.wait(timeout=5)}"  # a little after its output closed
            except subprocess.TimeoutExpired:
                ending = "closed its output"
            _fail(state, f"OMP {ending} before the goal completed")
            return
        buffer += chunk
        while b"\n" in buffer:
            raw, buffer = buffer.split(b"\n", 1)
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(frame, dict):
                continue
            completed = state["completed"]
            over = _handle_goal_frame(process, frame, command_id, task, state)
            on_state(state)
            if over:
                return
            if state["completed"] and not completed:
                limit = time.monotonic() + _REPORT_SECONDS
                deadline = limit if deadline is None else min(deadline, limit)


def _fail(state: dict, error: str) -> None:
    """The first error stands. A goal that is complete stays complete."""
    if not state["completed"]:
        state["error"] = state["error"] or error


def _handle_goal_frame(process, frame, command_id, task, state) -> Optional[bool]:
    """Apply one RPC frame; return a truthy sentinel when the drive is over."""
    kind = frame.get("type")
    if kind == "ready":
        _send_goal_create(process, command_id, task)
        return None
    if kind == "response" and frame.get("id") == command_id:
        if frame.get("success") is False:
            message = frame.get("message") or frame.get("error") or "unknown error"
            _fail(state, f"OMP goal create refused: {message}")
            return True
        data = frame.get("data")
        goal = data.get("goal") if isinstance(data, Mapping) else None
        return _apply_goal_status(goal, state)
    return _GOAL_FRAMES.get(kind, _on_other_frame)(frame, state)


def _on_turn_start(_frame: dict, state: dict) -> None:
    # The turn that completes the goal ends after it, but its text was written before.
    if state["completed"] and state["report"] is None:
        state["report"] = []


def _on_turn_end(frame: dict, state: dict) -> None:
    message = frame.get("message")
    text = _assistant_text(message)
    if not text.strip():
        return
    if state["report"] is None:
        state["final_report"] = text
        return
    state["final_report"] = "\n\n".join([*state["report"], text])
    if message.get("stopReason") not in ("error", "aborted"):  # OMP repeats such a request, text and all
        state["report"].append(text)


def _on_agent_end(frame: dict, state: dict) -> Optional[bool]:
    if not state["completed"]:
        return _on_other_frame(frame, state)
    # ``isTerminal`` is False when OMP goes on by itself: a retry, a reminder, a background job. A frame that
    # is too large to send loses the field.
    return frame.get("isTerminal") is not False


def _on_other_frame(frame: dict, state: dict) -> None:
    frame_error, _status = read_event_error(frame)
    if frame_error:
        # Sticky: the run may still complete, but a failing exit keeps it.
        _fail(state, frame_error)


def _apply_goal_status(goal: Any, state: dict) -> Optional[bool]:
    """Classify one goal sighting; truthy return ends the drive."""
    if state["completed"]:
        return None
    if goal is None:
        if state["active"]:
            # The goal object goes null once goal mode exits after completion.
            state["completed"] = True
        return None
    status = goal.get("status") if isinstance(goal, Mapping) else None
    if status == "active":
        state["active"] = True
        return None
    if status == _GOAL_COMPLETED:
        state["completed"] = True
    if status in _GOAL_STOPPED:
        _fail(state, f"OMP goal stopped early: {status}")
        return True
    return None


_GOAL_FRAMES: Dict[str, Callable[[dict, dict], Optional[bool]]] = {
    "turn_start": _on_turn_start,
    "turn_end": _on_turn_end,
    "agent_end": _on_agent_end,
    "goal_updated": lambda frame, state: _apply_goal_status(frame.get("goal"), state),
}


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
