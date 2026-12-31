"""The API server still finds where a turn starts when that turn shortened old tool results.

A turn that starts after the provider cache expired replaces old results by notes, in place. The API server
compares the returned transcript with the history it passed in, to store each message once and to send only the
turn's own output. The real route handlers run real agents here, against a mock provider and a real store.
"""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from tests.agent.test_api_content_sidecar import _chat_requests, _text_resp, wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _MARKED, _NOTE, _age, _only_turn_requests, _results, _sent,  # noqa: F401
)

_COLD_TURN, _TURNS = 5, 8
_PROMPT = "go on"  # the same in every turn, so its text cannot tell where a turn starts
_TOOL_TURNS = {0, 1, 2, 3, 4, 5, 7}  # turn 6 only answers


def _call(turn: int, path) -> dict:
    reply = _text_resp("")
    reply["choices"][0]["message"]["tool_calls"] = [{
        "id": f"call_{turn}", "type": "function",
        "function": {"name": "read_file", "arguments": json.dumps({"path": str(path)})}}]
    return reply


class _Api:
    """The adapter with its real routes; only the agent's provider, tools and store are the test's own."""

    def __init__(self, env, files) -> None:
        self._make_agent, self.handler, self.db, _ = env
        self._files = files
        self.tools, self.replies, self.runs = {"read_file", "session_search"}, [], []
        self.adapter = APIServerAdapter(PlatformConfig(enabled=True))
        self.adapter._session_db = self.db
        self.adapter._create_agent = self._create_agent
        run_agent = self.adapter._run_agent

        async def _run_agent(**kwargs):
            outcome = await run_agent(**kwargs)
            self.runs.append((kwargs["conversation_history"], kwargs["user_message"], outcome[0]))
            return outcome

        self.adapter._run_agent = _run_agent

    def _create_agent(self, *, session_id, stream_delta_callback=None, tool_start_callback=None,
                      tool_complete_callback=None, **_kwargs):
        agent = self._make_agent(**_MARKED, session_id=session_id, stream_delta_callback=stream_delta_callback,
                                 tool_start_callback=tool_start_callback, tool_complete_callback=tool_complete_callback)
        agent.valid_tool_names = set(self.tools)
        self.handler.captured_requests.clear()  # the context-length probe of the constructor
        self.handler.response_queue[:] = self.replies
        return agent

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/responses", self.adapter._handle_responses)
        app.router.add_post("/api/sessions/{session_id}/chat/stream", self.adapter._handle_session_chat_stream)
        return app

    async def post(self, client, path, turn, body):
        """Run one turn; returns the last event of a stream or the JSON answer, and the turn's model requests."""
        self.replies = [*([_call(turn, self._files[turn])] if turn in _TOOL_TURNS else []), _text_resp(f"answer {turn}")]
        response = await client.post(path, json=body)
        assert response.status == 200, await response.text()
        text = await response.text()
        if response.content_type == "application/json":
            return json.loads(text), _chat_requests(self.handler)
        events = [dict(line.split(": ", 1) for line in frame.splitlines()) for frame in text.split("\n\n")
                  if frame.startswith("event: ")]
        [last] = [json.loads(event["data"]) for event in events if event["event"].endswith(
            ("response.completed", "response.failed", "run.completed", "run.failed"))]
        return last.get("response", last), _chat_requests(self.handler)

    def pass_time(self, session_id) -> None:
        _age((None, None, self.db, session_id), 2 * _HOUR)


@pytest.fixture()
def api(wire_env, tmp_path):  # noqa: F811
    files = [tmp_path / f"file_{turn}.txt" for turn in range(_TURNS)]
    for turn, file in enumerate(files):
        file.write_text("".join(f"{turn}-{line:03}-{'x' * 93}\n" for line in range(400)), encoding="utf-8")
    return _Api(wire_env, files)


def _turn(turn: int) -> list:
    """What each message of a turn is, in order: tool results by their call, because a note replaces the text."""
    call = [("assistant", f"call_{turn}"), ("tool", f"call_{turn}")] if turn in _TOOL_TURNS else []
    return [("user", _PROMPT), *call, ("assistant", f"answer {turn}")]


def _outline(messages) -> list:
    outline = []
    for message in messages:
        calls = message.get("tool_calls")
        text = message.get("tool_call_id") or (calls[0]["id"] if calls else message["content"])
        if isinstance(text, list):
            text = "".join(part["text"] for part in text)
        outline.append((message["role"], text.removesuffix("\n\nPLUGIN-CTX")))
    return [entry for entry in outline if entry[0] != "system"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("trims", [True, False], ids=["trimmed", "untrimmed"])
async def test_chained_responses_keep_one_history_and_send_only_the_new_output(api, trims, stream):
    if not trims:
        api.tools.discard("session_search")
    expected, previous, notes = [], None, []
    async with TestClient(TestServer(api.app())) as client:
        for turn in range(_TURNS):
            if turn == _COLD_TURN:
                api.pass_time(api.adapter._response_store.get(previous)["session_id"])
            answer, requests = await api.post(client, "/v1/responses", turn, {
                "input": _PROMPT, "previous_response_id": previous, "stream": stream})
            previous = answer["id"]
            kinds = [item["type"] for item in answer["output"]]
            assert kinds == ["function_call", "function_call_output", "message"][0 if turn in _TOOL_TURNS else 2:], turn
            assert _outline(requests[0]["messages"]) == [*expected, ("user", _PROMPT)], turn
            expected += _turn(turn)
            history = api.adapter._response_store.get(previous)["conversation_history"]
            assert _outline(history) == expected, turn

            noted = [text for text in _results(requests[0]) if _NOTE.search(text)]
            if turn < _COLD_TURN or not trims:
                assert not noted
            else:
                assert len(noted) == 3 and noted == (notes or noted), turn
                notes = noted
                assert [m["content"] for m in history if m["role"] == "tool" and _NOTE.search(m["content"])] == noted


@pytest.mark.asyncio
@pytest.mark.parametrize("trims", [True, False], ids=["trimmed", "untrimmed"])
async def test_a_session_stream_completes_with_only_the_messages_of_its_turn(api, trims):
    if not trims:
        api.tools.discard("session_search")
    api.db.create_session("chat", "api_server")
    expected, warm = [], []
    async with TestClient(TestServer(api.app())) as client:
        for turn in range(_TURNS):
            if turn == _COLD_TURN:
                api.pass_time("chat")
            done, requests = await api.post(client, "/api/sessions/chat/chat/stream", turn, {"message": _PROMPT})
            assert _outline(done["messages"]) == _turn(turn)[1:], turn
            assert _outline(requests[0]["messages"]) == [*expected, ("user", _PROMPT)], turn
            expected += _turn(turn)
            assert sum(bool(_NOTE.search(text)) for text in _results(requests[0])) == (
                3 if trims and turn >= _COLD_TURN else 0), turn
            if turn > _COLD_TURN:
                assert _sent(requests[0])[:len(warm)] == warm
            warm = _sent(requests[-1])


@pytest.mark.asyncio
async def test_a_note_only_matches_the_result_it_replaced(api):
    api.db.create_session("chat", "api_server")
    async with TestClient(TestServer(api.app())) as client:
        for turn in range(_COLD_TURN + 1):
            if turn == _COLD_TURN:
                api.pass_time("chat")
            await api.post(client, "/api/sessions/chat/chat/stream", turn, {"message": _PROMPT})
    history, prompt, result = api.runs[-1]
    assert _NOTE.search(result["messages"][2]["content"]) and not _NOTE.search(history[2]["content"])
    start = api.adapter._response_messages_turn_start_index
    assert start(history, prompt, result) == len(history) + 1

    other_text = history[2]["content"].replace("x", "y")
    assert len(other_text) == len(history[2]["content"])
    for change in ({"content": other_text}, {"tool_call_id": "call_other"}, {"role": "user"}):
        assert start([*history[:2], {**history[2], **change}, *history[3:]], prompt, result) == 0
    swapped = list(history)
    swapped[2], swapped[6] = ({**history[2], "content": history[6]["content"]},
                              {**history[6], "content": history[2]["content"]})
    assert start(swapped, prompt, result) == 0

    # A result with only this turn's messages follows the history; a compacted one replaces it.
    store = api.adapter._build_response_conversation_history
    turn_only = result["messages"][len(history) + 1:]
    assert start(history, prompt, {**result, "messages": turn_only}) == 0
    assert store(history, prompt, {**result, "messages": turn_only}, "answer") == [
        *history, {"role": "user", "content": prompt}, *turn_only]
    compacted = [{"role": "user", "content": "summary"}, *result["messages"][-6:]]
    assert store(history, prompt, {**result, "messages": compacted, "_compressed": True}, "answer") == compacted
