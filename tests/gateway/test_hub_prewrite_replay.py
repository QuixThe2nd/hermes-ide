"""Hub delivery cancelled before the event's socket write: retained once, replayed once.

Complements ``test_drain_cancelled_after_write_is_processed_once_across_generations``:
there the bytes reached B and the retained copy must not be admitted again;
here the cancellation lands before B's event frame is written, so B never sees
it and the single retained record must be processed exactly once by C, however
often replay runs.
"""

import asyncio

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource
from tests.gateway.test_hub_handoff_cancellation import (
    _attach_gateway,
    _detach_gateway,
    _hub_server,
    _quiesce,
)

SESSION_KEY = "agent:main:discord:42"


def _record(message_id):
    source = SessionSource(platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7")
    return serialize_drain_event(SESSION_KEY, MessageEvent(text="m1", source=source, message_id=message_id))


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_cancelled_before_write_is_processed_once_by_successor(tmp_path):
    server = _hub_server(tmp_path)
    processed = []
    b, serving_b = await _attach_gateway(server, processed)
    c = serving_c = None
    try:
        hub_b = server._clients[b._generation_id]
        write = hub_b.writer.write
        injected = []

        def cancelled_before_event_write(data):
            if not data.startswith(b'{"type":"event"'):
                return write(data)
            hub_b.writer.write = write  # one shot: restored before raising
            injected.append(data)
            raise asyncio.CancelledError

        hub_b.writer.write = cancelled_before_event_write
        assert await server.router.route(SESSION_KEY, _record("d1")) is None
        assert len(injected) == 1 and hub_b.writer.write == write
        await _quiesce(server, b)

        assert processed == []
        retained = server.router.undelivered
        assert [(r["session_key"], r["event"]["text"], r["event"]["message_id"]) for r in retained] == [
            (SESSION_KEY, "m1", "d1")]

        await _detach_gateway(b, serving_b)
        c, serving_c = await _attach_gateway(server, processed)
        await _quiesce(server, c)  # attach replays the retained record
        assert processed == [(c._generation_id, "m1")]
        assert server.router.undelivered == []

        assert await server.router.replay_undelivered() == 0
        assert await server.router.replay_undelivered() == 0
        await _quiesce(server, c)
        assert processed == [(c._generation_id, "m1")]
        assert server.router.undelivered == []

        # A distinct event with the same text is a new message, not a replay.
        assert await server.router.route(SESSION_KEY, _record("d2")) == c._generation_id
        await _quiesce(server, c)
        assert processed == [(c._generation_id, "m1"), (c._generation_id, "m1")]
        assert server.router.undelivered == []
    finally:
        for gateway, serving in ((b, serving_b), (c, serving_c)):
            if gateway is not None and not serving.done():
                await _detach_gateway(gateway, serving)
