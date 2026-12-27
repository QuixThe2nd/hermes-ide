"""A background result that finishes on a draining gateway goes to its successor at once.

Incident: two delegations finished minutes after a restart. The hub refused their handoff without
a word, because they carried the id of a user message that another gateway had served, and the
draining gateway kept asking until it closed. The hub, its clients and the ledger are real here.
"""

import asyncio
import logging
import queue

import pytest

from gateway.completion_settlement import CompletionSettlement
from gateway.overlap_restart import handoff_overlap_event
from gateway.platforms.event import MessageEvent, ProcessingOutcome, settle_replay_completion
from gateway.run_drain_queue import serialize_drain_event
from plugins.platforms.discord.hub import DiscordSessionRouter
from tests.gateway.test_completion_admission import pending
from tests.gateway.test_overlap_handoff_outcome import KEY, SOURCE, world  # noqa: F401
from tests.gateway.test_restart_background_accounting import _delegation_state, _watch  # noqa: F401
from tools import async_delegation as ad
from tools.process_registry import process_registry

ANCHOR = "1002"


def _join(world, name):  # noqa: F811
    """A generation whose turns settle the result they receive, as the launch of the agent run does."""
    generation = world.generation(name)
    turn = generation.runner._handle_message_with_agent

    async def launch(event, *args):
        settle_replay_completion(event, ProcessingOutcome.SUCCESS)
        return await turn(event, *args)

    generation.runner._handle_message_with_agent = launch
    return generation.attach()


async def _user_message(world, generation):  # noqa: F811
    """The last user message of the chat, served by this generation: results answer it."""
    await world.hub.server.router.route(
        KEY, serialize_drain_event(KEY, MessageEvent(text="hi", source=SOURCE, message_id=ANCHOR)))
    await generation.settle()
    world.turns.clear()


async def _restart(world, *, anchor):  # noqa: F811
    """A draining gateway and its attached successor; the anchor was served by the one named."""
    if anchor == "older":
        await _user_message(world, _join(world, "older"))
        world.hub.server.router.detach("older")
    old = _join(world, "old")
    if anchor == "old":
        await _user_message(world, old)
    new = _join(world, "new")
    old.drain().adapter.mark_overlap_successor_ready()
    if anchor == "new":
        await _user_message(world, new)
    return old, new


def _break_handoffs(adapter, how):
    call = adapter._call

    async def broken(method, params=None):
        if method != "handoff" or how is None:
            return await call(method, params)
        if how == "refused":
            return False
        await call(method, params)
        raise ConnectionError("the acknowledgement was lost")

    adapter._call = broken


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor, results, handoffs, successor_dies", [
    ("new", 1, None, False),
    ("older", 1, None, False),
    ("old", 2, None, False),
    ("old", 1, "refused", False),
    ("old", 1, "ack lost", False),
    ("new", 1, None, True),
], ids=["anchor-of-successor", "anchor-of-older", "siblings", "hub-refuses", "ack-lost", "successor-dies"])
async def test_finished_delegation_leaves_the_draining_gateway(
    _delegation_state, world, monkeypatch, anchor, results, handoffs, successor_dies,  # noqa: F811
):
    old, taker = await _restart(world, anchor=anchor)
    _break_handoffs(old.adapter, handoffs)
    names = [f"deleg_{number}" for number in range(results)]

    def states():
        return [ad.get_durable_delegation(name)["delivery_state"] for name in names]

    for name in names:
        assert await old.runner._deliver_completion_notification(
            f"result {name}", {**pending(KEY, name), "message_id": ANCHOR}) is True
    await old.settle()
    assert KEY not in old.adapter._active_sessions
    if successor_dies:
        world.hub.server.router.detach("new")
        taker = _join(world, "newer")
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    await _watch(taker.runner, until=lambda: set(states()) == {"delivered"})
    await taker.settle()

    assert states() == ["delivered"] * results
    assert {turn.by for turn in world.turns} == {taker.adapter._generation_id}
    text = "\n".join(turn.text for turn in world.turns)
    assert [text.count(f"COMPLETE — {name}]") for name in names] == [1] * results


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["", "\n\nand the logs?"], ids=["result-only", "with-user-message"])
async def test_a_queued_result_never_returns_without_the_message_it_absorbed(_delegation_state, world, asked):  # noqa: F811
    old, new = await _restart(world, anchor=None)
    settlement = CompletionSettlement(old.runner, "result")
    evt = pending(KEY, "deleg_a")
    assert ad.claim_completion_delivery("deleg_a", "claim")
    settlement.add(evt, "claim")
    event = MessageEvent(text="result" + asked, source=SOURCE, internal=True)
    event._gateway_replay_completion = settlement
    old.adapter._session_versions[KEY] = (await old.adapter._call("register", {"session_key": KEY}))["version"]

    assert await handoff_overlap_event(old.runner, event, KEY) is True
    await new.settle()

    state = ad.get_durable_delegation("deleg_a")["delivery_state"]
    assert (state, [turn.text for turn in world.turns]) == (
        ("delivered", ["result" + asked]) if asked else ("pending", []))


def _process_completion(name):
    return {"type": "completion", "session_id": name, "started_at": 1.0, "session_key": KEY, "command": "make",
            "exit_code": 0, "output": "", "message_id": ANCHOR}


@pytest.mark.asyncio
@pytest.mark.parametrize("names, lost", [(["P1"], None), (["P1", "P2"], None), (["P1"], "handoff"), (["P1"], "route")],
                         ids=["one", "siblings", "handoff-ack-lost", "route-ack-lost"])
async def test_process_completion_runs_once_on_the_successor(_delegation_state, world, names, lost):  # noqa: F811
    """A process has no ledger row, so its completion goes through the hub, by its own name there."""
    old, new = await _restart(world, anchor="new")
    if lost == "route":
        await new.adapter._call("register", {"session_key": KEY})
    call, losses = old.adapter._call, [lost]

    async def lossy(method, params=None):
        answer = await call(method, params)
        if method in losses:
            losses.remove(method)
            raise ConnectionError("the acknowledgement was lost")
        return answer

    old.adapter._call = lossy
    for name in names:
        for _offer in range(3):  # its watcher offers it again until the adapter takes it
            if await old.runner._deliver_completion_notification(f"done {name}", _process_completion(name)):
                break
        await old.settle()
        await new.settle()

    assert [(turn.by, turn.text) for turn in world.turns] == [("new", f"done {name}") for name in names]
    assert lost not in losses or lost is None
    assert KEY not in old.adapter._active_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["", "\n\nand the logs?"], ids=["result-only", "with-user-message"])
async def test_result_finished_before_the_successor_attaches_runs_there(_delegation_state, world, asked):  # noqa: F811
    """The hub keeps it and hands it out itself once the successor is there."""
    router, old = world.hub.server.router, _join(world, "old")
    old.drain().adapter.mark_overlap_successor_ready()
    if asked:
        old.adapter._session_versions[KEY] = (await old.adapter._call("register", {"session_key": KEY}))["version"]
        event = MessageEvent(text="done P1" + asked, source=SOURCE, internal=True, message_id=ANCHOR,
                             ledger_message_id="watch:completion:P1:1.0")
        assert await handoff_overlap_event(old.runner, event, KEY) is True
    else:
        assert await old.runner._deliver_completion_notification("done P1", _process_completion("P1")) is True
        await old.settle()
    assert len(router.undelivered) == 1

    new = _join(world, "new")
    await router.replay_undelivered()
    await new.settle()

    assert [(turn.by, turn.text) for turn in world.turns] == [("new", "done P1" + asked)]
    assert router.undelivered == []


class _BareHub:
    """A router with a store and scripted sockets; ``got`` lists every frame written, also into a failing one."""

    def __init__(self, store):
        self.store, self.got = store, []
        self.start()

    def start(self):
        self.router = DiscordSessionRouter()
        self.router.bind_store(self.store)

    def attach(self, name, *, fails=False, gate=None):
        async def write(_key, record):
            self.got.append((name, record["event"]["text"]))
            if gate is not None:
                await gate.wait()
            if fails:
                raise RuntimeError("the write failed")
        self.router.attach(name, write)

    async def offer(self, name, asked=""):
        return await self.router.route(KEY, self.record(name, asked))

    @staticmethod
    def record(name, asked=""):
        return serialize_drain_event(KEY, MessageEvent(
            text=name + asked, source=SOURCE, internal=True, message_id=ANCHOR, ledger_message_id=f"watch:completion:{name}:1"))

    def held(self):
        return [record["event"]["text"] for record in self.router.undelivered]


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["", "\n\nand the logs?"], ids=["result-only", "with-user-message"])
@pytest.mark.parametrize("why", ["nobody attached", "write failed", "hub restarted", "handed back"])
async def test_the_hub_delivers_a_retained_result_once(tmp_path, why, asked):
    hub = _BareHub(tmp_path / "held.json")
    if why in ("write failed", "handed back"):
        hub.attach("first", fails=why == "write failed")
    await hub.offer("P1", asked)
    if why == "handed back":
        assert await hub.router.handoff(KEY, "first", 1, hub.record("P1", asked), event_version=1)
    if why == "hub restarted":
        hub.start()
    assert await hub.offer("P1", asked) is not None  # its client asks again: no second copy
    assert hub.held() == ["P1" + asked]
    hub.got.clear()

    hub.attach("broken", fails=True)
    assert await hub.router.replay_undelivered() == 0
    assert hub.held() == ["P1" + asked]
    hub.router.detach("broken")
    hub.attach("new")
    assert await hub.router.replay_undelivered() == 1
    assert await hub.offer("P1", asked) == "new"
    assert (hub.got, hub.held()) == ([("broken", "P1" + asked), ("new", "P1" + asked)], [])
    hub.router.detach("new")
    hub.attach("newer")
    assert await hub.offer("P1", asked) == "newer"  # nobody can tell whether the turn ran


@pytest.mark.asyncio
async def test_a_cancelled_replay_keeps_every_result_it_did_not_reach(tmp_path):
    hub, gate = _BareHub(tmp_path / "held.json"), asyncio.Event()
    for name in ("P1", "P2", "P3"):
        await hub.offer(name)
    hub.attach("new", gate=gate)
    replay = asyncio.create_task(hub.router.replay_undelivered())
    for _ in range(20):
        await asyncio.sleep(0)
    replay.cancel()
    gate.set()
    await asyncio.gather(replay, return_exceptions=True)
    await hub.router.replay_undelivered()
    assert (hub.got, hub.held()) == ([("new", name) for name in ("P1", "P2", "P3")], [])


@pytest.mark.asyncio
async def test_a_receipt_drops_only_the_result_it_names(tmp_path):
    """Results of one chat answer the same user message, so its id does not tell them apart."""
    hub = _BareHub(tmp_path / "held.json")
    hub.attach("new", fails=True)
    for name in ("P1", "P2"):
        await hub.offer(name)
    assert await hub.router.confirm_delivery(KEY, "new", 2)  # P2 arrived although its write failed
    assert (hub.held(), await hub.offer("P2")) == (["P1"], "new")
    hub.router.detach("new")
    hub.attach("newer")
    hub.got.clear()
    await hub.router.replay_undelivered()
    await hub.offer("P2")
    assert hub.got == [("newer", "P1"), ("newer", "P2")]


@pytest.mark.asyncio
async def test_hub_says_once_why_it_refuses_a_handoff(world, caplog):  # noqa: F811
    old, _new = await _restart(world, anchor="new")
    record = serialize_drain_event(KEY, MessageEvent(text="hi", source=SOURCE, message_id=ANCHOR))
    with caplog.at_level(logging.WARNING, logger="plugins.platforms.discord.hub"):
        for _attempt in range(3):
            assert not await world.hub.server.router.handoff(KEY, "old", 1, record)
            assert not await world.hub.server.router.handoff(KEY, "old", 1, record, event_version=99)
    refusals = [entry.getMessage() for entry in caplog.records if "refused to take" in entry.getMessage()]
    assert len(refusals) == 2 and all(KEY in text and "generation old" in text for text in refusals)
