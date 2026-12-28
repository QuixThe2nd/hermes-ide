"""Tells an existing install, once, that its home server outbox takes plain messages.

Posted by the adapter that enforces the mention rule, so the notice cannot
appear while code that still needs a ping is serving.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from plugins.home_server import notice_record
from plugins.platforms.discord import outbox_free

logger = logging.getLogger(__name__)

TEXT = "You can now send plain messages here, no ping needed. Each one gets its own thread."


def start(adapter: Any) -> None:
    """Post in the background if owed. Safe on every connect: the claim allows one post."""
    task = asyncio.create_task(_post(adapter), name="discord-outbox-notice")
    adapter._outbox_notice_tasks.add(task)
    task.add_done_callback(adapter._outbox_notice_tasks.discard)


def _applies(adapter: Any, channel: Any) -> bool:
    keys = adapter._discord_channel_keys_from_channel(channel)
    configured, _ = adapter._discord_configured_free_channel_sets()
    free, thread_free = adapter._discord_free_channel_sets(None)
    gate, gate_keys = adapter._response_gate, adapter._response_gate_channel_keys_in_scope(channel)
    return notice_record.applies(
        require_mention=adapter._discord_require_mention(),
        # The second half covers a channel the owner had listed by name.
        newly_exempt=bool(keys & (free - configured)) and not keys & configured,
        admitted=adapter._discord_channel_policy_admits(keys),
        threaded=adapter._discord_channel_auto_threads(keys, free, thread_free),
        gated=gate_keys is not None and (gate.mode == "enforce" or bool(gate.echo_keys & gate_keys)),
    )


async def _post(adapter: Any) -> None:
    home = adapter._profile_home
    try:
        outbox = outbox_free.read_outbox(home)
        if not outbox or notice_record.is_recorded(home):
            return
        channel = await adapter._resolve_channel(outbox)
        # Another profile may have taken the connection over meanwhile; it starts its own task.
        if adapter._profile_home != home or not _applies(adapter, channel):
            return
        # No await between claim and send: a cancel there would lose the notice unsent.
        if not notice_record.record(home, "claimed"):
            return
    except Exception as exc:
        logger.warning("[%s] Outbox notice not posted, will retry on the next connect: %s", adapter.name, exc)
        return
    try:
        message = await channel.send(TEXT)
    except Exception as exc:
        status = 429 if adapter._is_discord_rate_limit(exc) else getattr(exc, "status", 0)
        retry = notice_record.refused(status)
        logger.warning("[%s] Outbox notice failed, %s: %r", adapter.name,
                       "will retry on the next connect" if retry else "not retried as it may have arrived", exc)
        if retry:
            notice_record.release(home)
        return
    await adapter._nonconversational_messages.mark_many([str(message.id)])
