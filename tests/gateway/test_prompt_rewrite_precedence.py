"""Precedence between user ``quick_commands`` and the prompt-rewrite built-ins.

``/reframe``, ``/sharpen`` and ``/s`` only enrich the next turn, so an operator's own
quick command under one of those names (``s`` → ``/status`` is the common one) keeps the
name. The end-to-end alias case lives in ``tests/e2e/test_platform_commands.py``; these
tests pin the handler the idle dispatch calls and the registry table behind it.
"""

from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_inbound import _HM_PROMPT_REWRITE_COMMANDS
from gateway.session import SessionSource
from hermes_cli.commands import PROMPT_REWRITE_COMMANDS


def _make_runner(quick_commands: dict):
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = {"quick_commands": quick_commands}
    runner._send_command_ack = AsyncMock()
    return runner


def _make_event(command: str, args: str = "") -> MessageEvent:
    source = SessionSource(
        platform=Platform.DISCORD, user_id="u1", chat_id="c1", chat_name="chat",
    )
    return MessageEvent(text=f"/{command} {args}".strip(), source=source, message_id="m1")


def test_ack_table_covers_the_registry_family():
    """The gateway's ack table and the shared precedence set name the same commands."""
    assert set(_HM_PROMPT_REWRITE_COMMANDS) == PROMPT_REWRITE_COMMANDS


@pytest.mark.asyncio
async def test_s_without_a_quick_entry_rewrites_the_turn():
    """With no quick command claiming ``s``, /s is the reframe+sharpen rewrite."""
    from agent.reframe_sharpen_prompt import build_s_prompt

    runner = _make_runner({})
    event = _make_event("s", "speed up the nightly export")

    handled, result = await runner._hm_cmd_s(event, event.source, "key")

    assert (handled, result) == (False, None)  # falls through to the agent
    assert event.text == build_s_prompt("speed up the nightly export")
    assert runner._send_command_ack.await_args.args[2] == "s"


@pytest.mark.asyncio
async def test_quick_command_entry_keeps_the_name_from_the_builtin():
    """A same-named quick entry is left for the quick-command dispatch, not rewritten."""
    runner = _make_runner({"s": {"type": "exec", "command": "echo mine"}})
    event = _make_event("s", "speed up the nightly export")

    handled, result = await runner._hm_cmd_s(event, event.source, "key")

    assert (handled, result) == (False, None)
    assert event.text == "/s speed up the nightly export"
    runner._send_command_ack.assert_not_awaited()
