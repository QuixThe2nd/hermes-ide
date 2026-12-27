"""A recovered detached process that is no delegation reports the exit code and output it left on disk.

Every gateway here is a real process, and every run a real child of a fake systemd.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from gateway.status import get_process_start_time
from tests.gateway.test_overlap_lane_result import lane  # noqa: F401 (fixture)
from tests.gateway.test_overlap_process_handover import (  # noqa: F401 (host is a fixture)
    _HARNESS_UNIT, _alive, _wait_until, host)

pytestmark = pytest.mark.platforms("linux")

# Ends once the file named by its argument exists.
_RUN = """
import sys, time
from pathlib import Path
print("compiling")
print("3 tests failed", flush=True)
deadline = time.monotonic() + 120
while not Path(sys.argv[1]).exists() and time.monotonic() < deadline:
    time.sleep(0.05)
sys.exit({code})
"""


def _waiting_gateway(lane, code: int, home: str = "") -> tuple:  # noqa: F811
    """A gateway with a turn that waits for a run, and the pid of that run, which will exit with *code*."""
    gateway = lane.gateway()
    over = lane.workdir / "over"  # the lane fixture creates it too, at teardown
    gateway.call("run_inline_harness", argv=[sys.executable, "-c", _RUN.format(code=code), str(over)],
                 workdir=str(lane.workdir), home=home)
    listed_in = Path(home) if home else None
    _wait_until(lambda: lane.host.entries(listed_in))
    return gateway, lane.host.entries(listed_in)[0]["pid"]


@pytest.mark.parametrize("ends", ["under-the-successor", "between-gateways"])
@pytest.mark.parametrize("code", [0, 7])
def test_recovered_process_reports_its_recorded_exit_code_and_output(lane, ends, code):  # noqa: F811
    old, wrapper = _waiting_gateway(lane, code)
    old.die()
    if ends == "under-the-successor":
        lane.gateway()
        assert get_process_start_time(wrapper) is not None
    (lane.workdir / "over").touch()
    _wait_until(lambda: get_process_start_time(wrapper) is None)
    if ends == "between-gateways":
        lane.gateway()

    text = lane.only_delivery()["text"]
    assert f"exit code {code}" in text
    assert "3 tests failed" in text


def test_only_the_gateway_whose_turn_waits_for_a_run_reports_it(lane):  # noqa: F811
    old, wrapper = _waiting_gateway(lane, code=0)
    lane.gateway().die()
    newest = lane.gateway()
    (lane.workdir / "over").touch()
    _wait_until(lambda: get_process_start_time(wrapper) is None)

    _wait_until(lambda: not newest.call("running"))  # it did notice the end
    time.sleep(4)
    assert lane.chats() == []
    assert get_process_start_time(old.pid) is not None


@pytest.mark.parametrize("profile", ["", "alpha"])
def test_run_its_launching_gateway_reported_is_not_reported_by_a_later_one(lane, profile):  # noqa: F811
    alpha = lane.host.home / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    lane.configure(alpha)

    def successor():
        gateway = lane.host.gateway()
        gateway.call("start_multiplexer")
        gateway.call("serve_chats", log=str(lane.workdir.parent / "chats.jsonl"), profiles=["alpha"])
        return gateway

    old, _wrapper = _waiting_gateway(lane, code=0, home=str(alpha) if profile else "")
    successor().die()  # its claim keeps the run listed after the first gateway is done with it
    (lane.workdir / "over").touch()
    _wait_until(lambda: not old.call("running"))
    old.die()
    assert lane.host.entries(alpha if profile else None)
    newest = successor()

    _wait_until(lambda: not newest.call("running"))
    time.sleep(4)
    assert lane.chats() == []


def test_run_its_closing_gateway_no_longer_waits_for_is_reported_by_the_successor(lane):  # noqa: F811
    """Its turn is over by then, although the process still lives when the run ends."""
    old, wrapper = _waiting_gateway(lane, code=0)
    new = lane.gateway()
    old.call("stop")
    (lane.workdir / "over").touch()
    _wait_until(lambda: get_process_start_time(wrapper) is None)
    time.sleep(2)  # the successor looks every 0.5s
    old.die()

    delivered = lane.only_delivery()
    assert delivered["gateway"] == new.pid
    assert "exit code 0" in delivered["text"]
    assert "3 tests failed" in delivered["text"]



def test_recovered_process_without_a_recorded_code_has_an_unknown_one(lane):  # noqa: F811
    """Also how an entry of the previous version looks, which does not say where the output is."""
    run = lane.host.running_unit()
    lane.host.list_entry(session_id="proc_run", command="run", pid=run.pid, pid_scope="host", started_at=time.time(),
                         host_start_time=get_process_start_time(run.pid), systemd_unit=_HARNESS_UNIT,
                         notify_on_complete=True, watcher_interval=1, session_key="agent:main:discord:dm:123",
                         watcher_platform="discord", watcher_chat_id="123")
    lane.gateway()
    assert _alive(run) == [True]
    run.kill()
    run.wait(timeout=30)

    text = lane.only_delivery()["text"]
    assert "exit code None" in text
