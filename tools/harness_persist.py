"""Keep an unrelated tool harness alive across a gateway unit stop.

KillMode=mixed plus gateway.cgroup_cleanup SIGKILLs every process left in the
gateway service cgroup. subprocess.run and systemd-run --scope both stay in
that cgroup. A transient system service does not, so a restart can adopt its
pid from the process checkpoint instead of losing the tool call.
"""

from __future__ import annotations

import contextlib
import os
import sys
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Callable, Mapping, Optional, Tuple


def caller_killed_service_cgroup() -> Optional[str]:
    """Cgroup path when a unit stop will kill this process, else None."""
    if not os.environ.get("INVOCATION_ID"):
        return None
    try:
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8-sig")
    except OSError:
        return None
    match = re.search(r"^0::(.+)$", text, re.MULTILINE)
    if not match:
        return None
    path = match.group(1).strip()
    return path if path.endswith(".service") else None


class UnitStateUnknown(RuntimeError):
    """No manager could say whether a unit still runs. The unit may be healthy: ask again."""


_QUERY_TIMEOUT_SECONDS = 10.0
_ENDED_STATES = ("inactive", "failed")
_UNIT_PROPERTIES = "LoadState,ActiveState,MainPID,ExecMainPID,ExecMainStatus"
_START_LIMIT_SECONDS = 120.0  # from launch to running command; systemd itself gives up on a start after 90

# Units this process started on the system manager. No other manager can own them, so an
# unreachable user manager must not keep a finished one looking undecided forever.
_system_units: set[str] = set()


def _query_manager(prefix: list[str], unit: str, env: Mapping[str, str], timeout: float) -> Optional[dict]:
    """One manager's view of unit, or None when it did not answer."""
    try:
        result = subprocess.run(
            ["systemctl", *prefix, "show", unit, "-p", _UNIT_PROPERTIES],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    props = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    return props if result.returncode == 0 and props.get("ActiveState") else None


def _unit_properties(unit: str, budget: float = 2 * _QUERY_TIMEOUT_SECONDS) -> dict:
    """State of unit from the manager that owns it, spending at most ``budget`` seconds.

    A manager without the unit answers not-found/inactive, which says nothing about the other
    manager's units. So the unit has ended only if its owner says so or every manager answered
    not-found (``--collect`` removes finished units). Raises UnitStateUnknown otherwise. A host
    without any user bus has no user manager to ask.
    """
    from tools.process_registry import has_user_bus, systemd_user_bus_env

    env = systemd_user_bus_env()
    managers: list[list[str]] = [[]]
    if unit not in _system_units and has_user_bus(env):
        managers.append(["--user"])
    timeout = min(_QUERY_TIMEOUT_SECONDS, budget / len(managers))
    answers = []
    for prefix in managers:
        props = _query_manager(prefix, unit, env, timeout)
        if props and (props.get("LoadState") != "not-found" or props["ActiveState"] != "inactive"):
            return props
        answers.append(props)
    if not all(answers):
        raise UnitStateUnknown(f"could not read the state of {unit}")
    return answers[0]


def active_service_main_pid(unit: str, budget: float = 2 * _QUERY_TIMEOUT_SECONDS) -> Optional[int]:
    """Main pid of a still-running transient service, None once it ended.

    Raises UnitStateUnknown when that could not be determined.
    """
    if not unit:
        return None
    props = _unit_properties(unit, budget)
    if props["ActiveState"] not in ("active", "activating"):
        return None
    try:
        return int(props.get("MainPID") or "0") or None
    except ValueError:
        return None


def recorded_exit_code(code_path: Optional[Path]) -> Optional[int]:
    """Exit code the detached wrapper wrote, or None while it has not (fully) written one."""
    try:
        raw = code_path.read_text(encoding="utf-8-sig").strip() if code_path else ""
    except OSError:
        return None
    try:
        return int(raw) if raw else None
    except ValueError:
        return 1


def recorded_result(stdout_path: str, max_chars: int) -> Tuple[Optional[int], str]:
    """What a detached run left on disk: its exit code, None if it recorded none, and the end of its output."""
    if not stdout_path:
        return None, ""
    try:
        with open(stdout_path, "rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 4 * max_chars))  # a character has at most 4 bytes
            output = log.read(4 * max_chars).decode("utf-8", errors="replace")[-max_chars:]
    except OSError:
        output = ""
    return recorded_exit_code(Path(stdout_path + ".code")), output


def new_harness_unit() -> str:
    return f"hermes-harness-{uuid.uuid4().hex[:12]}.service"


def _start_claimed(claim: Path, deadline: float) -> Optional[bool]:
    """Wait for the wrapper to claim its start. False once *deadline* passed: it cannot claim it any more.

    None if it still can then, because the claim file could not be created here (a full disk)."""
    while not claim.exists():
        if time.monotonic() >= deadline:
            try:
                claim.touch(exist_ok=False)
            except FileExistsError:
                break
            except OSError:
                return None
            return False
        time.sleep(0.1)
    return True


def launch_detached_service(
    argv: list[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    stdout_path: Path,
    stderr_path: Path,
    unit: Optional[str] = None,
) -> dict:
    """Start argv in its own system service. The returned pid is not in the caller cgroup."""
    unit_name = unit or new_harness_unit()
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")
    code_path = stdout_path.with_name(stdout_path.name + ".code")
    if code_path.exists():
        code_path.unlink()
    # Whoever creates this file decides whether the command runs: the wrapper, or a launcher that gives up.
    # Never removed: an abandoned unit may still start, and the launcher may not have seen a finished run's yet.
    claim = stdout_path.with_name(f"{stdout_path.name}.{unit_name}.claim")
    # No ".py" suffix: the wrapper lands next to the stdout log, which can be a
    # checkout root (an omp run without a directory of its own); a "*.py" file
    # there is scanned as a root module by setup.py. It runs as
    # ``sys.executable <path>``, so the suffix is not needed.
    runner = stdout_path.with_name(stdout_path.name + ".run")
    runner.write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "try:\n"
        "    Path(sys.argv[2]).touch(exist_ok=False)\n"
        "except FileExistsError:\n"
        "    raise SystemExit(1)\n"
        "proc = subprocess.run(sys.argv[3:], stdin=subprocess.DEVNULL)\n"
        "Path(sys.argv[1]).write_text(str(proc.returncode))\n"
        "raise SystemExit(proc.returncode)\n",
        encoding="utf-8",
    )
    argv = [sys.executable, str(runner), str(code_path), str(claim), *argv]
    cmd = [
        "systemd-run", "--collect", f"--unit={unit_name}", "--property=Type=exec",
        f"--working-directory={cwd}",
        f"--property=StandardOutput=file:{stdout_path}",
        f"--property=StandardError=file:{stderr_path}",
    ]
    for key in sorted(env):
        value = env[key]
        if value is None or any(char in str(value) for char in ("\n", "\x00")):
            continue
        cmd.append(f"--setenv={key}={value}")
    cmd.append("--")
    cmd.extend(str(part) for part in argv)
    # Callers log and store the error of a failed launch, and subprocess's own one quotes the whole
    # command: every environment value is in there.
    launched_at = time.monotonic()
    try:
        launch = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        launch = None
    if launch is None:
        # A busy systemd has queued the start all the same, and gets to it any time later.
        started = _start_claimed(claim, launched_at + _START_LIMIT_SECONDS)
        if not started:
            from tools.process_registry import _stop_systemd_unit

            cannot_run = started is False  # the claim sees to that, and the stop only tidies up
            with contextlib.suppress(Exception):
                cannot_run |= _stop_systemd_unit(unit_name)
            error = f"systemd did not start {unit_name} within {_START_LIMIT_SECONDS:g} seconds"
            if not cannot_run:
                error += "; the run may still start, as it could be neither claimed nor stopped"
            raise RuntimeError(error)
    elif launch.returncode:
        reason = launch.stderr.strip()
        for key, value in env.items():
            reason = reason.replace(f"{key}={value}", key)  # it quotes an assignment it rejects
        raise RuntimeError(
            f"systemd-run could not start {unit_name} (exit status {launch.returncode}): {reason[-2000:]}")
    _system_units.add(unit_name)
    deadline = time.time() + 15
    pid = None
    settled = False  # the unit may end, or its state stay unknown, without ever showing a main pid
    while time.time() < deadline:
        try:
            pid = active_service_main_pid(unit_name)
            if pid:
                break
            props = _unit_properties(unit_name)
        except UnitStateUnknown:
            settled = True
        else:
            settled = props["ActiveState"] in _ENDED_STATES
            if settled:
                raw = props.get("ExecMainPID") or "0"
                pid = int(raw) if raw.isdigit() and int(raw) else None
                break
        time.sleep(0.1)
    # Whatever systemd says about its unit, a claimed run did start: its result must not be lost.
    if pid is None and not settled and not claim.exists():
        raise RuntimeError(f"harness unit {unit_name} did not report a main pid")
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8-sig").strip()
    except OSError:
        cgroup = "exited"
    return {
        "unit": unit_name,
        "pid": pid,
        "cgroup": cgroup,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "code_path": str(code_path),
    }


def wait_service(
    unit: str, timeout_seconds: float = 0, code_path: Optional[Path] = None, elapsed_seconds: float = 0,
    interrupted: Callable[[], bool] = lambda: False,
) -> int:
    """Block until unit leaves the running state. Stop it once it has run for timeout_seconds.

    ``elapsed_seconds`` is how long it had been running before this call. An exit code recorded at
    ``code_path`` proves the end even while no manager answers. Once ``interrupted`` says so the unit
    is stopped; the wait then ends with it.
    """
    from tools.process_registry import _stop_systemd_unit

    deadline = time.monotonic() + timeout_seconds - elapsed_seconds if timeout_seconds else None
    while True:
        code = recorded_exit_code(code_path)
        if code is not None:
            return code
        if interrupted():
            _stop_systemd_unit(unit)
        budget = 2 * _QUERY_TIMEOUT_SECONDS
        if deadline is not None:
            budget = min(budget, deadline - time.monotonic())
            if budget <= 0:
                _stop_systemd_unit(unit)
                raise subprocess.TimeoutExpired(unit, timeout_seconds)
        try:
            props = _unit_properties(unit, budget)
        except UnitStateUnknown:
            pass
        else:
            if props["ActiveState"] in _ENDED_STATES:
                # The wrapper may have recorded its code after the read above.
                code = recorded_exit_code(code_path)
                return int(props.get("ExecMainStatus") or "0") if code is None else code
        time.sleep(0.5)


def register_surviving_harness(
    *, command: str, pid: int, unit: str, cwd: str, notify: bool = True, output_path: str = "",
) -> str:
    """Checkpoint the service pid so gateway startup adopts it instead of losing the tool call.

    *notify* has an adopting gateway announce the exit, with what the run left at *output_path*, unless
    this process got the result itself. Pass False when the adopting gateway reports it otherwise."""
    from gateway.session_context import get_session_env
    from tools.process_registry import process_registry
    from tools.process_registry_results import result_path
    from tools.session_context import get_current_session_key
    from tools.terminal_tool_background import _stamp_gateway_routing

    session = process_registry._new_session(
        command, "", "", get_current_session_key(default="") or "", cwd,
    )
    session.pid = pid
    session.host_start_time = process_registry._safe_host_start_time(pid)
    session.systemd_unit = unit
    session.output_path = output_path
    session.launcher_pid = os.getpid()
    session.launcher_start_time = process_registry._safe_host_start_time(os.getpid())
    session.receipt_path = str(result_path(session.id))
    if notify:
        session.notify_on_complete = True
        session.watcher_interval = 5
    session.pid_scope = "host"
    _stamp_gateway_routing(session, get_session_env)
    with process_registry._lock:
        process_registry._running[session.id] = session
    process_registry._write_checkpoint()
    return session.id


def finish_surviving_harness(unit: str, exit_code: Optional[int]) -> None:
    """Stop listing a harness that ended. Its caller reports the result, so this queues no notice."""
    from tools.process_registry import process_registry

    with process_registry._lock:
        session = next((s for s in process_registry._running.values() if s.systemd_unit == unit), None)
    if session is not None:
        session.notify_on_complete = False
        process_registry._finish_exited(session, exit_code)
