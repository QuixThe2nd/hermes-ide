"""Discord and Matrix hub clients answer every control the hub sends them."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from plugins.platforms.matrix.adapter import MatrixAdapter
from plugins.platforms.matrix.hub_client import MatrixHubClientAdapter

pytestmark = pytest.mark.asyncio
_CLIENTS = pytest.mark.parametrize("client", [DiscordHubClientAdapter, MatrixHubClientAdapter])


async def _reply(adapter, method, params=None):
    adapter._writer = MagicMock(drain=AsyncMock())
    await adapter._receive_control({"id": "c1", "method": method, "params": params})
    reply = json.loads(adapter._writer.write.call_args.args[0])
    assert (reply.pop("type"), reply.pop("id")) == ("control_result", "c1")
    return reply


@_CLIENTS
async def test_restart_request_runs_the_wired_handler(client):
    adapter = client(PlatformConfig(token="fake-token"))
    handler = AsyncMock(return_value={"status": "restarting"})
    adapter.set_restart_request_handler(handler)
    requester = {"platform": "matrix", "chat_id": "42"}
    params = {"restart_hub": True, "requester": requester}
    assert await _reply(adapter, "restart_request", params) == {"result": {"status": "restarting"}}
    handler.assert_awaited_once_with(restart_hub=True, requester=requester)


@_CLIENTS
async def test_unknown_control_is_refused(client):
    adapter = client(PlatformConfig(token="fake-token"))
    assert "unknown" in (await _reply(adapter, "no_such_control"))["error"]


async def test_discord_picker_callback_runs_once():
    adapter = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
    callback = adapter._picker_callbacks["p1"] = AsyncMock(return_value="switched")
    params = {"picker_id": "p1", "args": ["42", "model"]}
    assert await _reply(adapter, "invoke_picker_callback", params) == {"result": "switched"}
    callback.assert_awaited_once_with("42", "model")
    assert "no longer available" in (await _reply(adapter, "invoke_picker_callback", params))["error"]


async def test_matrix_reaction_reports_whether_its_prompt_is_pending(monkeypatch):
    monkeypatch.setattr(MatrixAdapter, "_on_reaction", AsyncMock())
    adapter = MatrixHubClientAdapter(PlatformConfig(token="fake-token"))
    adapter._choice_picker_prompts_by_event["$open"] = MagicMock()
    for prompt, pending in (("$open", True), ("$settled", False)):
        event = {"content": {"m.relates_to": {"event_id": prompt}}}
        reply = await _reply(adapter, "matrix_reaction", {"event": event})
        assert reply == {"result": {"prompt_pending": pending}}
