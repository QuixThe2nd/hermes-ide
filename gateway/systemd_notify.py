"""Minimal, optional systemd ``sd_notify`` support for the gateway."""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import socket


def _notify_socket() -> str:
    return os.environ.get("NOTIFY_SOCKET", "").strip() if hasattr(socket, "AF_UNIX") else ""


def notify(message: str) -> bool:
    """Send an sd_notify datagram if systemd configured it; failures never block gateway startup."""
    if not (address := _notify_socket()) or not isinstance(message, str) or not message:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)  # a full receiver buffer must not stall the event loop
            # systemd's ``@abstract`` notation -> Python's leading-NUL address form
            sender.connect("\0" + address[1:] if address.startswith("@") else address)
            sender.send(message.encode("utf-8"))
        return True
    except (OSError, UnicodeError, ValueError):
        return False


def handover_main_pid(pid: int) -> bool:
    """Move systemd's MainPID to the service-cgroup overlap successor.

    The datagram is also a watchdog ping. systemd counts WatchdogSec from the
    last ping it accepted, so without one the successor inherits a countdown
    that is already running (2026-12-25 incident; Go twin: HandoverDatagram).
    """
    ping = "" if watchdog_interval_seconds() is None else "\nWATCHDOG=1"
    return notify(f"MAINPID={int(pid)}{ping}")


def watchdog_interval_seconds() -> float | None:
    try:
        interval = float(os.environ.get("WATCHDOG_USEC", "") if _notify_socket() else "") / 1e6
    except (TypeError, ValueError):
        return None
    return interval if math.isfinite(interval) and interval > 0 else None


class SystemdWatchdog:
    """Feed systemd while the asyncio event loop continues to make progress."""

    def __init__(self, *, config_enabled: bool = True, lag_tolerance_seconds: float | None = None):
        self._config_enabled = bool(config_enabled)
        self.interval_seconds = watchdog_interval_seconds()
        self._lag_tolerance_seconds = lag_tolerance_seconds
        self._task: asyncio.Task[None] | None = None
        self._unhealthy = self._stopping = self._stopping_notified = self._ready_sent = False
        # Set while boot work may hold the event loop: a late tick is then no fault, and the
        # pings go on once the loop turns again. ready() ends the phase.
        self.booting = False

    enabled = property(lambda self: self._config_enabled and self.interval_seconds is not None)
    unhealthy = property(lambda self: self._unhealthy)
    task = property(lambda self: self._task)

    def _lag_tolerance(self) -> float:
        default = max(0.1, (self.interval_seconds or 0.0) * 0.25)
        with contextlib.suppress(TypeError, ValueError):
            value = float(self._lag_tolerance_seconds)
            return max(0.0, value) if math.isfinite(value) else default
        return default

    def start(self) -> bool:
        if not self.enabled:
            return False
        if self._task is not None and not self._task.done():
            return True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._stopping = self._unhealthy = self._stopping_notified = False
        self._task = asyncio.create_task(self._run(), name="hermes-systemd-watchdog")
        return True

    def ready(self, status: str = "Gateway running") -> bool:
        """Report readiness to systemd, at most once per process."""
        self.booting = False
        if not self._ready_sent:
            safe_status = str(status or "Gateway running").replace("\n", " ")
            self._ready_sent = self.enabled and notify(f"READY=1\nSTATUS={safe_status}")
        return self._ready_sent

    def record_tick(self, *, scheduled_at: float, now: float) -> bool:
        """Feed systemd only when the event loop woke within its lag budget."""
        if not self.enabled or self._stopping or self._unhealthy:
            return False
        try:
            lag = float(now) - float(scheduled_at)
        except (TypeError, ValueError):
            lag = float("inf")
        if not math.isfinite(lag) or lag > self._lag_tolerance():
            self._unhealthy = True
            notify("STATUS=watchdog unhealthy: event loop progress is late")
            return False
        notify("WATCHDOG=1")
        return True

    async def _run(self) -> None:
        """Ping at once, then every half interval (Go twins: PingCadence, PingOnTick)."""
        if self.interval_seconds is None:
            return
        cadence = max(0.01, self.interval_seconds / 2.0)
        loop = asyncio.get_running_loop()
        scheduled_at = now = loop.time()
        with contextlib.suppress(asyncio.CancelledError):
            while self.record_tick(scheduled_at=scheduled_at, now=now):
                scheduled_at += cadence
                if scheduled_at < now:
                    scheduled_at = now + cadence
                # The phase in which the wait began counts: boot work can end right before ready().
                booting = self.booting
                await asyncio.sleep(max(0.0, scheduled_at - loop.time()))
                now = loop.time()
                if booting:
                    scheduled_at = now

    async def stop(self, *, notify_stopping: bool = True) -> None:
        """Stop feeding systemd; emit ``STOPPING=1`` at most once and only
        when ``notify_stopping`` permits it.

        An overlap predecessor whose successor carries the unit must not
        tell systemd the unit is stopping while it is still MAINPID (Go
        twin: NotifyStoppingOnAction) — the datagram deactivates the unit
        under the live successor's cgroup. The ping task stops either way.
        """
        self._stopping = True
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()  # no-op on a finished task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._task = None
        if notify_stopping and self.enabled and not self._stopping_notified:
            notify("STOPPING=1")
            self._stopping_notified = True


# ---- BEGIN PLUGIN-COMPAT (revert-scheduled; see COMPAT_MANIFEST.md) ----
# Names external plugins imported from this module before the Sep 2026 decomposition.
# Internal code MUST NOT use these (scripts/check_compat_pointers.py fails CI if it does).
# The whole block is removed by reverting the commit that added it.
from typing import Optional  # noqa: F401,E402
# ---- END PLUGIN-COMPAT ----
