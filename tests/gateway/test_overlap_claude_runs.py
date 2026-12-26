"""A detached Claude run reports to its chat even if another gateway sees it end.

Two calls start one: a coding lane whose harness is ``claude``, and ``delegate_agent(backend="claude")``.
Gateways, fake systemd and chats are those of ``test_overlap_lane_result``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gateway.status import get_process_start_time
from tests.gateway.overlap_gateway_process import GatewayProcess
from tests.gateway.test_overlap_lane_result import LaneHost, _receipt
from tests.gateway.test_overlap_lane_resume import _hand_over
from tests.gateway.test_overlap_process_handover import _wait_until, host  # noqa: F401 (host is a fixture)

pytestmark = pytest.mark.platforms("linux")

# Runs until the test tells it how to end. It is known by the last word of its task. Reads its soul
# file again at the end, when only a run whose gateway left the file alone still finds it.
_CLAUDE = """#!{python}
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
name = args[-1].split()[-1]
soul = args[args.index("--append-system-prompt-file") + 1] if "--append-system-prompt-file" in args else ""
Path(name + ".soul").write_text(soul)
model = args[args.index("--model") + 1] if "--model" in args else ""
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cc-1"}}), flush=True)
with open(name + ".launches", "a") as launches:
    launches.write(json.dumps([os.getpid(), model, False, time.time()]) + "\\n")
ending = Path(name + ".ending")
deadline = time.monotonic() + 120
while not ending.exists():
    if time.monotonic() > deadline or Path("over").exists():
        raise SystemExit("the test is over")
    time.sleep(0.05)
end = json.loads(ending.read_text())
ending.unlink()
if soul:
    Path(soul).read_text()
print(end["stdout"], flush=True)
print(end["stderr"], file=sys.stderr, flush=True)
raise SystemExit(end["code"])
"""


def _result(report: str, **fields) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": report,
                       "session_id": "cc-1", "num_turns": 2, "total_cost_usd": 0.25, **fields})


class ClaudeHost(LaneHost):
    """Its runs are Claude's, started by the tool call that *kind* names."""

    kind = "lane"

    def __init__(self, host, tmp_path: Path):
        super().__init__(host, tmp_path)
        binary = tmp_path / "bin" / "claude-glm"
        binary.write_text(_CLAUDE.format(python=sys.executable))
        binary.chmod(0o755)
        host.env["CLAUDE_GLM_BIN"] = str(binary)

    def configure(self, home: Path | None = None, **lane) -> None:
        super().configure(home, **{"harness": "claude", **lane})

    def dispatch(self, gateway: GatewayProcess, task: str, **kwargs) -> str:
        if self.kind == "lane":
            return super().dispatch(gateway, task, **kwargs)
        reply = gateway.call("dispatch_claude", task=task, workdir=str(self.workdir), **kwargs)
        assert reply["status"] == "dispatched", reply
        _wait_until(lambda: self.launches(task))
        return reply["delegation_id"]

    def end(self, task: str, report: str = "", *, stdout: str = "", **kwargs) -> None:
        super().end(task, stdout=stdout or (_result(report) if report else ""), **kwargs)

    def pid(self, name: str) -> int:
        return self._launched(name)[-1][0]

    def soul(self, name: str) -> Path:
        return Path((self.workdir / f"{name}.soul").read_text())

    def unit(self, delegation_id: str) -> str:
        return self._run(delegation_id)["unit"]

    def started_earlier(self, delegation_id: str, seconds: float) -> None:
        """Make the recorded run *seconds* older than it is."""
        task = json.loads(self._row(delegation_id, "task_json")[0])
        task["detached_run"]["started_at"] -= seconds
        self._rewrite_task(delegation_id, task)

    def _run(self, delegation_id: str) -> dict:
        return json.loads(self._row(delegation_id, "task_json")[0]).get("detached_run") or {}

    def stop_unit(self, delegation_id: str) -> None:
        """End the whole unit from outside, as an operator does."""
        systemctl = self.host.home.parent / "bin" / "systemctl"  # the stand-in, by its full path
        subprocess.run([systemctl, "stop", self.unit(delegation_id)], check=True)


@pytest.fixture
def claude_lane(host, tmp_path):  # noqa: F811
    lane = ClaudeHost(host, tmp_path)
    try:
        yield lane
    finally:
        lane.close()


@pytest.fixture(params=["lane", "background"])
def claude(claude_lane, request):
    claude_lane.kind = request.param
    return claude_lane


def _text(delivered: dict, delegation_id: str) -> str:
    return re.sub(r"claude-runs/[\w-]+\.jsonl", "claude-runs/<log>", _receipt(delivered, delegation_id))


def _ended(pid: int) -> bool:
    return get_process_start_time(pid) is None


_ENDINGS = {
    "succeeded": {"report": "Built the widget."},
    "failed": {"code": 3},
    "failed-after-a-report": {"stdout": _result("Half of it is built.", is_error=True, subtype="error_max_turns"),
                              "code": 1},
}


@pytest.mark.parametrize("ending", _ENDINGS)
def test_run_that_ends_under_the_successor_reports_like_an_uninterrupted_one(claude, ending):
    old = claude.gateway()
    uninterrupted = claude.dispatch(old, "Build the widget")
    claude.end("Build the widget", **_ENDINGS[ending])
    expected = _text(claude.only_delivery(), uninterrupted)
    claude._chats.unlink()

    interrupted = claude.dispatch(old, "Build the widget")
    new = claude.gateway()
    old.die()
    claude.end("Build the widget", **_ENDINGS[ending])

    delivered = claude.only_delivery()
    assert _text(delivered, interrupted) == expected
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert claude.state(interrupted) == ("completed" if ending == "succeeded" else "error", "delivered")
    assert len(claude.launches("widget")) == 2


def test_run_that_ended_between_two_gateways_is_reported_by_the_next_one(claude):
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget")
    old.die()
    claude.end("Build the widget", "Built the widget.")

    new = claude.gateway()

    delivered = claude.only_delivery()
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert delegation in delivered["text"] and "Built the widget." in delivered["text"]
    assert len(claude.launches("widget")) == 1


@pytest.mark.parametrize("successor", ["overlaps", "starts-later"])
def test_closing_gateways_leave_the_run_to_the_last_one(claude, successor):
    gateway = claude.gateway()
    delegation = claude.dispatch(gateway, "Build the widget")
    pid = claude.pid("widget")
    for _restart in range(2):
        new = claude.gateway() if successor == "overlaps" else None
        gateway.call("stop")
        gateway.die()
        gateway = new or claude.gateway()
        _wait_until(lambda: claude.owner(delegation) == gateway.pid)
        assert not _ended(pid)
    claude.end("Build the widget", "Built the widget.")

    delivered = claude.only_delivery()
    assert delivered["gateway"] == gateway.pid
    assert "Built the widget." in delivered["text"]
    assert len(claude.launches("widget")) == 1


def test_timeout_counts_from_the_original_start(claude):
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget", timeout_seconds=60)
    pid = claude.pid("widget")
    claude.started_earlier(delegation, 45)
    taken_over = time.time()
    _hand_over(claude, old, delegation)
    assert not _ended(pid)

    text = claude.only_delivery()["text"]
    assert time.time() - taken_over < 30, "the successor started the timeout over"
    assert "timeout" in text and _ended(pid)
    assert len(claude.launches("widget")) == 1


def test_stop_command_ends_a_run_that_was_taken_over(claude):
    claude.configure(models=["provider/first", "provider/second"])
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget")
    pid = claude.pid("widget")
    new = _hand_over(claude, old, delegation)
    assert new.call("interrupt_chat", chat="123") == 1

    text = claude.only_delivery()["text"]
    assert "interrupted" in text and _ended(pid)
    assert claude.state(delegation)[0] != "completed"
    assert len(claude.launches("widget")) == 1


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_run_somebody_stopped_is_neither_a_success_nor_started_again(claude, taken_over):
    """Even though it had printed its result, and a word that lets the next model have a try."""
    claude.configure(models=["provider/first", "provider/second"])
    gateway = claude.gateway()
    delegation = claude.dispatch(gateway, "Build the widget")
    if taken_over:
        gateway = _hand_over(claude, gateway, delegation)
    log, = (claude.host.home / "claude-runs").glob("*.jsonl")
    with log.open("a") as out:
        out.write(json.dumps({"type": "system", "text": "429 rate limit"}) + "\n" + _result("Half of it.") + "\n")
    claude.stop_unit(delegation)

    text = claude.only_delivery()["text"]
    assert "without recording an exit code" in text and "Half of it." in text
    assert claude.state(delegation) == ("error", "delivered")
    assert len(claude.launches("widget")) == 1


def test_soul_file_lives_as_long_as_the_run(claude_lane):
    old = claude_lane.gateway()
    delegation = claude_lane.dispatch(old, "Build the widget")
    soul = claude_lane.soul("widget")
    new = claude_lane.gateway()
    old.call("stop")
    old.die()
    _wait_until(lambda: claude_lane.owner(delegation) == new.pid)
    assert soul.is_file()
    claude_lane.end("Build the widget", "Built the widget.")  # reads it once more

    assert "Built the widget." in claude_lane.only_delivery()["text"]
    assert not soul.exists()


def test_successor_goes_on_with_the_next_model(claude_lane):
    claude_lane.configure(models=["provider/first", "provider/second"])
    old = claude_lane.gateway()
    delegation = claude_lane.dispatch(old, "Build the widget")
    middle = _hand_over(claude_lane, old, delegation)
    claude_lane.end("Build the widget", stdout="429 rate limit exceeded", code=1)
    _wait_until(lambda: len(claude_lane.launches("widget")) == 2)
    soul = claude_lane.soul("widget")
    _hand_over(claude_lane, middle, delegation)
    claude_lane.end("Build the widget", "Built the widget.")

    text = claude_lane.only_delivery()["text"]
    assert "Built the widget." in text and "model: provider/second" in text
    assert claude_lane.launches("widget") == [("provider/first", False), ("provider/second", False)]
    assert not soul.exists()


def test_successor_has_the_finished_run_reviewed(claude_lane):
    claude_lane.configure(reviewer={"provider": "custom:litellm", "model": "grok-4.6"})
    old = claude_lane.gateway()
    claude_lane.dispatch(old, "Build the widget")
    claude_lane.gateway(reviewer_reply="BLOCKED: no tests were run")
    old.die()
    claude_lane.end("Build the widget", "Built the widget.")

    text = claude_lane.only_delivery()["text"]
    assert "no tests were run" in text and "Built the widget." in text


def test_nothing_the_run_leaves_behind_holds_a_secret(claude):
    claude.host.env["CLAUDE_CODE_OAUTH_TOKEN"] = secret = "sk-ant-oat01-do-not-write-this"
    old = claude.gateway()
    delegation = claude.dispatch(old, "Build the widget")
    _hand_over(claude, old, delegation)
    claude.end("Build the widget", "Built the widget.")
    claude.only_delivery()

    assert claude._run(delegation)
    written = [path for path in claude.host.home.parent.rglob("*") if path.is_file()]
    assert [path for path in written if secret.encode() in path.read_bytes()] == []
