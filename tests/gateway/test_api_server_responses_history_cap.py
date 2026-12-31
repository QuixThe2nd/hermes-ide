"""Opt-in byte cap on tool outputs in the stored /v1/responses conversation history.

The persisted snapshot embeds the cumulative transcript with every tool output verbatim, so a
few large tool outputs made one response_store.db write ~677 KB (#82513). The cap is opt-in
(``gateway.api_server.history_tool_output_max_chars``, 0 = verbatim) because the stored
history is what the model is replayed on the next chained turn.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request

from agent import cold_cache_trim
from agent.codex_responses_adapter import _chat_messages_to_responses_input
from agent.message_metadata import read_recovery_link
from agent.turn_context import substitute_api_content
from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.base import PlatformConfig
from hermes_constants import get_hermes_home

BIG = "x" * 20_000
PRIOR = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]


def _result():
    return {"messages": [
        *PRIOR,
        {"role": "user", "content": "read it", "timestamp": 1.0},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "write_file", "arguments": json.dumps({"path": "/tmp/f", "content": BIG})}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "write_file", "content": BIG},
        {"role": "assistant", "content": "done " + BIG},
    ]}


def test_default_stores_tool_outputs_verbatim():
    with patch("hermes_cli.config.load_config", return_value={}):
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"port": 0}))
    assert adapter._history_tool_output_max_chars == 0
    result = _result()
    history = adapter._build_response_conversation_history(
        PRIOR, "read it", result, "done", tool_output_max_chars=adapter._history_tool_output_max_chars)
    assert history[4]["content"] == BIG
    assert json.loads(history[3]["tool_calls"][0]["function"]["arguments"])["content"] == BIG


def test_cap_trims_only_tool_rows_and_leaves_agent_transcript_intact():
    cfg = {"gateway": {"api_server": {"history_tool_output_max_chars": 1000}}}
    with patch("hermes_cli.config.load_config", return_value=cfg):
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"port": 0}))
    assert adapter._history_tool_output_max_chars == 1000
    result = _result()
    history = adapter._build_response_conversation_history(
        PRIOR, "read it", result, "done", tool_output_max_chars=adapter._history_tool_output_max_chars)
    tool_row = history[4]
    assert tool_row["content"].startswith("x" * 1000) and tool_row["content"].endswith("...[19000 more chars]")
    assert len(tool_row["content"]) < 1100
    args = json.loads(history[3]["tool_calls"][0]["function"]["arguments"])
    assert args["path"] == "/tmp/f" and args["content"].endswith("...[19000 more chars]")
    # Non-tool rows are untouched, and the agent's own transcript rows were copied, not mutated.
    assert history[5]["content"] == "done " + BIG
    assert result["messages"][4]["content"] == BIG
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant", "tool", "assistant"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 1000, len(BIG)], ids=["off", "truncated", "unchanged"])
async def test_chained_response_replays_noted_tool_output_with_cap(tmp_path, cap):
    assert get_hermes_home().resolve() == tmp_path / "hermes_test"
    cfg = {"gateway": {"api_server": {"history_tool_output_max_chars": cap}}}
    with patch("hermes_cli.config.load_config", return_value=cfg):
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"port": 0}))
    result = _result()
    noted = BIG + "\n\n[delegated workers]\n- deleg_1: running [native subagent]"
    result["messages"][4]["api_content"] = noted

    async def respond(**body):
        request = make_mocked_request("POST", "/v1/responses")
        request.json = AsyncMock(return_value=body)
        response = await adapter._handle_responses(request)
        assert response.status == 200
        return json.loads(response.body)

    try:
        with patch.object(adapter, "_run_agent", side_effect=[
            ({**result, "final_response": "done"}, {}), ({"final_response": "next"}, {}),
        ]) as run:
            first = await respond(input=[*PRIOR, {"role": "user", "content": "read it"}])
            await respond(input="continue", previous_response_id=first["id"])
        history = [dict(m) for m in run.call_args.kwargs["conversation_history"]]
        for row in history:
            substitute_api_content(row)
        outputs = [item["output"] for item in _chat_messages_to_responses_input(history)
                   if item.get("type") == "function_call_output"]
        assert outputs == ([BIG[:cap] + "...[19000 more chars]"] if 0 < cap < len(BIG) else [noted])
        assert result["messages"][4]["api_content"] == noted
    finally:
        await adapter.disconnect()


def test_cap_leaves_the_note_of_a_trimmed_result_whole():
    """Its text is the only way back to the original, and it can be longer than a small cap."""
    result = _result()
    note = cold_cache_trim.note("write_file", "", len(BIG), "a-chat", 7)
    result["messages"][4] |= {"content": note, "display_kind": "hidden", "display_metadata": {
        "trimmed_original": 7, "trimmed_anchor": -7, "trimmed_timestamp": 1.0}}
    result["messages"].insert(5, {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": BIG})
    history = APIServerAdapter._build_response_conversation_history(
        PRIOR, "read it", result, "done", tool_output_max_chars=50)
    assert len(note) > 50 and read_recovery_link(history[4]["content"]) == ("a-chat", -7)
    assert history[5]["content"].endswith("...[19950 more chars]")
