"""Discord's side of rolling a conversation back to an edited message (gateway/edit_rollback.py)."""

import asyncio
import logging
import weakref
from typing import Any, FrozenSet, List

from gateway.edit_rollback import admit_raw_edit, digest, explain_text, plain_text, replace_waiting
from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)


class DiscordMessageEditsMixin:
    # The edited messages the current recovery scan found without an answer.
    _recovering_edits: FrozenSet[str] = frozenset()

    def _message_order(self, message_id: Any) -> asyncio.Lock:
        """Held while a message or an edit of it is on its way to the gateway, so they arrive in order."""
        locks = self.__dict__.setdefault("_message_order_locks", weakref.WeakValueDictionary())
        return locks.setdefault(str(message_id), asyncio.Lock())

    def _bot_id(self) -> str:
        return str(self._client.user.id) if self._client.user else ""

    def _message_digest(self, message: Any) -> str:
        return digest(plain_text(message.content, self._bot_id()))

    async def _on_raw_message_edit(self, payload: Any) -> None:
        """Every edit, including of messages discord.py no longer has in its cache."""
        message, cached = payload.message, payload.cached_message
        edit_id = admit_raw_edit(
            str(message.id), int(message.edited_at.timestamp() * 1_000_000) if message.edited_at else 0,
            payload.data.get("content"), cached.content if cached else None,
            from_bot=message.author.bot, bot_id=self._bot_id())
        if not edit_id or message.type.name not in ("default", "reply"):
            return
        await self._wait_for_ready()
        await self._take_edit(message, edit_id)

    async def _take_edit(self, message: Any, edit_id: str, *, recovered: bool = False) -> bool:
        async with self._message_order(message.id):
            allowed, role_authorized = self._person_admission(message)
            if not allowed:
                return False
            # Recovery fetches the message by the channel it is in, which the gateway is not told.
            await asyncio.to_thread(self._record_discord_message_seen, message, status="discovered")
            return await self._handle_message(
                message, role_authorized=role_authorized, recovered=recovered, edit_id=edit_id)

    async def _take_recovered_edit(self, message: Any) -> bool:
        edited = message.edited_at
        return await self._take_edit(
            message, f"{message.id}:{int(edited.timestamp() * 1_000_000) if edited else 1}", recovered=True)

    async def _dispatch_edit(self, event: MessageEvent) -> None:
        batch = self._pending_text_batches.get(self._text_batch_key(event))
        replaced = replace_waiting(batch, event) if batch else None
        if replaced is None and event.edit_recovered:
            # The gateway holds edits until startup is over, and startup waits for the scan this came from.
            task = asyncio.create_task(self.handle_message(event))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        elif replaced is None:
            await self.handle_message(event)
        elif not replaced:
            await self.send(event.source.chat_id, explain_text("merged"))

    async def settle_messages(self, message_ids: List[str], reopened: str = "") -> List[list]:
        """Count messages as answered and ``reopened`` as waiting for an answer, in one write, so that
        missed-message recovery runs that one and none of the others. Returns the records it replaced."""
        now = self._utc_now_iso()
        records = [[message_id, "responded", 1, 0, now] for message_id in message_ids if message_id]
        return await self._write_records(records + ([[reopened, "failed", 0, 1, now]] if reopened else []))

    async def restore_messages(self, records: List[list]) -> None:
        await self._write_records(records)

    async def _write_records(self, records: List[list]) -> List[list]:
        """``outage_response`` marks a reopened message: the answer it has was to its old text."""
        if not self._missed_message_backfill_enabled():
            return []

        def _op(conn):
            replaced = {}
            for message_id, *record in records:
                if message_id not in replaced:
                    replaced[message_id] = conn.execute(
                        "SELECT status, replied, outage_response, updated_at FROM discord_messages WHERE message_id=?",
                        (message_id,)).fetchone() or (None, 0, 0, "")
                if record[0] is None:
                    conn.execute("DELETE FROM discord_messages WHERE message_id=?", (message_id,))
                else:
                    conn.execute(
                        """
                        INSERT INTO discord_messages (message_id, status, replied, outage_response, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(message_id) DO UPDATE SET status=excluded.status, replied=excluded.replied,
                            outage_response=excluded.outage_response, updated_at=excluded.updated_at
                        """, (message_id, *record))
            return [[message_id, *record] for message_id, record in replaced.items()]
        replaced = await self._with_discord_recovery_db_async(_op)
        if replaced is None:
            raise RuntimeError("the message recovery ledger could not be written")
        return replaced

    async def message_answered(self, message_id: str) -> bool:
        return await asyncio.to_thread(self._discord_message_is_persistently_complete, message_id)

    async def _unanswered_edits(self, channel_ids: set, after: Any) -> List[Any]:
        """The messages whose edited text is owed an answer, by id: they may be older than the cursor."""
        rows = await self._with_discord_recovery_db_async(lambda conn: conn.execute(
            "SELECT message_id, channel_id, parent_channel_id, thread_id FROM discord_messages"
            " WHERE outage_response=1 AND status!='responded' AND updated_at>=? ORDER BY CAST(message_id AS INTEGER)",
            (after.isoformat(),)).fetchall(), [])
        messages = []
        for message_id, channel_id, parent_id, thread_id in rows:
            if "*" not in channel_ids and not {channel_id, parent_id, thread_id} & channel_ids:
                continue
            try:
                place = int(thread_id or channel_id)
                channel = self._client.get_channel(place) or await self._client.fetch_channel(place)
                messages.append(await channel.fetch_message(int(message_id)))
            except Exception as exc:
                logger.warning("[%s] Cannot fetch edited message %s: %s", self.name, message_id, exc)
        self._recovering_edits = frozenset(str(message.id) for message in messages)
        return messages
