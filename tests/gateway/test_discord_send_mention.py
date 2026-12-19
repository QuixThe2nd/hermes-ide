"""Discord adapter: the caller-addressed direct mention (cron failure notices
pinging the job's origin user).

A failure notice carries no ``reply_to`` to hang a reference ping off, so the
adapter prefixes ``<@id>`` from ``metadata["mention_user_id"]`` and pins
``allowed_mentions`` to exactly that user — a bare ``<@id>`` does not notify
when the send path restricts mentions. The ping is gated on the notify
contract: interim sends and notify-off sends never ping. The standalone REST
sender applies the same prefix + allowed_mentions payload.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_repo = str(Path(__file__).resolve().parents[2])
if _repo not in sys.path:
    sys.path.insert(0, _repo)

# Triggers the shared discord mock from tests/gateway/conftest.py before
# importing the production module.
from plugins.platforms.discord.adapter import (  # noqa: E402
    DiscordAdapter, _standalone_mention)
from gateway.config import PlatformConfig  # noqa: E402

_UID = "111222333444555666"


class _FakeAllowedMentions:
    def __init__(self, *, everyone=None, roles=None, users=None, replied_user=None):
        self.everyone = everyone
        self.roles = roles
        self.users = users
        self.replied_user = replied_user


class _FakeObject:
    def __init__(self, *, id=None):
        self.id = id


def _make_adapter():
    config = PlatformConfig(enabled=True, token="test-token", extra={})
    adapter = DiscordAdapter(config)
    sends = []

    async def fake_send(**kwargs):
        sends.append(kwargs)
        return SimpleNamespace(id=9000 + len(sends))

    channel = SimpleNamespace(id=555, send=AsyncMock(side_effect=fake_send))
    adapter._client = SimpleNamespace(
        get_channel=lambda _cid: channel,
        fetch_channel=AsyncMock(return_value=channel),
    )
    return adapter, sends


@pytest.fixture
def fake_mentions_classes(monkeypatch):
    import discord
    monkeypatch.setattr(discord, "AllowedMentions", _FakeAllowedMentions, raising=False)
    monkeypatch.setattr(discord, "Object", _FakeObject, raising=False)


@pytest.mark.asyncio
async def test_send_prefixes_mention_and_pins_allowed_mentions(fake_mentions_classes):
    adapter, sends = await _run_send(
        metadata={"notify": True, "mention_user_id": _UID})
    assert sends[0]["content"].startswith(f"<@{_UID}> ")
    allowed = sends[0]["allowed_mentions"]
    assert [u.id for u in allowed.users] == [int(_UID)]
    assert allowed.everyone is False and allowed.roles is False
    assert allowed.replied_user is False


@pytest.mark.asyncio
async def test_send_without_notify_never_pings(fake_mentions_classes):
    adapter, sends = await _run_send(metadata={"mention_user_id": _UID})
    assert not sends[0]["content"].startswith(f"<@{_UID}>")
    assert "allowed_mentions" not in sends[0]


@pytest.mark.asyncio
async def test_interim_send_never_pings(fake_mentions_classes):
    adapter, sends = await _run_send(
        metadata={"notify": True, "_interim_send": True, "mention_user_id": _UID})
    assert not sends[0]["content"].startswith(f"<@{_UID}>")
    assert "allowed_mentions" not in sends[0]


@pytest.mark.asyncio
async def test_non_numeric_mention_id_never_pings(fake_mentions_classes):
    adapter, sends = await _run_send(
        metadata={"notify": True, "mention_user_id": "not-a-snowflake"})
    assert not sends[0]["content"].startswith("<@")
    assert "allowed_mentions" not in sends[0]


async def _run_send(*, metadata):
    adapter, sends = _make_adapter()
    result = await adapter.send("555", "⚠️ Cron 'belt reminder' failed", metadata=metadata)
    assert result.success is True
    assert sends, "the adapter sent nothing"
    return adapter, sends


def test_standalone_mention_prefixes_and_pins_payload():
    content, extra = _standalone_mention("notice body", _UID)
    assert content == f"<@{_UID}>\nnotice body"
    assert extra == {"allowed_mentions": {"users": [_UID], "parse": []}}


def test_standalone_mention_rejects_bad_ids():
    for bad in (None, "", "  ", "not-a-snowflake", "12 34"):
        content, extra = _standalone_mention("notice body", bad)
        assert content == "notice body"
        assert extra == {}
