"""When the provisioned home server outbox needs no mention.

Twin of ``internal/outboxfree`` (Go), which states the contract;
``internal/outboxfree/testdata/outbox_cases.json`` is asserted against both.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional


def recorded_outbox(state: bytes) -> str:
    """Outbox channel ID in a ``home_server/state.json`` document, "" for none."""
    try:
        node = json.loads(state.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return ""
    for key in ("channels", "chat", "outbox"):
        if not isinstance(node, dict):
            return ""
        node = node.get(key)
    return node if isinstance(node, str) and node.isascii() and node.isdigit() else ""


def read_outbox(home: str) -> str:
    """Recorded outbox of the profile at *home*, "" when *home* is empty.

    Read on every call so that provisioning applies without a restart.
    """
    if not home:
        return ""
    try:
        return recorded_outbox(Path(home, "home_server", "state.json").read_bytes())
    except (OSError, ValueError):
        return ""


def pinned_home(current: str, owner: str, incoming: str, home: str) -> str:
    """Home whose outbox a shared connection of profile *owner* uses once *incoming* attaches."""
    if owner != incoming:
        return home if owner == "default" else current
    return home or current


def resolve(
    outbox: str, free: set, thread_free: set, origin: Optional[tuple[str, bool]] = None,
) -> tuple[set, set]:
    """Effective ``(free, thread_free)`` for a message from *origin* ``(channel_id, is_bot)``.

    Without *origin* the lists describe the channels themselves.
    """
    if not outbox or "*" in free or outbox in free:
        return free, thread_free
    if origin is not None and origin != (outbox, False):
        return free, thread_free
    return free | {outbox}, thread_free | {outbox}
