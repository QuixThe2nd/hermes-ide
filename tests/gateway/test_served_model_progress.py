"""A routing proxy's response headers rename the live progress line, end to end.

Real ``AIAgent`` → real HTTP to a local proxy stand-in → the capture hook in
``agent/served_model.py`` → the real gateway progress pump. The proxy holds its
headers, then its body, so each state of the line is seen while the request is
still out.
"""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gateway.run_turn_runner import TurnRunner
from tests.gateway.test_progress_codebox_lanes import StubRunner, _progress_context
from tests.gateway.test_progress_live_line import WireAdapter

ALIAS, SERVED = "💭 hermes is thinking", "💭 claude-opus-5-6 is thinking"

_MESSAGE = {"type": "message", "id": "m", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}]}
_USAGE = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
# api_mode → (request path, SSE frames); every body names the alias, as LiteLLM does.
WIRES = {
    "chat_completions": ("/chat/completions", [
        {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "hermes",
         "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        for delta, reason in (({"role": "assistant", "content": "ok"}, None), ({}, "stop"))
    ]),
    "anthropic_messages": ("/messages", [
        {"type": "message_start", "message": {
            "id": "m", "type": "message", "role": "assistant", "model": "hermes", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]),
    "codex_responses": ("/responses", [
        {"type": "response.created", "response": {"id": "r", "status": "in_progress", "model": "hermes"}},
        {"type": "response.output_text.delta", "item_id": "m", "output_index": 0, "content_index": 0, "delta": "ok"},
        {"type": "response.output_item.done", "output_index": 0, "item": _MESSAGE},
        {"type": "response.completed", "response": {
            "id": "r", "status": "completed", "model": "hermes", "output": [_MESSAGE], "usage": _USAGE}},
    ]),
}


@pytest.fixture
def proxy(request):
    path, frames = WIRES[request.param]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            if not self.path.partition("?")[0].endswith(path):
                return self.send_error(404)  # endpoint capability probes
            server.models.append(body["model"])
            server.headers.wait(20)
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("x-litellm-model-id", "deployment-a")
            self.send_header("x-litellm-model-name", "anthropic/claude-opus-5-6")
            self.end_headers()
            self.wfile.flush()
            server.body.wait(20)
            for frame in frames:
                kind = f"event: {frame['type']}\n" if "type" in frame else ""
                self.wfile.write(f"{kind}data: {json.dumps(frame)}\n\n".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.api_mode, server.models = request.param, []
    server.headers, server.body = threading.Event(), threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.headers.set()
    server.body.set()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("proxy", WIRES, indirect=True)
@pytest.mark.asyncio
async def test_proxy_headers_rename_the_live_line(proxy):
    from run_agent import AIAgent

    adapter, ctx = WireAdapter(), _progress_context("accumulate")
    runner = TurnRunner(StubRunner(adapter), ctx)
    agent = AIAgent(
        api_key="test-key", base_url=f"http://127.0.0.1:{proxy.server_address[1]}/v1", provider="custom",
        model="hermes", api_mode=proxy.api_mode, platform="discord", quiet_mode=True, skip_context_files=True,
        skip_memory=True, enabled_toolsets=[], max_iterations=1)
    agent.tool_progress_callback = runner.progress_callback

    async def shown(line):
        async with asyncio.timeout(20):
            while not adapter.bubbles or list(adapter.bubbles.values())[-1].split("\n")[-2] != line:
                await asyncio.sleep(0.02)
        return list(adapter.bubbles.values())[-1]

    pump = asyncio.create_task(runner.send_progress_messages())
    try:
        turn = asyncio.create_task(asyncio.to_thread(agent.run_conversation, "hi"))
        before = await shown(ALIAS)
        proxy.headers.set()
        assert await shown(SERVED) == before.replace(ALIAS, SERVED)
        assert len(adapter.sent) == 1
        proxy.body.set()
        assert (await turn)["final_response"] == "ok"

        # The next call to the same route names the expected model from the start.
        ctx.progress_queue.put(("__reset__",))
        frames = len(adapter.frames)
        assert (await asyncio.to_thread(agent.run_conversation, "again"))["final_response"] == "ok"
        await shown(SERVED)
        assert not any(ALIAS in frame for frame in adapter.frames[frames:])
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
    assert proxy.models == ["hermes", "hermes"]  # display only: the request still names the alias
