"""Home Server plugin — Discord Home Server provisioning and sync.

Deliberately registers no model tool and no plugin slash command: provisioning
is driven by the gateway's ``/sethomeserver`` (see
``gateway/slash_commands.py``) and re-sync by ``sync_if_due`` below, which runs
at every gateway start and from cron via ``run.py``. Adding a core tool for this
would put a rarely-used schema on every API call for no benefit.
"""

from __future__ import annotations

import logging
from typing import Any

from agent.memory_provider import spawn_context_thread
from plugins.home_server import core
from plugins.home_server.core import (  # noqa: F401  (re-exported entry points)
    HomeServerError,
    is_configured,
    reconcile,
    should_sync,
    sync_if_due,
)

logger = logging.getLogger(__name__)


def _sync_launch_profile() -> None:
    """Apply template changes to the launch profile's own home server.

    The thread starts outside any turn, so it binds that profile's scope itself.
    """
    try:
        from gateway.run import _profile_runtime_scope
        from hermes_constants import get_process_hermes_home

        with _profile_runtime_scope(get_process_hermes_home()):
            core.sync_if_due()
    except Exception as exc:
        from agent.redact import redact_for_egress

        # No traceback: the message can quote a Discord response body.
        logger.warning("Home server sync failed: %s", redact_for_egress(f"{type(exc).__name__}: {exc}"))


def register(ctx: Any) -> None:
    def _on_gateway_start(**_kwargs: Any) -> None:
        # Blocking HTTP and rate-limit sleeps: never on the startup path.
        spawn_context_thread(_sync_launch_profile, name="home-server-sync").start()

    ctx.register_hook("on_gateway_start", _on_gateway_start)
