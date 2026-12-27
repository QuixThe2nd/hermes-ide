"""Replace a Discord hub that an update left running on old code.

The hub is a separate long-lived process that no update restarts, so each
gateway start replaces an outdated one, at most once. The rules and the reasons
for them live in the Go package ``internal/hubrefresh``. This is its twin plus
the real host; both replay its ``testdata/refresh_cases.json``.
"""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, replace as with_changes
from pathlib import Path
from typing import Any, Callable, Optional

import psutil

from gateway.code_skew import detect_code_skew
from gateway.restart import detached_restart_spawn_blocked
from hermes_cli.build_info import get_code_identity
from hermes_cli.process_identity import _process_create_time
from hermes_constants import get_default_hermes_root

HUB_UNIT = "hermes-discord-hub.service"
_PROC = Path("/proc")

ABSENT, UNREACHABLE, LEGACY, ANSWERED = "absent", "unreachable", "legacy", "answered"
SYSTEM, USER, DETACHED = "system", "user", ""
KEEP, UNCLEAR, REPLACE = "keep", "unclear", "replace"

# Everything one gateway start may spend on the hub: lock, restart and polling.
_BUDGET_S, _POLL_S = 20.0, 0.5
_PROBE_TIMEOUT_S, _SYSTEMCTL_TIMEOUT_S = 5.0, 10.0


@dataclass(frozen=True)
class Hub:
    state: str
    pid: int = 0
    sha: str = ""
    started: float = 0.0


@dataclass(frozen=True)
class Outcome:  # of replacing a hub; a pid of 0 is unknown
    old_pid: int = 0
    new_pid: int = 0
    warning: str = ""


def judge(checkout: str, hub: Hub) -> str:
    answered = hub.state == ANSWERED
    if not checkout or hub.state == ABSENT or (answered and hub.sha == checkout):
        return KEEP
    if hub.pid and (hub.state == LEGACY or (answered and hub.sha)):
        return REPLACE
    return UNCLEAR


def refresh(host: Any, checkout: str, requested_at: float) -> Optional[Outcome]:
    """Replace the hub at most once; None when nothing is owed."""
    if not requested_at and judge(checkout, host.probe()) == KEEP:
        return None
    if why := host.lock():
        return Outcome(warning=why)
    try:
        hub = host.probe()
        verdict = judge(checkout, hub)
        if requested_at:
            if verdict != REPLACE and hub.started > requested_at:
                return Outcome(new_pid=hub.pid)
            if not hub.pid:
                return _bounce_unit(host)
        elif verdict == KEEP:
            return None
        elif verdict == UNCLEAR:
            return Outcome(hub.pid, warning="could not tell which code the Discord hub runs; it was left running")
        new, why = _replace(host, hub.pid)
        if not why and judge(checkout, new) == REPLACE:
            why = f"the new Discord hub (pid {new.pid}) still runs different code than this gateway"
        return Outcome(hub.pid, new.pid, why)
    finally:
        host.unlock()


def _replace(host: Any, old: int) -> tuple[Hub, str]:
    gone, scope, failed = Hub(ABSENT), DETACHED, ""
    for candidate in (SYSTEM, USER):
        pid, failure = host.main_pid(candidate)
        if pid == old:
            scope = candidate
            break
        failed = failed or failure
    stop = scope == DETACHED
    if stop and failed and host.in_hub_unit(old):
        return gone, (f"could not tell whether replacing the Discord hub (pid {old}) would end gateways; "
                      f"it was left running: {failed}")
    if stop and not host.can_spawn():
        scope = next((s for s in (SYSTEM, USER) if host.serves(s)), DETACHED)
        if scope == DETACHED:
            return gone, f"no hub service is installed to replace the Discord hub (pid {old}); it was left running"
    if scope != DETACHED:
        if why := _ends_gateways(host, scope, old):
            return gone, why
        if why := host.restart(scope):
            if stop or host.property(scope, "Restart") != "always":
                return gone, why
            stop = True
    if stop and not host.stop(old):
        return gone, f"could not confirm and stop the Discord hub (pid {old}); it was left running"
    while True:
        new = host.probe()
        if new.pid not in (0, old) or (scope == DETACHED and new.state == ABSENT):
            return new, ""
        if not host.pause():
            if new.pid == old:
                return gone, f"the Discord hub (pid {old}) is still running after a restart"
            if new.state == ABSENT:
                return gone, f"the Discord hub (pid {old}) stopped but the next one is not listening yet"
            return gone, f"could not confirm that the Discord hub (pid {old}) was replaced"


def _ends_gateways(host: Any, scope: str, old: int) -> str:
    if host.property(scope, "KillMode") == "process":
        return ""
    return (f"restarting {HUB_UNIT} could end gateways too; the Discord hub (pid {old}) was left running, "
            "and `hermes gateway install` updates the service")


def _bounce_unit(host: Any) -> Outcome:
    scope = host.installed_scope()
    old, why = host.main_pid(scope)
    if not old:
        return Outcome(warning=why or f"{HUB_UNIT} is not running")
    if why := _ends_gateways(host, scope, old) or host.restart(scope):
        return Outcome(old, warning=why)
    while True:
        new = host.main_pid(scope)[0]
        if new not in (0, old):
            return Outcome(old, new)
        if not host.pause():
            return Outcome(old, warning=f"MainPID unchanged after restarting {HUB_UNIT} (pid {old})")


class SystemHost:
    """The machine this gateway runs on, for the length of one refresh."""

    def __init__(self, socket_path: Path, *, run: Optional[Callable[..., Any]] = None,
                 sleep: Optional[Callable[[float], None]] = None) -> None:
        self._socket_path = Path(socket_path)
        self._run = run or subprocess.run
        self._sleep = sleep or time.sleep
        self._deadline = time.monotonic() + _BUDGET_S
        self._pauses = int(_BUDGET_S / _POLL_S)

    def _left(self, most: float) -> float:
        return max(0.05, min(most, self._deadline - time.monotonic()))

    def pause(self) -> bool:
        if self._pauses <= 0 or self._left(_POLL_S) < _POLL_S:
            return False
        self._pauses -= 1
        self._sleep(_POLL_S)
        return True

    def probe(self) -> Hub:
        from plugins.platforms.discord.hub import peer_pid

        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(self._left(_PROBE_TIMEOUT_S))
            try:
                conn.connect(str(self._socket_path))
            except (FileNotFoundError, ConnectionRefusedError):
                return Hub(ABSENT)
            except OSError:
                return Hub(UNREACHABLE)
            pid = peer_pid(conn) or 0
            hub = Hub(UNREACHABLE, pid, started=(_process_create_time(pid) or 0.0) if pid else 0.0)
            try:
                conn.sendall(b'{"id":1,"method":"hub_build","params":{}}\n')
                answer = conn.recv(65536)  # one short line, written at once
            except ConnectionError:
                answer = b""
            except OSError:
                return hub
        try:
            # Hubs from before ``hub_build`` refuse it or hang up.
            reply = json.loads(answer or b'{"error":"hung up"}')
            if reply.get("error"):
                return with_changes(hub, state=LEGACY)
            return with_changes(hub, state=ANSWERED, sha=str(reply["result"]["sha"] or ""))
        except (AttributeError, KeyError, TypeError, ValueError):
            return hub

    def lock(self) -> str:
        path = self._socket_path.with_name(self._socket_path.name + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock_file = path.open("ab")
        while True:
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return ""
            except BlockingIOError:
                if not self.pause():
                    self.unlock()
                    return "another gateway is still replacing the Discord hub"

    def unlock(self) -> None:
        self._lock_file.close()

    def _systemctl(self, scope: str, verb: str, *args: str) -> tuple[str, str]:
        """``(output, why it failed)``."""
        argv = ["systemctl", verb, HUB_UNIT, *args, "--no-ask-password", *(["--user"] if scope == USER else [])]
        # A system service has no session, but its user manager may still run.
        env = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ} if scope == USER else None
        try:
            done = self._run(argv, capture_output=True, text=True, env=env,
                             timeout=self._left(_SYSTEMCTL_TIMEOUT_S))
        except FileNotFoundError:
            return "", "systemctl not found; hub unit was not bounced"
        except Exception as exc:
            return "", f"could not run systemctl {verb} {HUB_UNIT}: {exc}"
        if done.returncode:
            detail = done.stderr or done.stdout or f"exit {done.returncode}"
            # The report is one line of the restart notice.
            return "", f"systemctl {verb} {HUB_UNIT} failed: {' '.join(detail.split())}"
        return done.stdout.strip(), ""

    def main_pid(self, scope: str) -> tuple[int, str]:
        shown, why = self._systemctl(scope, "show", "-p", "MainPID", "--value")
        if not why and not shown.isdigit():
            why = f"systemctl show {HUB_UNIT} gave no MainPID"
        return (0, why) if why else (int(shown), "")

    def in_hub_unit(self, pid: int) -> bool:
        try:
            cgroups = (_PROC / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return any(HUB_UNIT in line.split("/") for line in cgroups.splitlines())

    def property(self, scope: str, name: str) -> str:
        return self._systemctl(scope, "show", "-p", name, "--value")[0]

    def restart(self, scope: str) -> str:
        return self._systemctl(scope, "restart")[1]

    def installed_scope(self) -> str:
        user_unit = Path.home() / ".config" / "systemd" / "user" / HUB_UNIT
        return USER if user_unit.exists() and not Path("/etc/systemd/system", HUB_UNIT).exists() else SYSTEM

    def serves(self, scope: str) -> bool:
        wanted = {"Restart": "always", "StartLimitIntervalUSec": "0",
                  "WorkingDirectory": str(Path(__file__).resolve().parent.parent)}
        home = f"HERMES_HOME={get_default_hermes_root().resolve()}"
        return (all(self.property(scope, name) == value for name, value in wanted.items())
                and home in shlex.split(self.property(scope, "Environment")))

    def can_spawn(self) -> bool:
        # The conditions under which ``hub_client._start_hub`` starts one.
        return not (detached_restart_spawn_blocked() or os.environ.get("INVOCATION_ID"))

    def stop(self, pid: int) -> bool:
        try:
            process = psutil.Process(pid)
            argv = process.cmdline()
            if (argv[argv.index("-m") + 1:][:1] != ["plugins.platforms.discord.hub"]
                    or process.uids().real != os.getuid() or self.probe().pid != pid):
                return False
            process.send_signal(signal.SIGTERM)  # refuses a pid reused since the lookup above
        except (psutil.Error, OSError, ValueError):
            return False
        return True


def refresh_hub(requested_at: float, *, run: Optional[Callable[..., Any]] = None,
                sleep: Optional[Callable[[float], None]] = None) -> Optional[Outcome]:
    """Bring the hub to this gateway's code. Blocks for a bounded time and never raises."""
    try:
        from plugins.platforms.discord.hub import default_socket_path

        # Read the build first: a checkout that moved by then shows up as skew,
        # and a gateway on old code must not judge the hub.
        build, moved = get_code_identity()["sha"] or "", detect_code_skew()
        return refresh(SystemHost(default_socket_path(), run=run, sleep=sleep), "" if moved else build, requested_at)
    except Exception as exc:
        return Outcome(warning=f"could not check the Discord hub: {exc!r}")
