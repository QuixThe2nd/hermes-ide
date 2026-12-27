"""A systemd status query that failed must never look like a harness that ended.

``systemctl`` and ``systemd-run`` are replaced at the ``subprocess.run`` boundary by a pair of
managers that can be told to time out, fail to start, or exit nonzero.
"""

import errno
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import tools.agent_cli_runner as runner
import tools.delegate_tool_omp as omp
import tools.harness_persist as hp
from tools.process_registry import ProcessRegistry

pytestmark = pytest.mark.platforms("linux")

UNIT = "hermes-harness-under-test.service"
LAUNCHED = "hermes-harness-launched-by-test.service"
NO_SUCH_PID = 2**22 + 7  # above the kernel's PID_MAX_LIMIT: never a process a test could signal
FAILURES = ("timeout", "oserror", "nonzero")
COLLECTED = {
    "LoadState": "not-found", "ActiveState": "inactive",
    "MainPID": "0", "ExecMainPID": "0", "ExecMainStatus": "0",
}


def _running(pid=NO_SUCH_PID):
    return {
        "LoadState": "loaded", "ActiveState": "active",
        "MainPID": str(pid), "ExecMainPID": str(pid), "ExecMainStatus": "0",
    }


def _exited(status):
    return {**_running(), "ActiveState": "failed" if status else "inactive", "MainPID": "0",
            "ExecMainStatus": str(status)}


QUEUED = {**_running(0), "ActiveState": "inactive"}


class Clock:
    """Time that only passes when the code under test sleeps or waits for an answer."""

    def __init__(self):
        self.now = 1000.0
        self.events = []

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds
        for event in [e for e in self.events if e[0] <= self.now]:
            self.events.remove(event)
            event[1]()

    def at(self, seconds, action):
        self.events.append((self.now + seconds, action))


class Systemd:
    """The system and user managers, each knowing only its own units."""

    def __init__(self):
        self.units = {"system": {}, "user": {}}
        # Per manager: failures for the next queries; a manager in ``down`` fails every query.
        self.failures = {"system": [], "user": []}
        self.down = {}
        self.then = None  # runs once, after the queued failures were used up and answered past
        self.stopped = []
        self.outputs = {}  # stdout file of each launched unit
        self.wrappers = {}  # what each launched unit executes
        self.busy = False  # systemd-run times out, with the start of its unit only queued
        self.clock = None
        self._lock = threading.Lock()

    def run(self, cmd, **kwargs):
        name = Path(cmd[0]).name
        if name == "systemd-run":
            unit = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--unit="))
            self.units["system"][unit] = _running()
            self.outputs[unit] = Path(next(
                arg.split("=file:", 1)[1] for arg in cmd if arg.startswith("--property=StandardOutput=")))
            self.wrappers[unit] = cmd[cmd.index("--") + 1:]
            if self.busy:
                self.units["system"][unit] = QUEUED
                self.clock.sleep(kwargs["timeout"])
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert name == "systemctl", cmd
        manager = "user" if "--user" in cmd else "system"
        with self._lock:
            return (self._stop if "stop" in cmd else self._show)(manager, cmd, kwargs)

    def start(self, unit, state=None):
        """Really execute the wrapper of *unit*, to its end. Returns its exit status."""
        self.units["system"][unit] = state or _running()
        return subprocess.Popen(self.wrappers[unit], stdin=subprocess.DEVNULL).wait(timeout=30)

    def _stop(self, manager, cmd, kwargs):
        if self.units[manager].pop(cmd[-1], None) is None:
            return subprocess.CompletedProcess(cmd, 5, b"", f"Unit {cmd[-1]} not loaded.".encode())
        self.stopped.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def _show(self, manager, cmd, kwargs):
        failure = self.failures[manager].pop(0) if self.failures[manager] else self.down.get(manager)
        if failure == "timeout":
            if self.clock:
                self.clock.sleep(kwargs["timeout"])
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if failure == "oserror":
            raise OSError("Resource temporarily unavailable")
        if failure == "nonzero":
            return subprocess.CompletedProcess(cmd, 1, "", "Failed to connect to bus")
        if manager == "system" and self.then and not self.failures[manager]:
            then, self.then = self.then, None
            then()
        state = self.units[manager].get(cmd[cmd.index("show") + 1], COLLECTED)
        wanted = [p for flag, arg in zip(cmd, cmd[1:]) if flag == "-p" for p in arg.split(",")]
        lines = [state[p] if "--value" in cmd else f"{p}={state[p]}" for p in wanted]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(lines) + "\n", "")


@pytest.fixture
def systemd(monkeypatch):
    fake = Systemd()
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
    monkeypatch.setattr(hp, "caller_killed_service_cgroup", lambda: "/system.slice/gateway.service")
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: "/system.slice/gateway.service")
    monkeypatch.setattr(
        "tools.process_registry.systemd_user_bus_env",
        lambda base_env=None: {**(base_env or os.environ), "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"},
    )
    return fake


@pytest.fixture
def clock(systemd, monkeypatch):
    systemd.clock = Clock()
    monkeypatch.setattr(hp, "time", systemd.clock)
    return systemd.clock


def _main_pid(unit=UNIT):
    try:
        return hp.active_service_main_pid(unit)
    except RuntimeError:
        return "unknown"


# --- the query -------------------------------------------------------------


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("owner", ["system", "user"])
def test_failed_query_is_not_reported_as_an_ended_unit(systemd, owner, failure):
    systemd.units[owner][UNIT] = _running()
    systemd.failures[owner] = [failure]

    assert _main_pid() == "unknown"
    assert _main_pid() == NO_SUCH_PID


@pytest.mark.parametrize("other_failure", [None, *FAILURES])
@pytest.mark.parametrize("owner,other", [("system", "user"), ("user", "system")])
def test_running_unit_is_found_whatever_the_other_manager_says(systemd, owner, other, other_failure):
    systemd.units[owner][UNIT] = _running()
    systemd.down[other] = other_failure

    assert _main_pid() == NO_SUCH_PID


@pytest.mark.parametrize("state", [_exited(0), _exited(3), None])
def test_ended_unit_has_no_main_pid(systemd, state):
    if state:
        systemd.units["system"][UNIT] = state

    assert _main_pid() is None


def test_collected_unit_has_ended_on_a_host_without_a_user_manager(systemd, clock, monkeypatch):
    monkeypatch.setattr("tools.process_registry.systemd_user_bus_env", lambda base_env=None: {})
    systemd.down["user"] = "nonzero"

    assert _main_pid() is None
    assert hp.wait_service(UNIT) == 0


# --- wait_service ----------------------------------------------------------


@pytest.mark.parametrize("failure", FAILURES)
def test_wait_outlasts_a_failed_query_and_returns_the_real_status(systemd, clock, failure):
    systemd.units["system"][UNIT] = _running()
    systemd.failures["system"] = [failure]
    started = clock.now
    clock.at(60, lambda: systemd.units["system"].update({UNIT: _exited(3)}))

    assert hp.wait_service(UNIT) == 3
    assert clock.now - started >= 60


def test_wait_does_not_give_up_while_no_manager_answers(systemd, clock):
    systemd.units["system"][UNIT] = _running()
    systemd.down = {"system": "timeout", "user": "timeout"}
    clock.at(120, systemd.down.clear)
    clock.at(180, lambda: systemd.units["system"].update({UNIT: _exited(3)}))

    assert hp.wait_service(UNIT) == 3


def test_wait_returns_promptly_for_a_collected_unit(systemd, clock):
    started = clock.now

    assert hp.wait_service(UNIT) == 0
    assert clock.now - started < 1


@pytest.mark.parametrize("timeout_seconds", [0.5, 30])
def test_wait_timeout_stops_a_unit_whose_state_is_unknown(systemd, clock, timeout_seconds):
    systemd.units["system"][UNIT] = _running()
    systemd.down = {"system": "timeout", "user": "timeout"}
    started = clock.now

    with pytest.raises(subprocess.TimeoutExpired):
        hp.wait_service(UNIT, timeout_seconds=timeout_seconds)
    assert systemd.stopped == [UNIT]
    assert clock.now - started < timeout_seconds + 3


# --- launch ----------------------------------------------------------------


def _launch(tmp_path, argv=("agent",), unit=LAUNCHED):
    return hp.launch_detached_service(
        list(argv), cwd=str(tmp_path), env={}, unit=unit,
        stdout_path=tmp_path / "out", stderr_path=tmp_path / "err",
    )


def test_launch_asks_again_when_the_first_query_fails(systemd, clock, tmp_path):
    systemd.failures["system"] = ["timeout"]

    assert _launch(tmp_path)["pid"] == NO_SUCH_PID


def test_launch_does_not_fail_a_started_run_because_no_manager_answers(systemd, clock, tmp_path):
    systemd.down = {"system": "timeout", "user": "timeout"}

    launched = _launch(tmp_path)

    assert (launched["unit"], launched["pid"]) == (LAUNCHED, None)
    assert LAUNCHED in systemd.units["system"]


def test_wait_for_a_launched_unit_does_not_depend_on_the_user_manager(systemd, clock, tmp_path):
    """Collected without a recorded code: only the manager that ran it can still say it ended."""
    _launch(tmp_path)
    systemd.units["system"].clear()
    systemd.down = {"user": "timeout"}
    started = clock.now

    assert hp.wait_service(LAUNCHED) == 0
    assert clock.now - started < 1


def _agent(tmp_path):
    """An agent command that leaves a line for each time it was executed, and exits with 3."""
    return ["/bin/sh", "-c", 'echo ran >> "$0"; exit 3', str(tmp_path / "runs")]


def _runs(tmp_path):
    runs = tmp_path / "runs"
    return len(runs.read_text().splitlines()) if runs.exists() else 0


def _launch_on_a_busy_host(systemd, tmp_path):
    """What a launch whose systemd-run timed out came to: its result, or the text of its error."""
    systemd.busy = True
    try:
        return _launch(tmp_path, _agent(tmp_path)), None
    except RuntimeError as exc:
        return None, str(exc)


def test_launch_does_not_wait_for_the_command_to_begin(systemd, clock, tmp_path):
    started = clock.now

    launched = _launch(tmp_path, _agent(tmp_path))

    assert (launched["unit"], launched["pid"], clock.now) == (LAUNCHED, NO_SUCH_PID, started)
    assert systemd.start(LAUNCHED) == 3
    assert (_runs(tmp_path), hp.recorded_exit_code(tmp_path / "out.code")) == (1, 3)


def test_run_that_starts_after_systemd_run_timed_out_is_tracked(systemd, clock, tmp_path):
    started = clock.now
    clock.at(59, lambda: systemd.start(LAUNCHED))

    launched, error = _launch_on_a_busy_host(systemd, tmp_path)

    assert error is None
    assert (launched["unit"], launched["pid"]) == (LAUNCHED, NO_SUCH_PID)
    assert (_runs(tmp_path), hp.recorded_exit_code(Path(launched["code_path"]))) == (1, 3)
    assert clock.now - started < 65
    assert systemd.stopped == []


@pytest.mark.parametrize("seconds", [10, 59])  # while systemd-run still waits, and after it timed out
def test_run_that_already_ended_when_its_start_is_noticed_is_no_failure(systemd, clock, tmp_path, seconds):
    def run_to_the_end():
        systemd.start(LAUNCHED)
        del systemd.units["system"][LAUNCHED]

    clock.at(seconds, run_to_the_end)

    launched, error = _launch_on_a_busy_host(systemd, tmp_path)

    assert error is None
    assert (launched["unit"], launched["pid"]) == (LAUNCHED, None)
    assert hp.wait_service(LAUNCHED, code_path=Path(launched["code_path"])) == 3
    assert _runs(tmp_path) == 1


def test_late_run_whose_unit_takes_long_to_end_is_no_failure(systemd, clock, tmp_path):
    """The command ended, but systemd still waits for something it left behind: there is no main pid."""
    ending = {**_exited(3), "ActiveState": "deactivating"}
    clock.at(59, lambda: systemd.start(LAUNCHED, ending))

    launched, error = _launch_on_a_busy_host(systemd, tmp_path)

    assert error is None
    assert launched["unit"] == LAUNCHED
    assert hp.wait_service(LAUNCHED, code_path=Path(launched["code_path"])) == 3


@pytest.mark.parametrize("stop_fails", [False, True])
def test_launch_that_was_given_up_can_never_run(systemd, clock, tmp_path, monkeypatch, stop_fails):
    def failing_stop(unit):
        systemd.stopped.append(unit)
        raise OSError("Resource temporarily unavailable")

    if stop_fails:
        monkeypatch.setattr("tools.process_registry._stop_systemd_unit", failing_stop)
    started = clock.now

    launched, error = _launch_on_a_busy_host(systemd, tmp_path)
    gave_up_after = clock.now - started
    status = systemd.start(LAUNCHED)  # systemd gets to it after all

    assert launched is None
    assert _runs(tmp_path) == 0
    assert status != 0
    assert not (tmp_path / "out.code").exists()
    assert systemd.stopped == [LAUNCHED]
    assert LAUNCHED in error and "120 seconds" in error
    assert "may still start" not in error
    assert 120 <= gave_up_after < 125


def _launch_without_a_claim(systemd, tmp_path, monkeypatch):
    """The error of a launch that cannot create its claim file. The wrapper, another process, still can."""
    touch = Path.touch

    def on_a_full_disk(path, *args, **kwargs):
        if path.suffix == ".claim":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", on_a_full_disk)
    try:
        return _launch_on_a_busy_host(systemd, tmp_path)[1]
    except OSError as exc:
        return repr(exc)  # unlike its text, this leaves out the path, which names the unit


def test_launch_that_was_given_up_without_a_claim_stops_its_unit(systemd, clock, tmp_path, monkeypatch):
    error = _launch_without_a_claim(systemd, tmp_path, monkeypatch)

    assert systemd.stopped == [LAUNCHED]
    assert LAUNCHED in error and "120 seconds" in error
    assert "may still start" not in error


@pytest.mark.parametrize("stop_raises", [False, True])
def test_launch_that_was_neither_claimed_nor_stopped_may_still_start(
        systemd, clock, tmp_path, monkeypatch, stop_raises):
    def failing_stop(unit):
        systemd.stopped.append(unit)
        if stop_raises:
            raise OSError("Resource temporarily unavailable")
        return False

    monkeypatch.setattr("tools.process_registry._stop_systemd_unit", failing_stop)

    error = _launch_without_a_claim(systemd, tmp_path, monkeypatch)
    systemd.start(LAUNCHED)

    assert _runs(tmp_path) == 1
    assert "may still start" in error
    assert LAUNCHED in error and "120 seconds" in error
    assert systemd.stopped == [LAUNCHED]


def test_unit_that_was_given_up_does_not_take_the_place_of_the_next_launch(systemd, clock, tmp_path):
    """A retry in the same directory writes the wrapper anew, at the path the old unit executes."""
    _launch_on_a_busy_host(systemd, tmp_path)
    systemd.busy = False
    retry = "hermes-harness-launched-again-by-test.service"
    _launch(tmp_path, _agent(tmp_path), unit=retry)

    systemd.start(LAUNCHED)
    assert _runs(tmp_path) == 0
    assert systemd.start(retry) == 3
    assert _runs(tmp_path) == 1


def test_run_that_starts_just_as_the_launcher_gives_up_is_tracked(systemd, clock, tmp_path, monkeypatch):
    """The launcher sees that time is up, and the run starts before the launcher can act on it."""
    limit = clock.now + 120

    def reading():
        now = clock.now
        if now >= limit and not _runs(tmp_path):
            systemd.start(LAUNCHED)
        return now

    monkeypatch.setattr(clock, "monotonic", reading)

    launched, error = _launch_on_a_busy_host(systemd, tmp_path)

    assert error is None
    assert (launched["unit"], launched["pid"]) == (LAUNCHED, NO_SUCH_PID)
    assert (_runs(tmp_path), systemd.stopped) == (1, [])


# --- the omp lane ----------------------------------------------------------


def _run_omp(tmp_path, monkeypatch, timeout_seconds=0):
    monkeypatch.setattr(omp, "register_surviving_harness", lambda **kwargs: "proc_x")
    return omp._run_omp_process(["omp"], tmp_path, {}, timeout_seconds=timeout_seconds)


def _finish_omp(systemd, tmp_path, code):
    (tmp_path / ".hermes-harness.stdout").write_text("final report")
    (tmp_path / ".hermes-harness.stdout.code").write_text(str(code))
    systemd.units["system"].clear()


@pytest.mark.parametrize("code", [0, 3])
def test_omp_run_returns_its_final_output_after_a_failed_query(systemd, clock, tmp_path, monkeypatch, code):
    clock.at(5, lambda: systemd.failures["system"].append("timeout"))
    clock.at(60, lambda: _finish_omp(systemd, tmp_path, code))

    completed = _run_omp(tmp_path, monkeypatch)

    assert (completed.returncode, completed.stdout) == (code, "final report")


def test_finished_omp_run_returns_while_the_managers_stay_silent(systemd, clock, tmp_path, monkeypatch):
    clock.at(5, lambda: systemd.down.update(system="timeout", user="timeout"))
    clock.at(60, lambda: _finish_omp(systemd, tmp_path, 3))

    completed = _run_omp(tmp_path, monkeypatch)

    assert (completed.returncode, completed.stdout) == (3, "final report")


def test_omp_run_that_finishes_just_before_its_timeout_has_not_timed_out(systemd, clock, tmp_path, monkeypatch):
    clock.at(29.9, lambda: _finish_omp(systemd, tmp_path, 0))

    completed = _run_omp(tmp_path, monkeypatch, timeout_seconds=30)

    assert (completed.returncode, completed.stdout) == (0, "final report")


def test_omp_timeout_still_stops_the_unit_while_its_state_is_unknown(systemd, clock, tmp_path, monkeypatch):
    clock.at(5, lambda: systemd.down.update(system="timeout", user="timeout"))

    with pytest.raises(subprocess.TimeoutExpired):
        _run_omp(tmp_path, monkeypatch, timeout_seconds=60)
    assert len(systemd.stopped) == 1


# --- what an omp run leaves behind -----------------------------------------


@pytest.fixture
def registry(tmp_path, monkeypatch):
    fresh = ProcessRegistry()
    monkeypatch.setattr("tools.process_registry.CHECKPOINT_PATH", tmp_path / "procs.json")
    monkeypatch.setattr("tools.process_registry.process_registry", fresh)
    return fresh


def _lane(tmp_path, **spec):
    """One lane run, the way a background delegation starts it."""
    secrets = tmp_path / "omp.env"
    secrets.write_text("LITELLM_API_KEY=test-key\n")
    return omp.run_omp_lane(
        {"mcp": None, **spec}, "task", str(tmp_path), "provider/model",
        omp_config={"secrets_file": str(secrets)}, startup_evidence={})


def _end_lane(systemd, unit, report, code=0):
    """End *unit* with *report*. Without a *code* the whole unit was stopped, its wrapper included."""
    output = systemd.outputs[unit]
    output.write_text(json.dumps({"type": "turn_end", "message": {"content": [{"text": report}]}}))
    if code is not None:
        output.with_name(output.name + ".code").write_text(str(code))
    del systemd.units["system"][unit]


def test_two_lanes_in_one_directory_each_get_their_own_result(systemd, clock, tmp_path, registry):
    results = {}

    def second_lane():
        clock.at(10, lambda: _end_lane(systemd, list(systemd.outputs)[1], "second"))
        results["second"] = _lane(tmp_path)

    clock.at(5, second_lane)
    clock.at(60, lambda: _end_lane(systemd, list(systemd.outputs)[0], "first"))
    results["first"] = _lane(tmp_path)

    assert {name: result["final_report"] for name, result in results.items()} == {
        "first": "first", "second": "second"}


@pytest.mark.parametrize("code", [0, 3])
def test_finished_omp_run_is_no_longer_listed_as_running(systemd, clock, tmp_path, registry, code):
    listed = []
    clock.at(5, lambda: listed.extend(session["status"] for session in registry.list_sessions()))
    clock.at(60, lambda: _finish_omp(systemd, tmp_path, code))

    omp._run_omp_process(["omp"], tmp_path, {}, timeout_seconds=0)

    [session] = registry.list_sessions()
    assert listed == ["running"]
    assert (session["status"], session["exit_code"]) == ("exited", code)
    assert json.loads((tmp_path / "procs.json").read_text()) == []
    assert registry.completion_queue.empty()  # its caller has the result already


def test_omp_run_that_timed_out_is_no_longer_listed_as_running(systemd, clock, tmp_path, registry):
    with pytest.raises(subprocess.TimeoutExpired):
        omp._run_omp_process(["omp"], tmp_path, {}, timeout_seconds=60)

    assert [session["status"] for session in registry.list_sessions()] == ["exited"]
    assert json.loads((tmp_path / "procs.json").read_text()) == []


def test_lane_whose_unit_was_stopped_did_not_succeed(systemd, clock, tmp_path, registry):
    """systemd forgets a stopped unit, and the wrapper died before it could record a code."""
    clock.at(60, lambda: _end_lane(systemd, *systemd.outputs, "half of it is built", code=None))

    result = _lane(tmp_path)

    assert result["success"] is False
    assert "exit code" in result["error"]
    assert result["final_report"] == "half of it is built"
    assert len(systemd.outputs) == 1  # not started again: somebody ended it


def test_goal_lane_whose_driver_was_killed_did_not_succeed(systemd, clock, tmp_path, registry):
    """Its last whole state counts, and no word in it starts the run again or the next model."""
    def kill():
        unit, = systemd.outputs
        output = systemd.outputs[unit]
        state = {"final_report": "half of it", "error": "429 quota", "completed": False, "active": True}
        output.write_text(json.dumps(state) + '\n{"final_report": "half of it and')
        output.with_name(output.name + ".code").write_text("-9")
        del systemd.units["system"][unit]

    clock.at(60, kill)
    result = _lane(tmp_path, goal=True)

    assert (result["success"], result["final_report"]) == (False, "half of it")
    assert "code -9" in result["error"]
    assert result["stopped"] is True and result["quota"] is False
    assert len(systemd.outputs) == 1


# --- run_agent_cli ---------------------------------------------------------


def _run_cli(tmp_path, on_proc, **kwargs):
    error, _path, text, _duration, code = runner.run_agent_cli(
        ["agent"], workdir=str(tmp_path), env={}, log_dir=tmp_path / "logs", run_timestamp="t",
        on_proc=on_proc, **kwargs,
    )
    return error, text, code


def _emit(systemd, unit, text):
    with open(systemd.outputs[unit], "a") as out:
        out.write(text)


def _finish_cli(systemd, unit, code):
    _emit(systemd, unit, "last\n")
    output = systemd.outputs[unit]
    output.with_name(output.name + ".code").write_text(str(code))
    del systemd.units["system"][unit]


def test_two_agent_runs_in_one_directory_each_get_their_own_output(systemd, tmp_path):
    results = {}

    def while_the_first_runs(first):
        _emit(systemd, first.unit, "first\n")
        results["second"] = _run_cli(tmp_path, lambda second: _finish_cli(systemd, second.unit, 3))
        _finish_cli(systemd, first.unit, 0)

    results["first"] = _run_cli(tmp_path, while_the_first_runs)

    assert results == {"first": (None, "first\nlast\n", 0), "second": (None, "last\n", 3)}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("code", [0, 3])
def test_agent_run_survives_failed_queries(systemd, tmp_path, failure, code):
    def on_proc(proc):
        _emit(systemd, proc.unit, "first\n")
        systemd.failures["system"] = [failure] * 8
        systemd.then = lambda: _finish_cli(systemd, proc.unit, code)

    assert _run_cli(tmp_path, on_proc) == (None, "first\nlast\n", code)


def test_finished_agent_run_is_complete_while_the_managers_stay_silent(systemd, tmp_path):
    def on_proc(proc):
        systemd.down = {"system": "timeout", "user": "timeout"}
        threading.Timer(0.5, _finish_cli, (systemd, proc.unit, 0)).start()

    assert _run_cli(tmp_path, on_proc) == (None, "last\n", 0)


@pytest.mark.parametrize("user_manager", [None, *FAILURES])
def test_agent_unit_that_died_without_a_code_ends_the_run(systemd, tmp_path, user_manager):
    systemd.down = {"user": user_manager}
    started = time.monotonic()

    error, _text, code = _run_cli(tmp_path, lambda proc: systemd.units["system"].clear())

    assert (error, code) == (None, None)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("ending,silent_for,limits", [
    ("timeout", 0, {"timeout_seconds": 60}),
    ("stalled", 100, {"stall_watchdog_seconds": 60}),
    (None, 30, {"timeout_seconds": 3600, "stall_watchdog_seconds": 60}),
])
def test_adopted_agent_run_keeps_its_limits(systemd, tmp_path, ending, silent_for, limits):
    log = tmp_path / "run.jsonl"
    log.write_text("first\n")
    os.utime(log, (time.time() - silent_for,) * 2)
    systemd.units["system"][UNIT] = _running()
    systemd.outputs[UNIT] = log
    if ending is None:
        threading.Timer(0.5, _finish_cli, (systemd, UNIT, 0)).start()

    error, _path, text, duration, code = runner.adopt_agent_cli(UNIT, log, started_at=time.time() - 100, **limits)

    assert error == ending
    assert 100 <= duration < 110
    assert systemd.stopped == ([UNIT] if ending else [])
    if ending is None:
        assert (text, code) == ("first\nlast\n", 0)


def test_exit_code_file_that_is_still_being_written_is_not_an_exit(systemd, tmp_path):
    (tmp_path / "out").touch()
    (tmp_path / "out.code").touch()
    systemd.units["system"][UNIT] = _running()
    proc = runner._ServiceProc(NO_SUCH_PID, UNIT, tmp_path / "out")

    assert proc.poll() is None
    (tmp_path / "out.code").write_text("3")
    assert proc.poll() == 3


@pytest.mark.parametrize("reason", ["timeout", "interrupted"])
def test_agent_run_can_be_ended_while_its_state_is_unknown(systemd, tmp_path, monkeypatch, reason):
    monkeypatch.setattr(runner, "_TERMINATE_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(runner, "_check_interrupted", lambda: reason == "interrupted")

    def on_proc(proc):
        _emit(systemd, proc.unit, "first\n")
        systemd.down = {"system": "timeout", "user": "timeout"}

    started = time.monotonic()
    error, text, code = _run_cli(tmp_path, on_proc, timeout_seconds=1)

    assert (error, text) == (reason, "first\n")
    assert code != 0
    assert len(systemd.stopped) == 1
    assert time.monotonic() - started < 20


def test_run_without_a_known_pid_can_still_be_terminated(systemd, tmp_path):
    (tmp_path / "out").touch()
    systemd.units["system"][UNIT] = _running()

    runner._terminate_process(runner._ServiceProc(None, UNIT, tmp_path / "out"))

    assert systemd.stopped == [UNIT]


# --- startup recovery ------------------------------------------------------


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    checkpoint = tmp_path / "procs.json"
    monkeypatch.setattr("tools.process_registry.CHECKPOINT_PATH", checkpoint)

    def recover(entry=None):
        """Start a fresh gateway against the checkpoint file."""
        if entry is not None:
            checkpoint.write_text(json.dumps([entry]))
        registry = ProcessRegistry()
        registry.recover_from_checkpoint()
        return SimpleNamespace(session=registry.get("proc_h"), entries=json.loads(checkpoint.read_text()))

    return recover


def _entry(pid=NO_SUCH_PID):
    return {"session_id": "proc_h", "command": "omp", "pid": pid, "pid_scope": "host",
            "host_start_time": 1, "systemd_unit": UNIT}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("owner", ["system", "user"])
def test_recovery_keeps_a_unit_it_could_not_ask_about(systemd, recovery, owner, failure):
    systemd.units[owner][UNIT] = _running(os.getpid())
    systemd.failures[owner] = [failure]

    first = recovery(_entry())

    assert systemd.stopped == []
    assert first.session is None
    [kept] = first.entries
    assert kept.items() >= _entry().items()
    assert kept["owner_pid"] == os.getpid()
    assert recovery().session.pid == os.getpid()


def test_recovery_adopts_a_unit_registered_before_its_pid_was_known(systemd, recovery):
    systemd.units["system"][UNIT] = _running(os.getpid())

    assert recovery(_entry(pid=None)).session.pid == os.getpid()


def test_recovery_drops_a_collected_unit(systemd, recovery):
    result = recovery(_entry())

    assert (result.session, result.entries) == (None, [])
