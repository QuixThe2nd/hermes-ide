"""A goal run reports to its chat even if another gateway sees it end.

omp takes the goal over its stdin and exits when that closes. Gateways, fake systemd and chats are those
of ``test_overlap_lane_result``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gateway.status import get_process_start_time
from tests.gateway.test_overlap_lane_result import LaneHost, _receipt, _turn
from tests.gateway.test_overlap_lane_resume import _hand_over
from tests.gateway.test_overlap_process_handover import _wait_until, host  # noqa: F401 (host is a fixture)

pytestmark = pytest.mark.platforms("linux")

# omp in RPC mode: finishes one turn of the goal, then waits for the test to tell it what comes next.
_OMP = """#!{python}
import json, os, sys, threading, time
from pathlib import Path

args = sys.argv[1:]
print(json.dumps({{"type": "ready"}}), flush=True)
command = json.loads(sys.stdin.readline())
name = command["objective"].split()[-1]
threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
if "--append-system-prompt" in args:
    soul = args[args.index("--append-system-prompt") + 1]
    Path(name + ".soul").write_text(json.dumps([soul, Path(soul).read_text()]))
active = {{"status": "active"}}
print(json.dumps({{"id": command["id"], "type": "response", "success": True, "data": {{"goal": active}}}}), flush=True)
print({turn!r}, flush=True)
with open(name + ".launches", "a") as launches:
    launches.write(json.dumps([os.getpid(), args[args.index("--model") + 1], False, time.time()]) + "\\n")
ending = Path(name + ".ending")
deadline = time.monotonic() + 120
while time.monotonic() < deadline and not Path("over").exists():
    if ending.exists():
        end = json.loads(ending.read_text())
        ending.unlink()
        print(end["stdout"], flush=True)
        if end["code"]:
            raise SystemExit(end["code"])
    time.sleep(0.05)
"""


def _goal(status: str) -> str:
    return json.dumps({"type": "goal_updated", "goal": {"status": status}})


class GoalHost(LaneHost):
    def __init__(self, host, tmp_path: Path):
        super().__init__(host, tmp_path)
        self._omp.write_text(_OMP.format(python=sys.executable, turn=_turn("Half of it is built.")))

    def configure(self, home: Path | None = None, **lane) -> None:
        super().configure(home, **{"goal": True, **lane})

    def end(self, task: str, report: str = "", *, stdout: str = "", **kwargs) -> None:
        super().end(task, stdout=stdout or f"{_turn(report)}\n{_goal('complete')}", **kwargs)

    def pid(self, name: str) -> int:
        return self._launched(name)[-1][0]


@pytest.fixture
def lane(host, tmp_path):  # noqa: F811
    lane = GoalHost(host, tmp_path)
    try:
        yield lane
    finally:
        lane.close()


def _ended(pid: int) -> bool:
    return get_process_start_time(pid) is None


_ENDINGS = {
    "succeeded": {"report": "Built the widget."},
    "stopped-early": {"stdout": _goal("budget-limited")},
    "exited": {"stdout": _turn("Most of it is built."), "code": 3},
}


@pytest.mark.parametrize("ending", _ENDINGS)
def test_run_that_ends_under_the_successor_reports_like_an_uninterrupted_one(lane, ending):
    old = lane.gateway()
    uninterrupted = lane.dispatch(old, "Build the widget")
    lane.end("Build the widget", **_ENDINGS[ending])
    expected = _receipt(lane.only_delivery(), uninterrupted)
    lane._chats.unlink()

    interrupted = lane.dispatch(old, "Build the widget")
    new = lane.gateway()
    old.die()
    lane.end("Build the widget", **_ENDINGS[ending])

    delivered = lane.only_delivery()
    assert _receipt(delivered, interrupted) == expected
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert lane.state(interrupted) == ("completed" if ending == "succeeded" else "error", "delivered")
    assert len(lane.launches("widget")) == 2
    assert lane.host.entries() == []


def test_run_that_ended_between_two_gateways_is_reported_by_the_next_one(lane):
    old = lane.gateway()
    lane.dispatch(old, "Build the widget")
    old.die()
    lane.end("Build the widget", "Built the widget.")

    new = lane.gateway()

    delivered = lane.only_delivery()
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert "Built the widget." in delivered["text"]
    assert len(lane.launches("widget")) == 1


@pytest.mark.parametrize("successor", ["overlaps", "starts-later"])
def test_closing_gateways_leave_the_run_to_the_last_one(lane, successor):
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    pid = lane.pid("widget")
    for _restart in range(2):
        new = lane.gateway() if successor == "overlaps" else None
        gateway.call("stop")
        gateway.die()
        gateway = new or lane.gateway()
        _wait_until(lambda: lane.owner(delegation) == gateway.pid)
        assert not _ended(pid)
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == gateway.pid
    assert "Built the widget." in delivered["text"]
    assert len(lane.launches("widget")) == 1


def test_timeout_holds_while_no_gateway_lives(lane):
    lane.configure(models=["provider/first", "provider/second"])
    old = lane.gateway()
    lane.dispatch(old, "Build the widget", timeout_seconds=8)
    pid = lane.pid("widget")
    old.die()
    assert not _ended(pid)
    _wait_until(lambda: _ended(pid))
    lane.gateway()

    text = lane.only_delivery()["text"]
    assert "exceeded timeout_seconds" in text and "Half of it is built." in text
    assert len(lane.launches("widget")) == 1


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_stop_command_ends_the_run(lane, taken_over):
    lane.configure(models=["provider/first", "provider/second"])
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    if taken_over:
        gateway = _hand_over(lane, gateway, delegation)
    assert gateway.call("interrupt_chat", chat="123") == 1

    text = lane.only_delivery()["text"]
    assert "interrupted" in text and "Half of it is built." in text
    assert _ended(lane.pid("widget"))
    assert len(lane.launches("widget")) == 1


def test_run_somebody_stopped_is_neither_a_success_nor_started_again(lane):
    lane.configure(models=["provider/first", "provider/second"])
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    _hand_over(lane, old, delegation)
    pid = lane.pid("widget")
    entry, = lane.host.entries()
    systemctl = lane.host.home.parent / "bin" / "systemctl"  # the stand-in, by its full path
    subprocess.run([systemctl, "stop", entry["systemd_unit"]], check=True)

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text and "Half of it is built." in text
    assert "exit code" in text
    assert lane.state(delegation) == ("error", "delivered")
    assert _ended(pid)
    assert len(lane.launches("widget")) == 1


def test_literal_soul_is_removed_once_the_run_ended(lane):
    lane.configure(soul="Touch only the widget.")
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    path, content = json.loads((lane.workdir / "widget.soul").read_text())
    assert content == "Touch only the widget."
    new = lane.gateway()
    old.call("stop")
    old.die()
    _wait_until(lambda: lane.owner(delegation) == new.pid)
    assert Path(path).is_file()
    lane.end("Build the widget", "Built the widget.")

    assert "Built the widget." in lane.only_delivery()["text"]
    assert not Path(path).exists()


def test_nothing_the_run_leaves_behind_holds_the_key(lane):
    secrets = lane.host.home / "omp.env"
    secrets.write_text("LITELLM_API_KEY=sk-do-not-write-this\n")
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    _hand_over(lane, old, delegation)
    lane.end("Build the widget", "Built the widget.")
    lane.only_delivery()

    written = [path for path in lane.host.home.parent.rglob("*") if path.is_file() and path != secrets]
    assert [path for path in written if b"sk-do-not-write-this" in path.read_bytes()] == []


def test_two_runs_of_one_model_in_one_directory_each_report_their_own_result(lane):
    old = lane.gateway()
    lane.dispatch(old, "Build the widget", chat="1")
    lane.dispatch(old, "Build the gadget", chat="2")
    lane.gateway()
    old.die()
    lane.end("Build the widget", "Built the widget.")
    lane.end("Build the gadget", "Built the gadget.")

    _wait_until(lambda: len(lane.chats()) == 2)
    time.sleep(4)
    texts = {delivered["chat"]: delivered["text"] for delivered in lane.chats()}
    assert len(lane.chats()) == 2
    assert "Built the widget." in texts["1"] and "Built the gadget." in texts["2"]
