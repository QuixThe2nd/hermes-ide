"""Discord's side of rolling a conversation back to an edited message (gateway/edit_rollback.py)."""

import asyncio
import weakref
from typing import Any

from gateway.edit_rollback import admit_raw_edit, digest, explain_text, plain_text, replace_waiting
from gateway.platforms.event import MessageEvent


class DiscordMessageEditsMixin:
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
        async with self._message_order(message.id):
            allowed, role_authorized = self._person_admission(message)
            if allowed:
                await self._handle_message(message, role_authorized=role_authorized, edit_id=edit_id)

    async def _dispatch_edit(self, event: MessageEvent) -> None:
        batch = self._pending_text_batches.get(self._text_batch_key(event))
        replaced = replace_waiting(batch, event) if batch else None
        if replaced is None:
            await self.handle_message(event)
        elif not replaced:
            await self.send(event.source.chat_id, explain_text("merged"))
