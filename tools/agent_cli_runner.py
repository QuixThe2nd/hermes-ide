#!/usr/bin/env python3
"""Shared runner for external coding-agent CLIs (claude-glm / claude-kimi).

One implementation of spawn / stream-to-log / watchdog used by
``delegate_claude_agent`` and the dev-pipeline
executor's attempt runner — so behavior (timeouts, stall detection,
process-group cleanup) cannot drift between callers.

The runner owns: subprocess spawn in a new session, a reader thread teeing
stdout to a JSONL log (a run in its own system service writes that log itself),
a monitor loop with interrupt + optional wall-clock
timeout + opt-in stall watchdog, and process-group termination. Callers own:
binary resolution, argv construction, environment construction, and log
parsing.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Tuple

from tools.environments.local import build_subprocess_env

logger = logging.getLogger(__name__)

# Process-group signalling is POSIX-only. On Windows we degrade to
# proc.terminate()/proc.kill() (see _terminate_process), so keep the
# killpg paths behind a capability flag and use a SIGKILL fallback that
# exists at import time on every platform.
_KILLPG_SUPPORTED = hasattr(os, "killpg")
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)

_MONITOR_POLL_SECONDS = 0.1
_TERMINATE_GRACE_SECONDS = 2.0


def _check_interrupted() -> bool:
    try:
        from tools.interrupt import is_interrupted

        return is_interrupted()
    except Exception:
        return False


def _clamp_timeout_seconds(
    timeout_seconds: int,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """Clamp a caller's wall-clock limit using that agent's own bounds.

    ``maximum <= 0`` means the agent has no ceiling: any positive value
    past the minimum is honored as given.
    """
    try:
        value = int(timeout_seconds)
    except (TypeError, ValueError):
        value = default
    if value <= 0:
        return 0  # unbounded: no wall-clock limit and no stall kill
    if maximum > 0:
        value = min(maximum, value)
    return max(minimum, value)


def _signal_process_group(proc: subprocess.Popen, sig: signal.Signals) -> bool:
    if not _KILLPG_SUPPORTED:
        return False
    try:
        os.killpg(os.getpgid(proc.pid), sig)
        return True
    except (OSError, ProcessLookupError, AttributeError, TypeError):  # TypeError: pid is None
        return False


def _signal_pgid(pgid: int, sig: signal.Signals) -> bool:
    if not _KILLPG_SUPPORTED:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (OSError, ProcessLookupError):
        return False


def _wait_pgid_reap(pgid: int, timeout: float) -> None:
    if not _KILLPG_SUPPORTED:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError as exc:
            if getattr(exc, "errno", None) == 3:
                return
            return
        time.sleep(0.05)


def _terminate_process(proc: subprocess.Popen, pgid: Optional[int] = None) -> None:
    if pgid is not None:
        if not _signal_pgid(pgid, signal.SIGTERM):
            try:
                proc.terminate()
            except Exception:
                pass
    elif not _signal_process_group(proc, signal.SIGTERM):
        try:
            proc.terminate()
        except Exception:
            pass

    try:
        proc.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except Exception:
        pass

    if pgid is not None:
        _signal_pgid(pgid, _SIGKILL)
        _wait_pgid_reap(pgid, _TERMINATE_GRACE_SECONDS)
    elif not _signal_process_group(proc, _SIGKILL):
        try:
            proc.kill()
        except Exception:
            pass

    try:
        proc.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except Exception:
        pass


def _read_log_text(log_path: Path) -> str:
    if not log_path.is_file():
        return ""
    return log_path.read_text(encoding="utf-8-sig", errors="replace")


def _default_subprocess_env() -> dict:
    """Legacy env for interactive delegate-tool runs.

    The agent wrapper scripts run with `set -u` and die on unbound $HOME in
    bare environments (transient systemd units, cron). Guarantee HOME so any
    sparse-env caller works, and prepend ~/.local/bin so binary resolution
    stays consistent when PATH is minimal. No credentials are injected here —
    wrappers pull them from their own config/secret files at runtime.
    scrub_secrets=False + inherit_profile_home=False preserves the exact legacy
    behavior (a plain copy of the parent env) while routing through the single env factory.
    """
    env = build_subprocess_env(scrub_secrets=False, inherit_profile_home=False)
    if not env.get("HOME"):
        env["HOME"] = str(Path.home())
    local_bin = str(Path.home() / ".local" / "bin")
    env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
    return env


class _ServiceProc:
    """Popen-shaped handle for a harness that lives outside the caller cgroup.

    ``poll`` alone decides that the run ended. A state query that fails leaves the run alive: the
    next poll asks again.
    """

    stdout = None  # the service writes its output file itself

    # Short, because the caller checks its timeout and interrupt between polls.
    _POLL_BUDGET_SECONDS = 2.0

    def __init__(self, pid: Optional[int], unit: str, stdout_path: Path) -> None:
        self.pid = pid
        self.unit = unit
        self.returncode = None
        self.exit_unknown = False  # ended, but nothing says how; ``returncode`` is 1 then
        self._code_path = Path(str(stdout_path) + ".code")

    def terminate(self) -> None:
        self.kill()

    def poll(self):
        from tools.harness_persist import UnitStateUnknown, active_service_main_pid, recorded_exit_code
        if self.returncode is not None:
            return self.returncode
        code = recorded_exit_code(self._code_path)
        if code is None:
            try:
                if active_service_main_pid(self.unit, self._POLL_BUDGET_SECONDS):
                    return None
            except UnitStateUnknown:
                return None
            # The wrapper may have recorded its code after the read above.
            code = recorded_exit_code(self._code_path)
        self.exit_unknown = code is None
        self.returncode = 1 if code is None else code
        return self.returncode

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                self.kill()
                raise subprocess.TimeoutExpired(self.unit, timeout)
            time.sleep(0.1)
        return self.returncode

    def kill(self):
        from tools.process_registry import _stop_systemd_unit
        if _stop_systemd_unit(self.unit) and self.returncode is None:
            self.returncode = -15


def _spawn_agent_cli(cmd, *, workdir, env, log_path_for, record=None):
    """Spawn in-cgroup unless a unit stop would kill the tool call. Returns the process and its log path,
    ``log_path_for`` the number that ends the log's name."""
    from tools.harness_persist import caller_killed_service_cgroup, launch_detached_service, new_harness_unit
    if not caller_killed_service_cgroup():
        proc = subprocess.Popen(
            cmd, cwd=workdir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True, env=env,
        )
        return proc, log_path_for(proc.pid)
    # The service opens the log before the run has a pid.
    log_path = log_path_for(int(uuid.uuid4().hex[:12], 16))
    unit = new_harness_unit()
    if record is not None:
        # Before the launch: a gateway that dies during it leaves no run nobody knows of.
        record(unit=unit, stdout=str(log_path), started_at=time.time())
    launched = launch_detached_service(
        list(cmd), cwd=str(workdir), env=env, stdout_path=log_path,
        stderr_path=log_path.with_name(log_path.name + ".err"), unit=unit,
    )
    return _ServiceProc(launched["pid"], unit, log_path), log_path


def run_agent_cli(
    cmd: List[str],
    *,
    workdir: str,
    timeout_seconds: int = 0,
    stall_watchdog_seconds: float = 0.0,
    log_dir: Optional[Path] = None,
    run_timestamp: Optional[str] = None,
    log_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    on_spawn: Optional[Callable[[Path], None]] = None,
    on_proc: Optional[Callable[[subprocess.Popen], None]] = None,
    record: Optional[Callable[..., object]] = None,
) -> Tuple[Optional[str], str, str, float, Optional[int]]:
    """Spawn the agent, stream stdout to a log file, enforce watchdogs.

    ``timeout_seconds <= 0`` disables the wall-clock limit. The stall
    watchdog (no stdout growth for ``stall_watchdog_seconds``) is opt-in
    and off by default: ``stall_watchdog_seconds <= 0`` disables it
    entirely, so a quiet-but-healthy child runs until it exits or an
    explicit wall-clock limit fires.

    The log path is either explicit (``log_path`` — used by the dev-pipeline
    executor, which needs a known path to tail mid-run) or computed as
    ``log_dir / f"{run_timestamp}-{number}.jsonl"`` (the delegate tools' scheme),
    where the number is the pid, or a random one for a run in its own system service.

    ``env=None`` uses the legacy interactive default (see
    ``_default_subprocess_env``); an explicit mapping is used as-is (the
    executor passes its sanitized attempt environment).

    ``on_spawn`` is invoked exactly once with the resolved ``log_path``,
    after the subprocess exists and before the reader thread starts — the
    hook a caller uses to announce the run's log path (e.g. a live-viewer
    notice) while the run is still young. It is best-effort: any exception
    it raises is logged at debug level and swallowed, so a broken callback
    can never affect the run itself.

    ``on_proc`` is the same best-effort hook for the ``Popen`` itself, fired
    right after spawn. A background delegation uses it to keep a handle for
    ``interrupt_fn``, so an explicit stop can kill the process group even if
    the monitoring thread is briefly descheduled.

    ``record`` gets what ``adopt_agent_cli`` needs to go on with a run that is
    about to start in a system service of its own.

    Returns ``(error_code, log_path, log_text, duration_seconds, returncode)``.
    ``returncode`` is None for such a run that ended without recording one.
    """
    start_mono = time.monotonic()

    if env is None:
        env = _default_subprocess_env()

    def log_path_for(number: int) -> Path:
        if log_path is not None:
            return Path(log_path)
        assert log_dir is not None and run_timestamp is not None, (
            "run_agent_cli needs either log_path or log_dir + run_timestamp"
        )
        return log_dir / f"{run_timestamp}-{number}.jsonl"

    proc, log_path = _spawn_agent_cli(
        cmd, workdir=workdir, env=dict(env), log_path_for=log_path_for, record=record)

    if on_proc is not None:
        try:
            on_proc(proc)
        except Exception:
            logger.debug("on_proc callback failed for pid %s", proc.pid, exc_info=True)

    log_path.parent.mkdir(parents=True, exist_ok=True)

    if on_spawn is not None:
        try:
            on_spawn(log_path)
        except Exception:
            logger.debug("on_spawn callback failed for %s", log_path, exc_info=True)

    return _watch_agent_cli(
        proc, log_path, start_mono=start_mono, timeout_seconds=timeout_seconds,
        stall_watchdog_seconds=stall_watchdog_seconds,
    )


def adopt_agent_cli(
    unit: str,
    log_path: Path,
    *,
    started_at: float,
    timeout_seconds: int = 0,
    stall_watchdog_seconds: float = 0.0,
    on_proc: Optional[Callable[["_ServiceProc"], None]] = None,
) -> Tuple[Optional[str], str, str, float, Optional[int]]:
    """Go on with a run that ``run_agent_cli`` recorded in a gateway that is gone."""
    proc = _ServiceProc(None, unit, log_path)  # by now its pid may be that of another process
    if on_proc is not None:
        on_proc(proc)
    return _watch_agent_cli(
        proc, log_path, start_mono=time.monotonic() - (time.time() - started_at),
        timeout_seconds=timeout_seconds, stall_watchdog_seconds=stall_watchdog_seconds,
    )


class _OutputReader(threading.Thread):
    """Copies the output of a child of this process to its log."""

    def __init__(self, proc: subprocess.Popen, log_path: Path) -> None:
        super().__init__(daemon=True)
        self._proc = proc
        self._log_path = log_path
        self.last_byte_mono = time.monotonic()

    def run(self) -> None:
        try:
            assert self._proc.stdout is not None
            with open(self._log_path, "wb") as log_file:
                while True:
                    try:
                        chunk = self._proc.stdout.read1(4096)
                    except (OSError, ValueError):
                        break
                    if not chunk:
                        break
                    log_file.write(chunk)
                    log_file.flush()
                    self.last_byte_mono = time.monotonic()
        finally:
            try:
                if self._proc.stdout is not None:
                    self._proc.stdout.close()
            except Exception:
                pass


def _seconds_since_write(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return 0.0


def _watch_agent_cli(
    proc,
    log_path: Path,
    *,
    start_mono: float,
    timeout_seconds: int,
    stall_watchdog_seconds: float,
) -> Tuple[Optional[str], str, str, float, Optional[int]]:
    """Wait for *proc* to end, or end it for one of the watchdogs; see ``run_agent_cli``."""
    try:
        pgid = os.getpgid(proc.pid) if proc.pid else None
    except (OSError, ProcessLookupError, TypeError):
        pgid = None

    reader = None
    if proc.stdout is not None:
        reader = _OutputReader(proc, log_path)
        reader.start()

    def silent_seconds() -> float:
        return time.monotonic() - reader.last_byte_mono if reader else _seconds_since_write(log_path)

    error_code: Optional[str] = None
    while proc.poll() is None:
        if _check_interrupted():
            error_code = "interrupted"
            break

        if timeout_seconds > 0 and time.monotonic() - start_mono >= timeout_seconds:
            error_code = "timeout"
            break
        if stall_watchdog_seconds > 0 and silent_seconds() >= stall_watchdog_seconds:
            error_code = "stalled"
            break
        time.sleep(_MONITOR_POLL_SECONDS)

    if error_code is not None:
        _terminate_process(proc, pgid)

    if reader is not None:
        reader.join(timeout=_TERMINATE_GRACE_SECONDS + 1.0)
    duration = time.monotonic() - start_mono

    if reader is not None and reader.is_alive():
        _terminate_process(proc, pgid)
        return (
            "incomplete_output",
            str(log_path),
            _read_log_text(log_path),
            duration,
            proc.poll() if proc.poll() is not None else -1,
        )

    log_text = _read_log_text(log_path)

    returncode = proc.poll()
    if returncode is None:
        try:
            returncode = proc.wait(timeout=_TERMINATE_GRACE_SECONDS)
        except Exception:
            returncode = -1
    if error_code is None and getattr(proc, "exit_unknown", False):
        returncode = None

    return error_code, str(log_path), log_text, duration, returncode
