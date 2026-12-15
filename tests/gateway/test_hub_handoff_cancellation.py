"""Hub routing under cancellation: an acknowledged event is always delivered or retained.

Regression for the handoff loss: the hub consumed the per-event handoff token
before routing, and ``_route_locked`` only caught ``Exception``. A
``CancelledError`` — raised by the recipient's delivery callback or by the
cancelled RPC caller — escaped with the record neither delivered nor retained,
and every retry was acknowledged through the consumed ledger: the message
vanished while the predecessor believed the hub owned it.

Limit (protocol, not fixable here): the hub has no per-event receipt from the
client. When delivery is interrupted after the bytes reached the socket (a
callback cancelled during ``drain``) the hub cannot know whether the client
read them, so it retains the record rather than re-routing it; the retained
copy replays on the next attach and may duplicate one the client did read.
"""

import asyncio
import json
import socket

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource
from plugins.platforms.discord.hub import DiscordHubServer, DiscordSessionRouter, _Client, _token_key
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tests.gateway.test_discord_hub_handoff import _delivery

M1 = {"session_key": "busy", "event": {"text": "m1", "message_id": "m1"}}


async def _settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def _gated(received, generation, gate, *, receive_first=False):
    """Delivery that blocks on ``gate``, recording before or after the wait."""
    async def deliver(_session_key, record):
        if receive_first:
            received[generation].append(record)
        await gate.wait()
        if not receive_first:
            received[generation].append(record)
    return deliver


async def _owned_by_a(received):
    """A owns ``busy`` and holds the stamped m1 it will hand off."""
    router = DiscordSessionRouter()
    router.attach("A", _delivery(received, "A"))
    assert await router.route("busy", dict(M1)) == "A"
    return router, received["A"][0]


def _handoff(router, stamped):
    return asyncio.create_task(router.handoff("busy", "A", 1, stamped, event_version=1))


async def _cancel(task):
    """Cancel the caller; it must observe its own cancellation promptly."""
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=5)
    assert done, "the cancelled caller kept running router work"
    assert task.cancelled()


@pytest.mark.asyncio
async def test_callback_cancellation_retains_instead_of_acknowledging_a_lost_event():
    received = {"A": [], "B": []}
    router, stamped = await _owned_by_a(received)

    async def cancelled_before_receiving(_session_key, _record):
        raise asyncio.CancelledError

    router.attach("B", cancelled_before_receiving)
    first = _handoff(router, stamped)
    await asyncio.wait([first])
    router.attach("B", _delivery(received, "B"))

    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    # Every acknowledgement is backed by a delivery or a retained record.
    assert len(received["B"]) + len(router.undelivered) == 1
    assert first.result() is True
    # The ambiguous delivery is retained, not blindly re-sent; replay owns it.
    assert received["B"] == []
    assert await router.replay_undelivered() == 1
    assert [r["event"]["text"] for r in received["B"]] == ["m1"]
    assert router.undelivered == []


@pytest.mark.asyncio
@pytest.mark.parametrize("receive_first", [False, True], ids=["before-receipt", "after-receipt"])
async def test_caller_cancellation_cannot_interrupt_router_owned_handoff(receive_first):
    received = {"A": [], "B": []}
    router, stamped = await _owned_by_a(received)
    gate = asyncio.Event()
    router.attach("B", _gated(received, "B", gate, receive_first=receive_first))

    first = _handoff(router, stamped)
    await _settle()
    assert not first.done()
    await _cancel(first)  # the caller's cancellation still reaches the caller
    gate.set()

    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert [r["event"]["text"] for r in received["B"]] == ["m1"]
    assert router.undelivered == []
    # The completed delivery recorded its outcome: B owns the session and may
    # hand its own stamped copy onward.
    assert router.owner_for("busy") == "B"
    received["C"] = []
    router.attach("C", _delivery(received, "C"))
    b_stamp = received["B"][0]["_discord_hub_version"]
    assert await router.handoff("busy", "B", b_stamp, received["B"][0], event_version=b_stamp) is True
    assert [r["event"]["text"] for r in received["C"]] == ["m1"]


@pytest.mark.asyncio
async def test_caller_cancellation_cannot_drop_an_inbound_route():
    received = {"A": [], "B": []}
    router = DiscordSessionRouter()
    gate = asyncio.Event()
    router.attach("A", _gated(received, "A", gate))

    task = asyncio.create_task(router.route("busy", dict(M1)))
    await _settle()
    await _cancel(task)
    gate.set()
    await _settle()

    assert [r["event"]["text"] for r in received["A"]] == ["m1"]
    assert router.owner_for("busy") == "A"
    router.attach("B", _delivery(received, "B"))
    assert await router.handoff("busy", "A", 1, received["A"][0], event_version=1) is True
    assert [r["event"]["text"] for r in received["B"]] == ["m1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True], ids=["live-first", "cancelled-first"])
async def test_concurrent_same_event_retry_never_routes_a_second_copy(cancel_first):
    received = {"A": [], "B": []}
    router, stamped = await _owned_by_a(received)
    gate = asyncio.Event()
    router.attach("B", _gated(received, "B", gate))

    first = _handoff(router, stamped)
    await _settle()
    retry = _handoff(router, stamped)
    await _settle()
    assert not first.done() and not retry.done()
    if cancel_first:
        await _cancel(first)
    gate.set()

    assert await retry is True
    if not cancel_first:
        assert await first is True
    assert [r["event"]["text"] for r in received["B"]] == ["m1"]
    assert router.undelivered == []


@pytest.mark.asyncio
async def test_cancelled_replay_keeps_unprocessed_records():
    received = {"A": []}
    router = DiscordSessionRouter()
    for text in ("m1", "m2", "m3"):
        await router.route(text, {"session_key": text, "event": {"text": text}})
    assert len(router.undelivered) == 3
    gate = asyncio.Event()
    router.attach("A", _gated(received, "A", gate))

    replay = asyncio.create_task(router.replay_undelivered())
    await _settle()
    try:
        await _cancel(replay)
    finally:
        gate.set()
    await _settle()
    assert replay.cancelled()

    delivered = [r["event"]["text"] for r in received["A"]]
    retained = [r["event"]["text"] for r in router.undelivered]
    assert sorted(delivered + retained) == ["m1", "m2", "m3"]
    assert delivered == ["m1"]


# --- real socket: the hub's _Client delivery over an AF_UNIX stream ---------


async def _socket_streams(*, buffer=None):
    """(hub reader, hub writer, peer reader, peer writer) over one AF_UNIX pair."""
    hub_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    if buffer is not None:
        hub_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, buffer)
        peer_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
    reader, writer = await asyncio.open_unix_connection(sock=hub_sock, limit=1 << 21)
    peer_reader, peer_writer = await asyncio.open_unix_connection(sock=peer_sock, limit=1 << 24)
    return reader, writer, peer_reader, peer_writer


async def _socket_client(generation):
    reader, writer, peer_reader, peer_writer = await _socket_streams(buffer=4096)
    client = _Client(generation, reader, writer, asyncio.Lock(), {})
    return client, peer_reader, peer_writer


async def _events_read(client, peer_reader, peer_writer):
    client.writer.close()
    lines = []
    while line := await asyncio.wait_for(peer_reader.readline(), 5):
        lines.append(json.loads(line))
    peer_writer.close()
    return [m["record"]["event"]["text"] for m in lines if m.get("type") == "event"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["write-lock", "drain"])
async def test_caller_cancellation_during_socket_write_or_drain_still_delivers_once(phase):
    received = {"A": []}
    router, stamped = await _owned_by_a(received)
    client, peer_reader, peer_writer = await _socket_client("B")
    router.attach("B", client.deliver)
    if phase == "write-lock":
        await client.write_lock.acquire()  # the event is not yet written
    else:
        # Fill the socket so the event's write lands in the transport buffer
        # and its drain blocks until the peer reads.
        client.writer.write(json.dumps({"type": "filler", "pad": "x" * (4 << 20)}).encode() + b"\n")

    first = _handoff(router, stamped)
    await _settle()
    assert not first.done()
    if phase == "drain":
        assert client.write_lock.locked() and client.writer.transport.get_write_buffer_size() > 0
    await _cancel(first)
    if phase == "write-lock":
        client.write_lock.release()

    reading = asyncio.create_task(_events_read_after_retry(router, stamped, client, peer_reader, peer_writer))
    assert await asyncio.wait_for(reading, 10) == ["m1"]
    assert router.undelivered == []
    assert router.owner_for("busy") == "B"


async def _events_read_after_retry(router, stamped, client, peer_reader, peer_writer):
    # Drain the peer concurrently so a blocked hub-side drain can finish.
    lines = []

    async def pump():
        while line := await peer_reader.readline():
            lines.append(json.loads(line))

    pumping = asyncio.create_task(pump())
    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    client.writer.close()
    await asyncio.wait_for(pumping, 5)
    peer_writer.close()
    return [m["record"]["event"]["text"] for m in lines if m.get("type") == "event"]


async def _attach_gateway(server, processed):
    """A real hub-client gateway generation served by *server* over AF_UNIX.

    Every turn its gateway actually starts is recorded in *processed* as
    ``(generation, text)`` — admission into processing, not frames on the wire.
    """
    hub_reader, hub_writer, reader, writer = await _socket_streams()
    serving = asyncio.create_task(server._serve_client(hub_reader, hub_writer))
    gateway = DiscordHubClientAdapter(PlatformConfig(token="fake-token", typing_indicator=False))

    async def open_socket():
        gateway._reader, gateway._writer = reader, writer

    async def handler(event):
        processed.append((gateway._generation_id, event.text))

    gateway._open_socket = open_socket
    gateway.set_message_handler(handler)
    assert await gateway.connect()
    return gateway, serving


async def _quiesce(server, gateway):
    """Every frame the hub wrote so far was read, admitted and processed."""
    while any(not task.done() for task in server._rpc_tasks):
        await asyncio.gather(*server._rpc_tasks, return_exceptions=True)
    # One in-order socket: the ping reply follows every earlier event frame.
    await gateway._call("ping")
    tasks = lambda: [t for t in (*gateway._inbound_tasks, *gateway._background_tasks) if not t.done()]
    while pending := tasks():
        await asyncio.gather(*pending, return_exceptions=True)


async def _detach_gateway(gateway, serving):
    await BasePlatformAdapter.cancel_background_tasks(gateway)
    await gateway.disconnect()
    await asyncio.wait_for(serving, 5)


def _hub_server(tmp_path):
    server = DiscordHubServer(tmp_path / "unused.sock")

    class FakeDiscordConnection:
        """Hub-side Discord transport: every adapter RPC (typing, lifecycle) is a no-op."""

        def __getattr__(self, _name):
            async def noop(*_args, **_kwargs):
                return None
            return noop

    async def fake_attach(generation_id, config_data, *_args, **_kwargs):
        server._adapters[_token_key(config_data["token"])] = FakeDiscordConnection()

    server._attach_adapter = fake_attach
    return server


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_drain_cancelled_after_write_is_processed_once_across_generations(tmp_path):
    """B reads a delivery whose hub-side drain was cancelled after the write.

    The hub cannot tell from its own write whether B got the frame; B's
    admission must still be the only one once B detaches and C replays.
    """
    server = _hub_server(tmp_path)
    processed = []
    b, serving_b = await _attach_gateway(server, processed)
    c = serving_c = None
    try:
        hub_b = server._clients[b._generation_id]
        drain = hub_b.writer.drain

        async def cancelled_after_write():
            hub_b.writer.drain = drain
            raise asyncio.CancelledError

        hub_b.writer.drain = cancelled_after_write
        source = SessionSource(platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7")
        record = serialize_drain_event(
            "agent:main:discord:42", MessageEvent(text="m1", source=source, message_id="d1"))
        await server.router.route(record["session_key"], record)
        await _quiesce(server, b)
        assert processed == [(b._generation_id, "m1")]

        await _detach_gateway(b, serving_b)
        c, serving_c = await _attach_gateway(server, processed)
        await server.router.replay_undelivered()
        await _quiesce(server, c)

        assert [text for _generation, text in processed] == ["m1"]
        assert processed == [(b._generation_id, "m1")]
        assert server.router.undelivered == []
    finally:
        for gateway, serving in ((b, serving_b), (c, serving_c)):
            if gateway is not None and not serving.done():
                await _detach_gateway(gateway, serving)


class _CancellingLock:
    async def __aenter__(self):
        raise asyncio.CancelledError

    async def __aexit__(self, *_exc):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before-write", "during-drain"])
async def test_callback_cancellation_on_socket_is_retained_not_rerouted(phase):
    received = {"A": [], "C": []}
    router, stamped = await _owned_by_a(received)
    client, peer_reader, peer_writer = await _socket_client("B")
    if phase == "before-write":
        client.write_lock = _CancellingLock()
    else:
        async def cancelled_drain():
            raise asyncio.CancelledError
        client.writer.drain = cancelled_drain  # the bytes already went out
    router.attach("B", client.deliver)

    first = _handoff(router, stamped)
    await asyncio.wait([first])
    assert first.result() is True
    # Ambiguous outcome: retained once, never re-sent to another generation.
    router.attach("C", _delivery(received, "C"))
    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert received["C"] == []
    assert [r["event"]["text"] for r in router.undelivered] == ["m1"]
    on_wire = await _events_read(client, peer_reader, peer_writer)
    assert on_wire == ([] if phase == "before-write" else ["m1"])
