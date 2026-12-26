"""What a goal run reports, whichever way omp goes on after the goal is complete.

The model completes the goal with a tool call and writes its report after the result of that call.
The frames here come in the order the real ``omp --mode rpc`` sends them.
"""

from __future__ import annotations

import json
import sys

import pytest

from tools import omp_goal_driver
from tools.omp_goal_driver import drive_goal

# Sends the frames given as its argument; a number ends it with that exit code, and a string is raw output
# (latin-1) that arrives alone. Then it waits, as omp does.
_OMP = """
import json, sys, time
print(json.dumps({"type": "ready"}), flush=True)
command = json.loads(sys.stdin.readline())
print(json.dumps({"id": command["id"], "type": "response", "success": True,
                  "data": {"goal": {"status": "active"}}}), flush=True)
for step in json.loads(sys.argv[1]):
    if isinstance(step, int):
        raise SystemExit(step)
    if isinstance(step, str):
        sys.stdout.buffer.write(step.encode("latin-1"))
        sys.stdout.flush()
        time.sleep(0.5)
        continue
    print(json.dumps(step), flush=True)
time.sleep(60)
"""


def _turn(text: str, stop: str = "stop") -> list[dict]:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": stop}
    return [{"type": "turn_start"}, {"type": "turn_end", "message": message}]


def _goal(status: str) -> dict:
    return {"type": "goal_updated", "goal": {"status": status}}


def _agent_end(terminal: bool) -> dict:
    return {"type": "agent_end", "messages": [], "isTerminal": terminal}


_COMPLETING = _turn("Verified it all.", "toolUse")
# The goal is complete while the turn that completed it still runs.
_COMPLETED = [*_turn("Half of it is mapped."), _agent_end(True), _COMPLETING[0], _goal("complete"), _COMPLETING[1]]


def _drive(steps: list, **kwargs) -> dict:
    return drive_goal([sys.executable, "-c", _OMP, json.dumps(steps)], "Map the strings", **kwargs)


@pytest.fixture
def report_limit(monkeypatch):
    monkeypatch.setattr(omp_goal_driver, "_REPORT_SECONDS", 2)


@pytest.mark.parametrize("after,report", [
    ([*_turn("The report."), _agent_end(True)], "The report."),
    ([*_turn("The report."), _agent_end(False), *_turn("Closed my todos."), _agent_end(True)],
     "The report.\n\nClosed my todos."),
    ([*_turn("The rep", "error"), _agent_end(False), *_turn("The report."), _agent_end(True)], "The report."),
    ([*_turn("The rep", "aborted"), _agent_end(False), *_turn("The report."), _agent_end(True)], "The report."),
    ([*_turn("The rep", "error"), _agent_end(True)], "The rep"),
    ([_agent_end(True)], "Verified it all."),
], ids=["report", "omp-goes-on-after-it", "failed-and-repeated", "aborted-and-repeated", "failed-for-good",
        "nothing-written"])
def test_report_is_what_the_model_wrote_after_it_completed_the_goal(after, report):
    state = _drive([*_COMPLETED, *after], timeout_seconds=30)
    assert (state["completed"], state["error"], state["final_report"]) == (True, None, report)


@pytest.mark.parametrize("after", [
    [],
    [_agent_end(False)],
    [{"type": "error", "error": {"message": "model gone"}}, _agent_end(True)],
    [0],
    [3],
], ids=["silent", "waits-for-a-job", "error", "exit", "failing-exit"])
@pytest.mark.parametrize("written,report", [([], "Verified it all."), (_turn("The report."), "The report.")],
                         ids=["before-the-report", "after-the-report"])
def test_completed_goal_stays_completed_however_omp_ends(report_limit, after, written, report):
    state = _drive([*_COMPLETED, *written, *after])
    assert (state["completed"], state["error"], state["final_report"]) == (True, None, report)


def test_timeout_during_the_wait_for_the_report_leaves_the_goal_completed():
    state = _drive(_COMPLETED, timeout_seconds=5)
    assert (state["completed"], state["error"], state["final_report"]) == (True, None, "Verified it all.")


@pytest.mark.parametrize("status", ["paused", "budget-limited", "dropped"])
def test_goal_that_stopped_early_is_not_waited_for(status):
    state = _drive([*_turn("Half of it is mapped."), _goal(status), *_turn("Too late.")], timeout_seconds=30)
    assert (state["completed"], state["final_report"]) == (False, "Half of it is mapped.")
    assert state["error"] == f"OMP goal stopped early: {status}"


def test_error_before_the_goal_completed_still_fails_the_run():
    error = {"type": "error", "error": {"message": "model gone"}}
    state = _drive([error, *_COMPLETED, *_turn("The report."), _agent_end(True)], timeout_seconds=30)
    assert (state["error"], state["final_report"]) == ("model gone", "The report.")


def test_character_that_arrives_in_two_reads_stays_whole():
    turn_start, turn_end = _turn("Größe: 42")
    line = (json.dumps(turn_end, ensure_ascii=False) + "\n").encode()
    middle = line.index("ö".encode()) + 1
    steps = [*_COMPLETED, turn_start, line[:middle].decode("latin-1"), line[middle:].decode("latin-1"), _agent_end(True)]
    assert _drive(steps, timeout_seconds=30)["final_report"] == "Größe: 42"


@pytest.mark.parametrize("steps,ending", [
    (_turn("Half of it is mapped."), (False, "interrupted", True, "Half of it is mapped.")),
    ([*_COMPLETED, *_turn("The report.")], (True, None, None, "The report.")),
], ids=["before-the-goal-completed", "after-it"])
def test_run_that_is_told_to_stop_ends_with_what_it_has(steps, ending):
    told = []

    def on_state(state):
        if state["final_report"] == ending[-1]:
            told.append(True)

    state = _drive(steps, timeout_seconds=30, on_state=on_state, interrupted=lambda: bool(told))
    assert (state["completed"], state["error"], state.get("stopped"), state["final_report"]) == ending
