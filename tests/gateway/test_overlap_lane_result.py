"""A detached coding lane reports to its chat even if another gateway sees it end.

2026-12-26 incident: a lane run outlived the gateway that had dispatched it. It finished cleanly,
but its chat only got "Background process proc_... exited (exit code None)", while the delegation
stayed listed as running for a gateway that was gone.

Every gateway here is a real process, and every run a real child of a fake systemd and coding CLI.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gateway.status import get_process_start_time
from tests.gateway.overlap_gateway_process import GatewayProcess
from tests.gateway.test_overlap_process_handover import _wait_until, host  # noqa: F401 (host is a fixture)

pytestmark = pytest.mark.platforms("linux")

# Runs until the test tells it how to end. It is known by the last word of its task.
_OMP = """#!{python}
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
session = Path(args[args.index("--session-dir") + 1])
transcript = session / "transcript.jsonl"
resumed = args[args.index("--resume") + 1] if "--resume" in args else None
if resumed is None:
    (session / "name").write_text(args[-1].split()[-1])
elif resumed != str(transcript):
    raise SystemExit("not the transcript of this lane: " + resumed)
transcript.write_text("{{}}\\n")
subagents = transcript.with_suffix("") / "Scout.jsonl"  # where omp keeps its subagents' transcripts
subagents.parent.mkdir(exist_ok=True)
subagents.write_text("{{}}\\n")
os.utime(subagents, (time.time() + 600,) * 2)
name, workdir = (session / "name").read_text(), session.parent.parent
with open(workdir / (name + ".launches"), "a") as launches:
    launches.write(json.dumps([os.getpid(), args[args.index("--model") + 1], resumed is not None, time.time()]) + "\\n")
ending = workdir / (name + ".ending")
deadline = time.monotonic() + 120
while not ending.exists():
    if time.monotonic() > deadline or (workdir / "over").exists():
        raise SystemExit("the test is over")
    time.sleep(0.05)
end = json.loads(ending.read_text())
ending.unlink()
print(end["stdout"], flush=True)
print(end["stderr"], file=sys.stderr, flush=True)
raise SystemExit(end["code"])
"""


def _turn(text: str) -> str:
    return json.dumps({"type": "turn_end", "message": {"content": [{"text": text}]}})


class LaneHost:
    """The gateways, lane runs and chats on one temporary home."""

    def __init__(self, host, tmp_path: Path):
        self.host = host
        self._chats = tmp_path / "chats.jsonl"
        self.workdir = tmp_path / "work"
        self.workdir.mkdir()
        self._omp = tmp_path / "bin" / "omp"
        self._omp.write_text(_OMP.format(python=sys.executable))
        self._omp.chmod(0o755)
        self.configure()

    def configure(self, home: Path | None = None, **lane) -> None:
        home = home or self.host.home
        secrets = home / "omp.env"
        secrets.write_text("LITELLM_API_KEY=test\n")
        config = {"delegation": {
            "omp": {"binary": str(self._omp), "secrets_file": str(secrets)},
            "lanes": {"backend_dev": {"models": ["provider/model"], **lane}}}}
        (home / "config.yaml").write_text(json.dumps(config))

    def gateway(self, *, serving: bool = True, **serve) -> GatewayProcess:
        """A gateway that has started: it recovered its processes and, if *serving*, its chats."""
        gateway = self.host.gateway()
        gateway.call("recover")
        if serving:
            gateway.call("serve_chats", log=str(self._chats), **serve)
        return gateway

    def dispatch(self, gateway: GatewayProcess, task: str, **kwargs) -> str:
        """Id of the delegation *gateway* started for *task*, once its run is going."""
        before = len(self.launches(task))
        reply = gateway.call("dispatch_lane", task=task, workdir=str(self.workdir), **kwargs)
        assert reply["status"] == "dispatched"
        _wait_until(lambda: len(self.launches(task)) > before)
        return reply["delegation_id"]

    def launches(self, task: str) -> list[tuple[str, bool]]:
        """``(model, whether it continued an earlier session)`` of every process started for *task*."""
        return [(model, resumed) for _pid, model, resumed, _at in self._launched(task.split()[-1])]

    def resumed_at(self, task: str, count: int) -> float:
        """When the run of *task* went on for the *count*-th time; waits for it."""
        _wait_until(lambda: len(self.launches(task)) > count)
        return self._launched(task.split()[-1])[count][3]

    def _launched(self, name: str) -> list[list]:
        path = self.workdir / f"{name}.launches"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def end(self, task: str, report: str = "", *, stdout: str = "", stderr: str = "", code: int = 0) -> None:
        """End the current process of *task* and wait until its wrapper is gone too."""
        name = task.split()[-1]
        pid = self._launched(name)[-1][0]
        ending = self.workdir / f"{name}.ending"
        draft = ending.with_suffix(".draft")
        draft.write_text(json.dumps({"stdout": stdout or (_turn(report) if report else ""), "stderr": stderr, "code": code}))
        wrapper = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        draft.rename(ending)
        _wait_until(lambda: get_process_start_time(pid) is None and get_process_start_time(wrapper) is None)

    def chats(self) -> list[dict]:
        """Everything any chat got from any gateway: turns started by results, and messages."""
        return [json.loads(line) for line in self._chats.read_text().splitlines()] if self._chats.exists() else []

    def only_delivery(self) -> dict:
        """The one thing the chats got, after leaving a second one the time to show up."""
        _wait_until(self.chats)
        time.sleep(4)
        delivered, = self.chats()
        assert delivered["kind"] == "turn"
        return delivered

    def state(self, delegation_id: str, home: Path | None = None) -> tuple[str, str]:
        return self._row(delegation_id, "state, delivery_state", home)

    def owner(self, delegation_id: str) -> int:
        return self._row(delegation_id, "owner_pid")[0]

    def unit(self, delegation_id: str) -> str:
        return self._run(delegation_id)["unit"]

    def stop_unit(self, delegation_id: str) -> None:
        """End the whole unit from outside, as an operator does."""
        systemctl = self.host.home.parent / "bin" / "systemctl"  # the stand-in, by its full path
        subprocess.run([systemctl, "stop", self.unit(delegation_id)], check=True)

    def listed_run(self) -> dict:
        """The entry of the only run. It is written after everything else a gateway notes of a launch."""
        _wait_until(self.host.entries)
        entry, = self.host.entries()
        return entry

    def forget_run(self, delegation_id: str) -> None:
        """Leave of the delegation and its process what the previous version recorded."""
        entry = self.listed_run()
        task = json.loads(self._row(delegation_id, "task_json")[0])
        task.pop("detached_run", None)
        self._rewrite_task(delegation_id, task)
        for field in ("output_path", "launcher_pid", "launcher_start_time", "receipt_path"):
            entry.pop(field)
        entry.update(notify_on_complete=True, watcher_interval=5)
        (self.host.home / "processes.json").write_text(json.dumps([entry]))

    def forget_drop(self, delegation_id: str) -> None:
        """Leave of the run what a gateway recorded that did not know of dropped connections."""
        self.listed_run()
        task = json.loads(self._row(delegation_id, "task_json")[0])
        del task["detached_run"]["dropped"]
        self._rewrite_task(delegation_id, task)

    def _run(self, delegation_id: str) -> dict:
        return json.loads(self._row(delegation_id, "task_json")[0]).get("detached_run") or {}

    def _rewrite_task(self, delegation_id: str, task: dict) -> None:
        with sqlite3.connect(self.host.home / "state.db") as db:
            db.execute("UPDATE async_delegations SET task_json=? WHERE delegation_id=?", (json.dumps(task), delegation_id))

    def _row(self, delegation_id: str, columns: str, home: Path | None = None) -> tuple:
        with sqlite3.connect((home or self.host.home) / "state.db") as db:
            return db.execute(f"SELECT {columns} FROM async_delegations WHERE delegation_id=?",
                              (delegation_id,)).fetchone()

    def close(self) -> None:
        (self.workdir / "over").touch()


@pytest.fixture
def lane(host, tmp_path):  # noqa: F811
    lane = LaneHost(host, tmp_path)
    try:
        yield lane
    finally:
        lane.close()


def _receipt(delivered: dict, delegation_id: str) -> str:
    """The delivered text without what differs between two runs of one lane."""
    assert delegation_id in delivered["text"]
    text = delivered["text"].replace(delegation_id, "<id>")
    return re.sub(r"\d+(\.\d+)?s\b|\d\d:\d\d(:\d\d)?", "<time>", text)


_ENDINGS = {
    "succeeded": {"report": "Built the widget."},
    "failed": {"stderr": "disk quota exceeded on /srv", "code": 3},
    "failed-after-a-report": {"report": "Half of it is built.", "stderr": "segmentation fault", "code": 139},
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
    assert lane.launches("widget") == [("provider/model", False)] * 2
    assert lane.host.entries() == []


def test_failed_run_reports_its_exit_code_and_error(lane):
    old = lane.gateway()
    lane.dispatch(old, "Build the widget")
    lane.gateway()
    old.die()
    lane.end("Build the widget", stderr="disk quota exceeded on /srv", code=3)

    text = lane.only_delivery()["text"]
    assert "OMP exited with code 3" in text
    assert "disk quota exceeded on /srv" in text


def test_run_that_ended_between_two_gateways_is_reported_by_the_next_one(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    old.die()
    lane.end("Build the widget", "Built the widget.")

    new = lane.gateway()

    delivered = lane.only_delivery()
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert delegation in delivered["text"]
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False)]


@pytest.mark.parametrize("ends", ["under-the-last-gateway", "between-gateways"])
def test_run_is_reported_once_after_several_restarts(lane, ends):
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    for _restart in range(2):
        successor = lane.gateway()
        gateway.call("stop")
        gateway.die()
        # Without this the next one would take the run over from the first gateway again.
        _wait_until(lambda: lane.owner(delegation) == successor.pid)
        gateway = successor
    if ends == "between-gateways":
        gateway.die()
        lane.end("Build the widget", "Built the widget.")
        gateway = lane.gateway()
    else:
        lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == gateway.pid
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False)]


def test_live_predecessor_reports_the_run_it_still_waits_for(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    lane.gateway()
    looks_until = time.monotonic() + 6  # the successor starts to look for runs after 3s
    while time.monotonic() < looks_until:
        assert lane.owner(delegation) == old.pid
        time.sleep(0.05)
    lane.end("Build the widget", "Built the widget.")

    assert lane.only_delivery()["gateway"] == old.pid
    assert lane.state(delegation) == ("completed", "delivered")


def test_result_its_predecessor_recorded_but_never_delivered_is_reported(lane):
    old = lane.gateway(serving=False)
    delegation = lane.dispatch(old, "Build the widget")
    new = lane.gateway()
    lane.end("Build the widget", "Built the widget.")
    _wait_until(lambda: lane.state(delegation)[0] == "completed")
    old.die()

    delivered = lane.only_delivery()
    assert delivered["gateway"] == new.pid
    assert "Built the widget." in delivered["text"]


def test_successor_continues_a_run_that_was_cut_short(lane):
    """The gateway that waits for a run also resumes its session when it ended without an answer."""
    lane.configure(models=["provider/first", "provider/second"])
    old = lane.gateway()
    lane.dispatch(old, "Build the widget")
    old.die()
    lane.end("Build the widget")
    lane.gateway()
    _wait_until(lambda: len(lane.launches("widget")) == 2)
    lane.end("Build the widget", stderr="429 rate limit exceeded", code=1)
    _wait_until(lambda: len(lane.launches("widget")) == 3)
    lane.end("Build the widget", "Built the widget.")

    assert "Built the widget." in lane.only_delivery()["text"]
    assert lane.launches("widget") == [
        ("provider/first", False), ("provider/first", True), ("provider/second", False)]


@pytest.mark.parametrize("report", ["", "Half of it is built."])
def test_run_that_was_killed_is_not_reported_as_finished(lane, report):
    """Nobody recorded an exit code, and systemd forgets a unit it stopped."""
    old = lane.gateway()
    lane.dispatch(old, "Build the widget")
    lane.listed_run()
    new = lane.gateway()
    old.die()
    run, = new.call("running")
    if report:
        stdout, = lane.workdir.glob(".hermes-lane/*/.hermes-harness.stdout")
        stdout.write_text(_turn(report))
    new.call("kill", session_id=run)

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text
    assert "exit code" in text
    assert report in text
    assert lane.launches("widget") == [("provider/model", False)]


def test_two_runs_in_one_directory_each_report_their_own_result(lane):
    old = lane.gateway()
    widget = lane.dispatch(old, "Build the widget", chat="1")
    gadget = lane.dispatch(old, "Build the gadget", chat="2")
    lane.gateway()
    old.die()
    lane.end("Build the widget", "Built the widget.")
    lane.end("Build the gadget", stderr="no gadget today", code=4)

    _wait_until(lambda: len(lane.chats()) == 2)
    texts = {delivered["chat"]: delivered["text"] for delivered in lane.chats()}
    assert widget in texts["1"] and "Built the widget." in texts["1"]
    assert gadget in texts["2"] and "OMP exited with code 4: no gadget today" in texts["2"]


def test_served_profiles_run_is_reported_in_its_own_chat(lane):
    alpha = lane.host.home / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    lane.configure(alpha)
    old = lane.gateway(profiles=["alpha"])
    lane.dispatch(old, "Build the widget", chat="1")
    of_alpha = lane.dispatch(old, "Build the gadget", chat="2", home=str(alpha))
    lane.gateway(profiles=["alpha"])
    old.die()
    lane.end("Build the widget", "Built the widget.")
    lane.end("Build the gadget", "Built the gadget.")

    _wait_until(lambda: len(lane.chats()) == 2)
    time.sleep(4)
    texts = {(d["profile"], d["chat"]): d["text"] for d in lane.chats()}
    assert len(lane.chats()) == 2
    assert "Built the widget." in texts["default", "1"]
    assert "Built the gadget." in texts["alpha", "2"]
    assert lane.state(of_alpha, alpha) == ("completed", "delivered")


@pytest.mark.parametrize("reply, verdict", [
    ("APPROVED", "(review: approved)"), ("BLOCKED: no tests were run", "no tests were run")])
def test_successor_has_the_finished_run_reviewed(lane, reply, verdict):
    lane.configure(reviewer={"provider": "custom:litellm", "model": "grok-4.6"})
    old = lane.gateway()
    lane.dispatch(old, "Build the widget")
    lane.gateway(reviewer_reply=reply)
    old.die()
    lane.end("Build the widget", "Built the widget.")

    text = lane.only_delivery()["text"]
    assert verdict in text
    assert "Built the widget." in text


def test_run_the_previous_version_dispatched_is_still_reported_as_unknown(lane):
    """It recorded neither the run nor where its result is, only that a delegation is running."""
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    lane.forget_run(delegation)
    old.die()
    lane.end("Build the widget", "Built the widget.")

    lane.gateway()

    _wait_until(lambda: any(delegation in d["text"] for d in lane.chats()))
    text, = [d["text"] for d in lane.chats() if delegation in d["text"]]
    assert "outcome unknown" in text
