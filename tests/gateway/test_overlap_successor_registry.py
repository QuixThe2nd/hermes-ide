"""Behavior tests for hub-owned overlap successor attestation."""

import asyncio
import json
import os
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest

import gateway.overlap_registry as registry_module
from gateway.generations import array_from_registry
from gateway.overlap_registry import OverlapSuccessorRegistry, read_live_rows
from gateway.overlap_restart import generation_array_for_runner
from gateway.status import get_process_start_time
from hermes_constants import get_process_hermes_home


def test_unknown_spawn_fingerprint_does_not_prune_before_live_attach(monkeypatch, tmp_path):
    successor_pid = 5150
    attached_start_time = 123456
    live_starts = {successor_pid: None, os.getpid(): 700}
    monkeypatch.setattr(
        registry_module, "get_process_start_time", lambda pid: live_starts.get(pid)
    )
    registry = OverlapSuccessorRegistry()

    with pytest.raises(RuntimeError, match="not spawned"):
        registry.attach(
            pid=9999,
            start_time=attached_start_time,
            gateway_home=str(tmp_path),
            generation_id="foreign",
            peer_pid=9999,
        )

    # Popen may return before the child's process fingerprint is available.
    registry.record_spawn(successor_pid, str(tmp_path), predecessor_pid=4242)
    assert registry.snapshot() == []

    live_starts[successor_pid] = attached_start_time
    registry.attach(
        pid=successor_pid,
        start_time=attached_start_time,
        gateway_home=str(tmp_path),
        generation_id="successor",
        peer_pid=successor_pid,
    )

    for _ in range(2):
        successors = registry.snapshot()
        assert len(successors) == 1
        assert successors[0]["pid"] == successor_pid
        assert successors[0]["start_time"] == attached_start_time
        assert successors[0]["state"] == "attached"

    # A live process with a different birth fingerprint is a reused PID.
    live_starts[successor_pid] = attached_start_time + 1
    assert registry.snapshot() == []


def test_sync_reader_returns_live_row_the_hub_mirrored(tmp_path):
    """Teardown's sync reader must see a live successor the hub wrote to disk."""
    from gateway.overlap_registry import read_live_rows
    from gateway.status import get_process_start_time

    me = os.getpid()
    state_path = tmp_path / "hub-overlap-successors.json"
    registry = OverlapSuccessorRegistry(state_path=state_path)
    registry.record_spawn(me, str(tmp_path), predecessor_pid=4242)
    registry.attach(
        pid=me,
        start_time=get_process_start_time(me),
        gateway_home=str(tmp_path),
        generation_id="successor",
        peer_pid=me,
    )

    rows = read_live_rows(state_path)

    assert [(row["pid"], row["state"]) for row in rows] == [(me, "attached")]
    assert rows[0]["predecessor_pid"] == 4242


class _Line:
    """Gateways A -> B -> C -> D of one home; D is this process. A was not spawned by the hub."""

    a, b, c, d = 910_001, 910_002, 910_003, os.getpid()

    def __init__(self, monkeypatch, state_path):
        self.live = {self.a: 10, self.b: 20, self.c: 30, self.d: get_process_start_time(self.d)}
        monkeypatch.setattr(registry_module, "get_process_start_time", self.live.get)
        monkeypatch.setattr("gateway.generations._pid_alive", self.live.__contains__)
        monkeypatch.setattr("plugins.platforms.discord.hub.default_socket_path",
                            lambda: state_path.with_name("hub.sock"))
        self.state_path = state_path
        self.registry = OverlapSuccessorRegistry(state_path=state_path)
        for predecessor, pid in ((self.a, self.b), (self.b, self.c), (self.c, self.d)):
            self.spawn(pid, predecessor, get_process_hermes_home())

    def spawn(self, pid, predecessor, home):
        self.registry.record_spawn(pid, str(home), predecessor_pid=predecessor)
        self.registry.attach(pid=pid, start_time=self.live[pid], gateway_home=str(home),
                             generation_id=f"generation-{pid}")

    def exits(self, *pids):
        for pid in pids:
            del self.live[pid]
            self.registry.snapshot()  # the hub prunes an exited gateway when it is next asked

    def restart_hub(self):
        self.registry = OverlapSuccessorRegistry(state_path=self.state_path)

    async def d_may_start(self, *, hub_answers=True):
        """D's own answer, from the hub or, without one, from the hub's mirror file."""
        async def call(_method, _params):
            if not hub_answers:
                raise ConnectionError("the hub is gone")
            return {"successors": self.registry.snapshot()}

        hub_client = SimpleNamespace(supports_overlap_restart=True, _running=True, _call=call)
        runner = SimpleNamespace(adapters={"discord": hub_client}, _profile_adapters={},
                                 _overlap_predecessor_pid=self.c, _draining=False)
        return (await generation_array_for_runner(runner)).may_start_shared_adapters(self.d)


@pytest.fixture
def line(monkeypatch, tmp_path):
    return _Line(monkeypatch, tmp_path / "hub-overlap-successors.json")


@pytest.mark.parametrize("hub_answers", [True, False], ids=["hub", "hub_unreachable"])
@pytest.mark.parametrize("hub_restarts", [False, True], ids=["same_hub", "restarted_hub"])
@pytest.mark.parametrize("exits", ["c", "bc", "cb"])
@pytest.mark.asyncio
async def test_newest_waits_for_the_oldest_gateway_whatever_exited_between(
    line, exits, hub_restarts, hub_answers,
):
    """C's exit took the link to B and A with it, and D connected WhatsApp while A held it."""
    line.exits(*(getattr(line, name) for name in exits))
    if hub_restarts:
        line.restart_hub()
    assert not await line.d_may_start(hub_answers=hub_answers)

    line.exits(*(pid for pid in (line.a, line.b) if pid in line.live))
    assert await line.d_may_start(hub_answers=hub_answers)


@pytest.mark.asyncio
async def test_records_of_an_older_hub_get_their_lineage_on_reload(line):
    """The hub that wrote the file before the upgrade stored no lineage."""
    rows = json.loads(line.state_path.read_text())
    for row in rows:
        row.pop("ancestors", None)
    line.state_path.write_text(json.dumps(rows))
    line.restart_hub()

    line.exits(line.b, line.c)
    assert not await line.d_may_start()
    line.exits(line.a)
    assert await line.d_may_start()


@pytest.mark.asyncio
async def test_a_reused_pid_is_not_an_older_gateway(line):
    line.exits(line.b, line.c)
    line.live[line.a] += 1  # A exited, and an unrelated process got its PID
    assert await line.d_may_start()


@pytest.mark.asyncio
async def test_gateways_of_another_home_do_not_block(line, tmp_path):
    """One hub serves every home, so the rows of all of them reach D."""
    other_original, other_successor = 920_001, 920_002
    line.live |= {other_original: 5, other_successor: 6}
    line.spawn(other_successor, other_original, tmp_path / "another-home")
    line.exits(line.a, line.b, line.c)
    assert await line.d_may_start()


@pytest.mark.parametrize("view", ["hub", "mirror_file", "restarted_hub"])
@pytest.mark.parametrize("first", ["oldest", "middle"])
def test_an_exited_gateway_nobody_reaped_yet_is_not_alive(tmp_path, first, view):
    """The hub is the parent of the gateways it spawned: one that exited kept its pid and start time as a
    zombie, and WhatsApp stayed offline behind it."""
    state, home, me = tmp_path / "hub-overlap-successors.json", str(tmp_path), os.getpid()
    older = {name: subprocess.Popen(["sleep", "600"]) for name in ("oldest", "middle")}
    try:
        registry = OverlapSuccessorRegistry(state_path=state)
        registry.record_spawn(older["middle"].pid, home, older["oldest"].pid)
        registry.record_spawn(me, home, older["middle"].pid)

        def i_may_start_whatsapp():
            rows = {"hub": registry.snapshot, "mirror_file": lambda: read_live_rows(state),
                    "restarted_hub": lambda: OverlapSuccessorRegistry(state_path=state).snapshot()}[view]()
            array = array_from_registry(rows, me_pid=me, me_predecessor=older["middle"].pid, me_home=home)
            return array.may_start_shared_adapters(me)

        answers = [i_may_start_whatsapp()]
        for name in sorted(older, key=lambda name: name != first):
            older[name].kill()
            os.waitid(os.P_PID, older[name].pid, os.WEXITED | os.WNOWAIT)  # it exited and stays a zombie
            answers.append(i_may_start_whatsapp())
        assert answers == [False, False, True]
    finally:
        for process in older.values():
            process.kill()
            process.wait()


@pytest.mark.spawns_gateway_lookalike  # the child is a script that sleeps until this test ends it
def test_the_hub_reaps_a_gateway_it_spawned(monkeypatch, tmp_path):
    from plugins.platforms.discord.hub import DiscordHubServer

    stand_in = tmp_path / "stand-in"
    stand_in.write_text("#!/bin/sh\nexec sleep 600\n")
    stand_in.chmod(0o700)
    monkeypatch.setattr("gateway.restart.detached_restart_spawn_blocked", lambda: False)
    monkeypatch.setattr("gateway.restart._replacement_interpreter", lambda _root: (str(stand_in), None))
    hub = DiscordHubServer(tmp_path / "hub.sock")
    pid = asyncio.run(hub._spawn_gateway({"hermes_home": str(tmp_path), "predecessor_pid": os.getpid()}))["pid"]
    os.kill(pid, signal.SIGKILL)

    deadline = time.monotonic() + 20
    while get_process_start_time(pid) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert get_process_start_time(pid) is None
