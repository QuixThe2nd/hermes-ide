"""Home Server plugin — Discord Home Server provisioning, sync, tracked tasks.

Provisioning is driven by the gateway's ``/sethomeserver`` (see
``gateway/slash_commands.py``) and re-sync by ``sync_if_due`` below. The
plugin also registers the ``track_task`` tool (schema cost is paid only on
sessions where the plugin toolset is enabled), the background tasks tick on
``on_gateway_start``, and a system-prompt section pointing the model at
``track_task`` when a tasks channel exists.
"""

from __future__ import annotations

from typing import Any

from plugins.home_server.core import (  # noqa: F401  (re-exported entry points)
    HomeServerError,
    is_configured,
    reconcile,
    should_sync,
    sync_if_due,
)


def register(ctx: Any) -> None:
    from plugins.home_server import tasks as _tasks

    _tasks.register(ctx)
