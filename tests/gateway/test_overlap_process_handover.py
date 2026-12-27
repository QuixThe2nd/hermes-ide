"""A gateway that closes after an overlap restart leaves its successor's processes alone.

2026-12-25 incident: a successor adopted a detached coding run and a background terminal
process from the shared checkpoint. Fifteen minutes later the old gateway finished draining
and its final cleanup killed both, because it still tracked them from its own recovery.

Every gateway here is a real process with its own registry on one temporary home.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from gateway.overlap_registry import OverlapSuccessorRegistry
from gateway.status import get_process_start_time
from tests.gateway.overlap_gateway_process import GatewayProcess

pytestmark = pytest.mark.platforms("linux")

_DEAD_PID = 2**22 + 1  # above the kernel's largest pid
_HARNESS_UNIT = "hermes-harness-overlap-handover-test.service"


class Host:
    """One Hermes home, the gateways serving it and the processes they track."""

    def __init__(self, tmp_path: Path):
        self.home = tmp_path / ".hermes"
        self.home.mkdir()
        self.systemctl_log = tmp_path / "systemctl.log"
        self.systemctl_hold = tmp_path / "systemctl.hold"
        self.systemctl_down = tmp_path / "systemctl.down"
        self._units = tmp_path / "units"
        self._units.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        # No test may reach the machine's own systemd. This one knows only the units started through it.
        fakes = {
            "systemctl": (
                f'echo "$*" >> "{self.systemctl_log}"\n'
                f'while [ -e "{self.systemctl_hold}" ]; do sleep 0.05; done\n'
                f'[ -e "{self.systemctl_down}" ] && {{ echo "Failed to connect to bus" >&2; exit 1; }}\n'
                '[ "$1" = --user ] && shift\n'
                f'pid=$(cat "{self._units}/$2" 2>/dev/null) && kill -0 "$pid" 2>/dev/null || pid=\n'
                'case "$1" in\n'
                '  show) if [ "$pid" ]; then state="loaded active"; else state="not-found inactive"; fi\n'
                '    printf "LoadState=%s\\nActiveState=%s\\n" $state\n'
                '    printf "MainPID=%d\\nExecMainPID=%d\\nExecMainStatus=0\\n" "${pid:-0}" "${pid:-0}" ;;\n'
                # Like the real one it ends the whole unit, not only its main process.
                '  stop) [ "$pid" ] || { echo "Unit $2 not loaded." >&2; exit 5; }; kill -- "-$pid" ;;\n'
                'esac\n'),
            "systemd-run": (
                'out=/dev/null err=/dev/null\n'
                'while [ "$1" != -- ]; do case "$1" in\n'
                '  --unit=*) unit=${1#--unit=} ;;\n'
                '  --working-directory=*) cd "${1#*=}" || exit 1 ;;\n'
                '  --property=StandardOutput=file:*) out=${1#*=file:} ;;\n'
                '  --property=StandardError=file:*) err=${1#*=file:} ;;\n'
                'esac; shift; done; shift\n'
                'setsid "$@" </dev/null >>"$out" 2>>"$err" &\n'
                f'echo $! > "{self._units}/$unit"\n'),
        }
        for name, script in fakes.items():
            (bin_dir / name).write_text("#!/bin/sh\n" + script)
            (bin_dir / name).chmod(0o755)
        self.env = {
            **{k: v for k, v in os.environ.items() if k not in ("INVOCATION_ID", "NOTIFY_SOCKET", "WATCHDOG_USEC")},
            # HOME too: the hub's state file is found from the native home.
            "HOME": str(tmp_path), "HERMES_HOME": str(self.home), "PATH": f"{bin_dir}:{os.environ['PATH']}",
        }
        self._gateways: list[GatewayProcess] = []
        self._outside: list[subprocess.Popen] = []
        self._spawned: list[tuple[int, int | None]] = []

    def gateway(self) -> GatewayProcess:
        self._gateways.append(GatewayProcess(self.env))
        return self._gateways[-1]

    def spawn(self, gateway: GatewayProcess) -> dict:
        """A background process *gateway* starts itself."""
        own = gateway.call("spawn", command="sleep 600")
        self._spawned.append((own["pid"], get_process_start_time(own["pid"])))
        return own

    def lane_harness(self, gateway: GatewayProcess) -> int:
        """Pid of a coding run *gateway* started as a background lane in its own service."""
        assert gateway.call("run_lane", workdir=str(self.home)) == "dispatched"
        _wait_until(self.entries)
        return self.entries()[0]["pid"]

    def _outside_process(self) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)
        self._outside.append(proc)
        return proc

    def running_process(self, session_id: str, home: Path | None = None, **fields) -> subprocess.Popen:
        """A live process the checkpoint already lists, as a gateway that is gone left it."""
        proc = self._outside_process()
        self.list_entry(home, session_id=session_id, command="long job", pid=proc.pid, pid_scope="host",
                        host_start_time=get_process_start_time(proc.pid), **fields)
        return proc

    def running_unit(self, session_id: str = "", home: Path | None = None, unit: str = _HARNESS_UNIT,
                     pid: int | None = None) -> subprocess.Popen:
        """The main process of a live *unit*. With a *session_id* the checkpoint lists the unit, but
        *pid* instead of that process, so only systemd can tell that it still runs."""
        proc = self._outside_process()
        (self._units / unit).write_text(str(proc.pid))
        if session_id:
            self.list_entry(home, session_id=session_id, command="run", pid=pid, pid_scope="host", systemd_unit=unit)
        return proc

    def list_entry(self, home: Path | None = None, **entry) -> None:
        path = (home or self.home) / "processes.json"
        path.write_text(json.dumps([*self.entries(home), entry]))

    def entries(self, home: Path | None = None) -> list[dict]:
        path = (home or self.home) / "processes.json"
        return json.loads(path.read_text()) if path.exists() else []

    def listed(self, home: Path | None = None) -> set[str]:
        return {entry["session_id"] for entry in self.entries(home)}

    def owners(self, home: Path | None = None) -> dict[str, int | None]:
        """Pid of the gateway each entry is stamped with."""
        return {entry["session_id"]: entry.get("owner_pid") for entry in self.entries(home)}

    def rewrite_entries(self, **fields) -> None:
        entries = [{**entry, **fields} for entry in self.entries()]
        (self.home / "processes.json").write_text(json.dumps(entries))

    def record_successor(self, gateway: GatewayProcess, *, attached: bool) -> None:
        """What the hub writes when it spawns *gateway* and once that gateway connects."""
        state_path = Path(gateway.call("hub_state_path"))
        hub = OverlapSuccessorRegistry(state_path=state_path)
        hub.record_spawn(gateway.pid, str(self.home), os.getpid())
        if attached:
            hub.attach(pid=gateway.pid, start_time=get_process_start_time(gateway.pid),
                       gateway_home=str(self.home), generation_id="g")

    def stopped_units(self) -> list[str]:
        calls = self.systemctl_log.read_text().splitlines() if self.systemctl_log.exists() else []
        return [call for call in calls if "stop" in call.split()]

    def close(self) -> None:
        self.systemctl_hold.unlink(missing_ok=True)
        # While its gateway lives, a process is still in the test's own tree and may be signalled.
        for pid, start_time in self._spawned:
            if start_time is not None and get_process_start_time(pid) == start_time:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
        for gateway in self._gateways:
            gateway.die()
        for proc in self._outside:
            proc.kill()
            proc.wait(timeout=30)


@pytest.fixture
def host(tmp_path):
    host = Host(tmp_path)
    try:
        yield host
    finally:
        host.close()


def _alive(*procs: subprocess.Popen) -> list[bool]:
    return [proc.poll() is None for proc in procs]


def _wait_until(condition, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


@pytest.mark.parametrize("drain_times_out", [False, True], ids=["drained", "drain-timeout"])
@pytest.mark.parametrize("phased", [False, True], ids=["live", "phased"])
def test_closing_gateway_leaves_what_its_successor_adopted(host, phased, drain_times_out):
    job = host.running_process("proc_job")
    harness = host.running_process("proc_harness", systemd_unit=_HARNESS_UNIT)
    old, new = host.gateway(), host.gateway()
    assert old.call("recover") == 2
    assert new.call("recover") == 2

    old.call("stop", phased=phased, drain_times_out=drain_times_out)

    assert _alive(job, harness) == [True, True]
    assert host.stopped_units() == []
    assert host.listed() == {"proc_job", "proc_harness"}
    assert new.call("running") == ["proc_harness", "proc_job"]


def test_closing_gateway_leaves_what_a_starting_successor_can_still_adopt(host):
    job = host.running_process("proc_job")
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    host.record_successor(new, attached=False)

    old.call("stop")
    old.call("write_checkpoint")

    assert _alive(job) == [True]
    assert new.call("recover") == 1
    assert new.call("running") == ["proc_job"]


def test_successor_in_the_middle_of_recovery_keeps_its_processes(host):
    """Recovery asks systemd about each entry, which can take long enough for the old gateway to close."""
    host.list_entry(session_id="proc_gone", command="run", pid=_DEAD_PID, pid_scope="host", host_start_time=1,
                    systemd_unit=_HARNESS_UNIT)
    job = host.running_process("proc_job")
    old, new = host.gateway(), host.gateway()
    host.systemctl_down.touch()  # so the old gateway leaves proc_gone for the successor to ask about
    old.call("recover")
    host.systemctl_down.unlink()
    host.systemctl_log.unlink()
    host.systemctl_hold.touch()
    new.send("recover")
    _wait_until(host.systemctl_log.exists)

    old.call("stop")
    host.systemctl_hold.unlink()

    assert new.reply() == 1
    assert _alive(job) == [True]
    assert new.call("running") == ["proc_job"]
    assert "proc_job" in host.listed()


def test_every_draining_gateway_in_a_chain_leaves_the_newest_ones_processes(host):
    job = host.running_process("proc_job")
    chain = [host.gateway() for _ in range(3)]
    for gateway in chain:
        assert gateway.call("recover") == 1
    first, second, newest = chain

    second.call("stop")
    first.call("stop")
    assert _alive(job) == [True]
    assert host.listed() == {"proc_job"}
    assert newest.call("running") == ["proc_job"]

    newest.call("stop")
    assert _alive(job) == [False]
    assert host.listed() == set()


@pytest.mark.parametrize("drain_times_out", [False, True], ids=["drained", "drain-timeout"])
@pytest.mark.parametrize("successor", ["none", "dead", "pid-reused", "attached-without-it"])
def test_closing_gateway_still_kills_what_nobody_can_take_over(host, successor, drain_times_out):
    job = host.running_process("proc_job")
    old = host.gateway()
    old.call("recover")
    own = host.spawn(old)
    if successor != "none":
        new = host.gateway()
        if successor == "attached-without-it":
            # It took over before these were started and will not read the checkpoint again.
            host.record_successor(new, attached=True)
        else:
            new.call("recover")
        if successor == "dead":
            new.die()
        elif successor == "pid-reused":
            host.rewrite_entries(owner_start_time=1)

    old.call("stop", drain_times_out=drain_times_out)

    assert _alive(job) == [False]
    assert get_process_start_time(own["pid"]) is None
    assert host.listed() == set()


def test_closing_gateway_kills_what_a_starting_successor_would_refuse_to_adopt(host):
    """Recovery rejects an entry whose recorded start time is not the live process's."""
    job = host.running_process("proc_job")
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    host.record_successor(new, attached=False)
    host.rewrite_entries(host_start_time=1)

    old.call("stop")

    assert _alive(job) == [False]
    assert host.listed() == set()


def test_gateway_leaves_a_live_cli_sessions_process_to_it(host):
    """CLI sessions list their processes in the same file, for a gateway to recover once they are gone."""
    cli, gateway = host.gateway(), host.gateway()
    own = host.spawn(cli)

    assert gateway.call("recover") == 0
    gateway.call("stop")
    assert get_process_start_time(own["pid"]) is not None
    assert host.listed() == {own["id"]}

    cli.die()
    successor = host.gateway()
    assert successor.call("recover") == 1
    successor.call("stop")
    _wait_until(lambda: get_process_start_time(own["pid"]) is None)


def test_interrupting_delegations_leaves_a_lane_harness_the_successor_adopted(host):
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    harness = host.lane_harness(old)
    assert new.call("recover") == 1

    assert old.call("interrupt_all") == 1
    old.call("stop", drain_times_out=True)

    assert get_process_start_time(harness) is not None
    assert host.stopped_units() == []
    assert len(new.call("running")) == 1

    # With no successor of its own, a plain stop still ends the run.
    new.call("stop")
    _wait_until(lambda: get_process_start_time(harness) is None)


def test_closing_the_old_gateways_agent_does_not_kill_what_the_successor_adopted(host):
    """Both gateways hold an agent for one conversation; the old one closes its agent when it stops."""
    job = host.running_process("proc_job", task_id="default", owner_task_id="conversation")
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    new.call("recover")

    old.call("stop", idle_agent_task="conversation")

    assert _alive(job) == [True]
    assert host.listed() == {"proc_job"}


def test_overlapping_gateways_do_not_overwrite_each_others_checkpoint_entries(host):
    host.running_process("proc_job")
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    new.call("recover")
    of_new, of_old = host.spawn(new)["id"], host.spawn(old)["id"]
    assert host.listed() == {"proc_job", of_new, of_old}

    new.call("write_checkpoint")
    assert host.listed() == {"proc_job", of_new, of_old}

    # The successor ends the adopted process; the old gateway, still tracking it, must not bring it back.
    assert new.call("kill", session_id="proc_job") == "killed"
    old.call("write_checkpoint")
    assert host.listed() == {of_new, of_old}

    old.call("kill", session_id=of_old)
    assert host.listed() == {of_new}


def test_explicit_kills_still_reach_a_process_the_successor_adopted(host):
    by_user = host.running_process("proc_user", task_id="t1")
    by_task = host.running_process("proc_task", task_id="t2")
    old, new = host.gateway(), host.gateway()
    old.call("recover")
    new.call("recover")

    assert old.call("kill", session_id="proc_user") == "killed"
    assert _alive(by_user, by_task) == [False, True]
    assert old.call("kill_all", task_id="t2") == 1
    assert _alive(by_task) == [False]


@pytest.mark.parametrize("successor", ["adopted", "still-starting"])
@pytest.mark.parametrize("phased", [False, True], ids=["live", "phased"])
def test_closing_multiplexer_leaves_a_served_profiles_processes_to_its_successor(host, phased, successor):
    """Every served profile has a checkpoint of its own, listing what its conversations started."""
    alpha = host.home / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "config.yaml").write_text("{}\n")
    job = host.running_process("proc_alpha", home=alpha)
    old, new = host.gateway(), host.gateway()
    assert old.call("start_multiplexer") == ["proc_alpha"]
    if successor == "adopted":
        assert new.call("start_multiplexer") == ["proc_alpha"]
    else:
        host.record_successor(new, attached=False)

    old.call("stop", phased=phased, multiplex=True)

    assert _alive(job) == [True]
    if successor == "still-starting":
        assert new.call("start_multiplexer") == ["proc_alpha"]
    assert new.call("running") == ["proc_alpha"]

    new.call("stop", phased=phased, multiplex=True)
    assert _alive(job) == [False]
