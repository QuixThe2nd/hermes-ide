"""Tests for send_message action='react'/'unreact' dispatch.

Kept separate from ``test_send_message_tool.py`` because that module skips
wholesale when optional platform dependencies are not installed.

The react/unreact contract survives the #571 adapter slim-down, but the
photon platform these tests used is gone (1a4d636658). They now register a
synthetic plugin platform — the same pattern as
tests/tools/test_send_message_target_parse.py — so ``Platform(...)`` and the
target resolver accept the name.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import tools.send_message_tool as smt
from gateway.config import Platform
from gateway.platform_registry import PlatformEntry, platform_registry

_PLATFORM_NAME = "react_dispatch_test"


class _FakeReactAdapter:
    """Adapter exposing add_reaction/remove_reaction coroutines."""

    def __init__(self):
        self.calls = []

    async def add_reaction(self, chat_id, emoji, message_id=None):
        self.calls.append(("add", chat_id, emoji, message_id))
        return {"success": True, "emoji": emoji}

    async def remove_reaction(self, chat_id, message_id=None):
        self.calls.append(("remove", chat_id, message_id))
        return {"success": True}


def _runner_with(adapter):
    return SimpleNamespace(adapters={Platform(_PLATFORM_NAME): adapter})


def _call(args):
    return json.loads(smt.send_message_tool(args))


def _registered_platform():
    entry = PlatformEntry(
        name=_PLATFORM_NAME,
        label="React dispatch test",
        adapter_factory=lambda cfg: None,
        check_fn=lambda: True,
    )
    platform_registry.register(entry)
    return entry


def test_react_dispatches_to_add_reaction():
    _registered_platform()
    try:
        adapter = _FakeReactAdapter()
        with patch("gateway.run._gateway_runner_ref", lambda: _runner_with(adapter)):
            result = _call(
                {"action": "react", "target": f"{_PLATFORM_NAME}:+15551234567", "emoji": "❤️"}
            )
        assert result["success"] is True
        assert adapter.calls == [("add", "+15551234567", "❤️", None)]
    finally:
        platform_registry.unregister(_PLATFORM_NAME)


def test_react_without_live_gateway():
    _registered_platform()
    try:
        with patch("gateway.run._gateway_runner_ref", lambda: None):
            result = _call(
                {"action": "react", "target": f"{_PLATFORM_NAME}:+15551234567", "emoji": "👍"}
            )
        assert result.get("success") is not True
        assert "live" in json.dumps(result)
    finally:
        platform_registry.unregister(_PLATFORM_NAME)
