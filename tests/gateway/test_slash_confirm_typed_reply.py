"""Typed replies to a pending slash-confirm prompt, through the gateway's own message handler."""

from unittest.mock import patch

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tools import slash_confirm

KEY = "agent:main:slack:dm:D1"
REPLIES = {
    "once": ["/approve", "/yes", "/ok", "/confirm", "/once", "!approve", "approve", " Approve Once ", "once"],
    "always": ["/always", "/remember", "!always", "always", "Always Approve"],
    "cancel": ["/cancel", "/no", "/deny", "/nevermind", "!cancel", "cancel", "nevermind", "no"],
    None: ["yes", "ok", "deny", "remember", "approve it later"],
}


class _FellThrough(Exception):
    """The message was not taken as an answer to the prompt."""


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, text", [(choice, text) for choice, texts in REPLIES.items() for text in texts])
async def test_typed_reply(monkeypatch, choice, text):
    async def answered(picked):
        return f"picked {picked}"

    runner = GatewayRunner.__new__(GatewayRunner)
    runner._startup_restore_in_progress = False
    runner._scale_to_zero_note_real_inbound = lambda: None
    runner._is_user_authorized = lambda source: True
    runner._session_key_for_source = lambda source: KEY
    runner._update_prompt_pending = {}
    monkeypatch.setattr(slash_confirm, "_pending", {})
    monkeypatch.setattr(slash_confirm, "clear_if_stale", lambda _key: (_ for _ in ()).throw(_FellThrough))
    slash_confirm.register(KEY, "c1", "reload-mcp", answered)
    source = SessionSource(platform=Platform.SLACK, chat_id="D1", chat_type="dm", user_id="U1")
    event = MessageEvent(text=text, source=source, message_id="m1")
    with patch("hermes_cli.plugins.invoke_hook", return_value=[]):
        if choice:
            assert await runner._handle_message(event) == f"picked {choice}"
            assert slash_confirm.get_pending(KEY) is None
        else:
            with pytest.raises(_FellThrough):
                await runner._handle_message(event)
            assert slash_confirm.get_pending(KEY)
