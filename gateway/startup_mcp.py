"""Startup MCP discovery, run beside adapter connect instead of in front of it: one unreachable
server can hold a pass for minutes, and the gateway must be attached and admitting messages by then."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("gateway.run")


class StartupMcpDiscovery:
    """Owns the one startup discovery pass. Held on the runner, not in ``_background_tasks``: the
    restart drain counts those as in-flight work."""

    def __init__(self, config: object) -> None:
        self._stop = threading.Event()
        self._finished = threading.Event()
        self._deadline_lock = threading.Lock()
        self._deadline: Optional[float] = None
        self._task = asyncio.create_task(self._run(config), name="startup-mcp-discovery")
        # Not a ``finally`` in ``_run``: a task cancelled before its first step never enters its body.
        self._task.add_done_callback(lambda _task: self._finished.set())

    async def _run(self, config: object) -> None:
        from gateway.run import _discover_gateway_mcp_tools
        from tools.mcp_tool_loop import stoppable_discovery
        try:
            with stoppable_discovery(self._stop):
                await _discover_gateway_mcp_tools(config)
        except Exception:
            logger.warning("Startup MCP tool discovery failed", exc_info=True)

    def stop(self) -> None:
        """End the pass. Call before ``shutdown_mcp_servers``: that closes the connect in flight,
        this keeps the worker from starting another one."""
        self._stop.set()
        self._task.cancel()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    def wait_ready(self) -> None:
        """Give the pass a bounded chance to register tools before an agent snapshots them.

        Blocks: worker threads only. Every caller shares one deadline, so a dead server costs a
        boot ``mcp_discovery_timeout`` once, not once per turn; tools that miss it arrive through
        the between-turns refresh (``agent/turn_context.py``)."""
        if self._finished.is_set():
            return
        with self._deadline_lock:
            if self._deadline is None:
                from hermes_cli.mcp_startup import _resolve_discovery_timeout
                self._deadline = time.monotonic() + _resolve_discovery_timeout(None)
        self._finished.wait(max(0.0, self._deadline - time.monotonic()))


def wait_for_startup_mcp(runner: Any) -> None:
    """``StartupMcpDiscovery.wait_ready`` for *runner*'s pass, if it has one. Worker threads only."""
    discovery = getattr(runner, "_startup_mcp_discovery", None)
    if discovery is not None:
        discovery.wait_ready()


async def wait_for_startup_mcp_off_loop(runner: Any) -> None:
    """The same wait for a caller on the event loop. Suspends only while the pass is running."""
    discovery = getattr(runner, "_startup_mcp_discovery", None)
    if discovery is not None and not discovery.finished:
        await asyncio.to_thread(discovery.wait_ready)
