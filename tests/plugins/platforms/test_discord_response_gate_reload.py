"""``discord.response_gate`` edits reach the running adapter through the real config watcher.

Every case edits a real ``config.yaml`` under a live watcher task. ``reaction_gate`` shares that
watcher, so edits that must NOT move the response gate also move the reaction gate's channel:
seeing the new channel proves the edit was processed before the assertions run.
"""

import asyncio
import json
import logging
import os
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import yaml

from agent import secret_scope
from gateway.config import Platform, load_gateway_config
from gateway.platforms.helpers import cancel_task
from gateway.run import GatewayRunner, _profile_runtime_scope
from hermes_cli import managed_scope
from plugins.platforms.discord import reaction_gate_reload
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.hub import DiscordHubServer
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from plugins.platforms.discord.response_gate import (
    ADDRESSES_BOT_KEY, CONTINUES_THREAD_KEY, JOINS_BOT_THREAD_KEY, NOISE_KEY, JevDecisionClient,
)


def gate(**overrides):
    return {"channels": ["555"], "mode": "enforce", **overrides}


def document(response, reaction_channel="r0", spelling=("discord",)):
    block = {"enabled": True, "reaction_gate": {"enabled": True, "channels": [reaction_channel]}}
    if response is not None:
        block["response_gate"] = response
    for key in reversed(spelling):
        block = {key: block}
    return yaml.safe_dump(block)


def save(path, text):
    """Write *text* with a strictly newer mtime, whatever the filesystem's resolution."""
    previous = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(max(previous, path.stat().st_mtime_ns) + 2_000_000_000,) * 2)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def edit(live, response, reaction_channel, **kwargs):
    """Save an edit and wait until the watcher has applied its reaction gate."""
    save(live.path, document(response, reaction_channel, **kwargs))
    await until(
        lambda: (reaction := live.adapter._reaction_gate) and reaction.config.channels == (reaction_channel,)
    )


async def ask(adapter, message_id, text="can someone check this?", channel=555):
    """One ambient message through the adapter's own gate entry point."""
    message = SimpleNamespace(
        id=message_id, content=text, attachments=[], reference=None, mentions=[], role_mentions=[],
        channel=SimpleNamespace(id=channel, name=f"channel-{channel}", parent_id=None), guild=None,
        author=SimpleNamespace(id=7, display_name="Alice", name="Alice", bot=False),
    )
    probe = adapter._response_gate_candidate(message, admitted=False)
    return await adapter._response_gate_apply(message, probe or {})


def reload_warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and "reload" in r.getMessage()]


class LiveAdapter(DiscordAdapter):
    """The real adapter with only the Discord websocket left out of connect()."""

    async def connect(self):
        user = SimpleNamespace(id=99, display_name="Winnie", name="winnie")
        self._client = SimpleNamespace(user=user)
        self._post_jev_notice = AsyncMock()
        self._capture_response_gate_credential()
        self._response_gate_init()
        self._reaction_gate_init()
        self._reaction_gate_start_reload_watcher()
        return True

    async def disconnect(self):
        await cancel_task(self._reaction_gate_reload_task)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(reaction_gate_reload, "REACTION_GATE_RELOAD_POLL_SECONDS", 0.02)


@pytest.fixture
def judge(monkeypatch):
    """The remote judge: scores every candidate 0.8 as addressed, once ``open`` is set."""
    record = SimpleNamespace(states=[], keys=set(), asked=asyncio.Event(), open=asyncio.Event())
    record.open.set()

    async def request(client, state, *, chat_id=None, questions=None):
        record.states.append(state)
        record.keys.add(client._credential)
        record.asked.set()
        await record.open.wait()
        scores = {ADDRESSES_BOT_KEY: 0.8, CONTINUES_THREAD_KEY: 0.0, JOINS_BOT_THREAD_KEY: 0.0, NOISE_KEY: 0.0}
        return {"answers": {key: {"type": "noul", "noul": value} for key, value in scores.items()}}

    monkeypatch.setattr(JevDecisionClient, "_request", request)
    return record


@pytest.fixture
def managed(tmp_path, monkeypatch):
    path = tmp_path / "managed" / "config.yaml"
    path.parent.mkdir()
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(path.parent))
    managed_scope.invalidate_managed_cache()
    yield path
    managed_scope.invalidate_managed_cache()


@pytest_asyncio.fixture
async def start(tmp_path, monkeypatch):
    """Start an adapter the way a gateway does: config from the loader, then the live watcher."""
    adapters = []

    async def _start(response, reaction_channel="r0", *, home="home", **kwargs):
        path = tmp_path / home / "config.yaml"
        path.parent.mkdir(exist_ok=True)
        save(path, document(response, reaction_channel, **kwargs))
        monkeypatch.setenv("HERMES_HOME", str(path.parent))
        monkeypatch.setenv("LITELLM_API_KEY", f"{home} key")
        adapter = LiveAdapter(load_gateway_config().platforms[Platform.DISCORD])
        adapters.append(adapter)
        await adapter.connect()
        await asyncio.sleep(0)  # the watcher's boot reconcile
        return SimpleNamespace(adapter=adapter, path=path, key=f"{home} key")

    yield _start
    for adapter in adapters:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_edits_change_channels_cutoffs_and_mode_live(start, judge, monkeypatch, caplog):
    live = await start(gate())
    adapter = live.adapter
    assert await ask(adapter, 1, channel=777) is None  # not listed: never judged
    monkeypatch.setenv("LITELLM_API_KEY", "another profile's key")

    with caplog.at_level(logging.INFO):
        await edit(live, gate(channels=["555", "777"]), "r1")
    assert await ask(adapter, 2, channel=777) is True
    applied = [r.getMessage() for r in caplog.records if "response_gate" in r.getMessage()]
    assert len(applied) == 1
    assert applied[0].endswith("response_gate reloaded: mode=enforce, 2 channel(s)")

    await edit(live, gate(addresses_bot_min=0.9), "r2")
    assert await ask(adapter, 3) is False

    await edit(live, gate(mode="shadow"), "r3")
    assert await ask(adapter, 4) is None
    adapter._response_gate_init()  # every Discord READY rebuilds the gate
    assert adapter._response_gate.mode == "shadow"
    assert judge.keys == {live.key}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["yaml", "root", "missing", "managed", "block"])
async def test_failed_reload_keeps_the_running_gate_and_warns_once(start, managed, caplog, failure):
    live = await start(gate())
    running = live.adapter._response_gate
    break_config = {
        "yaml": lambda: save(live.path, "discord: [hunter2"),
        "root": lambda: save(live.path, "- hunter2\n"),
        "missing": live.path.unlink,
        "managed": lambda: save(managed, "discord: [hunter2"),
        "block": lambda: save(live.path, document(gate(mode="hunter2"))),
    }

    break_config[failure]()
    await until(lambda: reload_warnings(caplog))
    assert live.adapter._response_gate is running

    save(managed, "{}\n")
    await edit(live, gate(channels=["777"]), "r1")
    assert live.adapter._response_gate.selects({"777"})
    assert len(reload_warnings(caplog)) == 1
    assert "hunter2" not in caplog.text


@pytest.mark.asyncio
async def test_each_gate_follows_only_its_own_block(start, caplog):
    live = await start(gate())
    adapter, running = live.adapter, live.adapter._response_gate

    await edit(live, gate(mode="loud"), "r1")  # invalid here, valid for the reaction gate
    assert adapter._response_gate is running
    await edit(live, gate(mode="loud"), "r2")  # still invalid: not a new failure
    assert len(reload_warnings(caplog)) == 1
    assert "mode" in reload_warnings(caplog)[0].getMessage()

    reaction = adapter._reaction_gate
    save(live.path, document(gate(channels=["777"]), "*"))  # invalid for the reaction gate
    await until(lambda: adapter._response_gate is not running)
    assert adapter._reaction_gate is reaction

    replaced = adapter._response_gate
    await edit(live, gate(channels=["777"]), "r3")
    assert adapter._response_gate is replaced


@pytest.mark.asyncio
@pytest.mark.parametrize("off", [None, gate(enabled=False)], ids=["absent", "disabled"])
async def test_gate_turns_on_and_off_live(start, judge, off):
    live = await start(off)
    assert await ask(live.adapter, 1) is None

    await edit(live, gate(), "r1")
    assert await ask(live.adapter, 2) is True

    await edit(live, off, "r2")
    assert live.adapter._response_gate is None
    assert await ask(live.adapter, 3) is None


@pytest.mark.asyncio
async def test_swap_keeps_recent_messages_within_the_new_window(start, judge):
    live = await start(gate())
    for message_id, text in enumerate(("one", "two", "three")):
        await ask(live.adapter, message_id, text)

    await edit(live, gate(context_messages=2), "r1")
    await ask(live.adapter, 4, "four")

    assert [entry["content"] for entry in judge.states[-1]["recent_messages"]] == ["two", "three"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [None, gate(mode="shadow", channels=["777"])], ids=["off", "swapped"])
async def test_decision_in_flight_finishes_on_the_gate_it_started_with(start, judge, replacement):
    live = await start(gate())
    judge.open.clear()
    decision = asyncio.create_task(ask(live.adapter, 1))
    await judge.asked.wait()

    await edit(live, replacement, "r1")
    judge.open.set()

    assert await decision is True
    assert live.adapter._response_gate_admitted(SimpleNamespace(id=1))


@pytest.mark.asyncio
async def test_accepted_reload_clears_only_its_own_boot_warning(start):
    live = await start(gate(mode="loud"), "*")
    adapter = live.adapter
    runner = SimpleNamespace()
    GatewayRunner._collect_profile_gate_warnings(
        runner, adapter._reaction_gate_profile_name,
        SimpleNamespace(platforms={Platform.DISCORD: adapter.config}),
    )
    runner.clear_gate_config_warning = partial(GatewayRunner.clear_gate_config_warning, runner)
    adapter.gateway_runner = runner
    assert len(runner._gate_config_warnings) == 2

    save(live.path, document(gate(), "*"))
    await until(lambda: adapter._response_gate is not None)

    assert len(runner._gate_config_warnings) == 1
    assert "reaction_gate" in runner._gate_config_warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spelling",
    [("discord",), ("platforms", "discord"), ("gateway", "platforms", "discord"), ("gateway", "discord")],
    ids=".".join,
)
async def test_live_edit_resolves_like_a_restart(start, managed, spelling):
    live = await start(None, spelling=spelling)
    pinned = {"response_gate": {"noise_max": 0.1}}
    for key in reversed(spelling):
        pinned = {key: pinned}
    save(managed, yaml.safe_dump(pinned))

    await edit(live, gate(noise_max=0.9), "r1", spelling=spelling)

    managed_scope.invalidate_managed_cache()
    restarted = load_gateway_config().platforms[Platform.DISCORD].response_gate
    assert live.adapter._response_gate.config == restarted
    assert restarted.noise_max == 0.1


@pytest.mark.asyncio
async def test_gate_from_legacy_gateway_json_stays_the_base_under_config_yaml(start, tmp_path):
    """Startup overlays config.yaml onto gateway.json, so a reload has to as well."""
    nested = {"spelling": ("platforms", "discord")}
    (tmp_path / "home").mkdir()
    legacy = {"platforms": {"discord": {"response_gate": gate()}}}
    (tmp_path / "home" / "gateway.json").write_text(json.dumps(legacy), encoding="utf-8")

    live = await start(None, **nested)
    assert live.adapter._response_gate.selects({"555"})
    await edit(live, gate(channels=["777"]), "r1", **nested)
    assert live.adapter._response_gate.selects({"777"})
    await edit(live, None, "r2", **nested)
    assert live.adapter._response_gate.selects({"555"})


async def _edit_in_turn(first, second):
    """A→B→A: each edit moves its own profile's gate and leaves the other one alone."""
    for step, (edited, other) in enumerate(((first, second), (second, first), (first, second))):
        untouched, channel = other.adapter._response_gate, f"step-{step}"
        await edit(edited, gate(channels=[channel]), channel)
        assert edited.adapter._response_gate.selects({channel})
        assert edited.adapter._response_gate.client._credential == edited.key
        assert other.adapter._response_gate is untouched


@pytest.mark.asyncio
async def test_profiles_in_one_process_follow_their_own_file(start):
    await _edit_in_turn(await start(gate(), home="a"), await start(gate(), home="b"))


@pytest_asyncio.fixture
async def hub(tmp_path, monkeypatch, short_af_unix_path):
    """A live hub whose own process home is the default profile, with that profile's config."""
    monkeypatch.setattr("plugins.platforms.discord.adapter.DiscordAdapter", LiveAdapter)
    home = tmp_path / "default"
    home.mkdir()
    save(home / "config.yaml", document(gate(channels=["default-channel"])))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("LITELLM_API_KEY", "default key")
    secret_scope.set_multiplex_active(True)
    server = DiscordHubServer(short_af_unix_path)
    await server.start()
    yield SimpleNamespace(server=server, home=home)
    await server.stop()
    secret_scope.set_multiplex_active(False)


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_hub_adapters_follow_their_owning_profile(hub, short_af_unix_path):
    attached, clients = [], []
    try:
        for profile in ("alpha", "beta"):
            home = hub.home / "profiles" / profile
            home.mkdir(parents=True)
            save(home / "config.yaml", document(gate()))
            with _profile_runtime_scope(home, prepared_secret_scope={"LITELLM_API_KEY": f"{profile} key"}):
                config = load_gateway_config().platforms[Platform.DISCORD]
                config.token = f"{profile}-token"
                client = DiscordHubClientAdapter(config)
                client._socket_path, client._owner_profile = short_af_unix_path, profile
                clients.append(client)
                assert await client.connect()
            adapter = list(hub.server._adapters.values())[-1]
            attached.append(SimpleNamespace(adapter=adapter, path=home / "config.yaml", key=f"{profile} key"))
        await _edit_in_turn(*attached)
    finally:
        for client in clients:
            await client.disconnect()


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
@pytest.mark.parametrize("adopts_default", [False, True])
async def test_attach_without_a_reload_scope_never_borrows_the_default_profile_gate(hub, adopts_default):
    """An older gateway names no config file, so the hub cannot know which one owns its gate."""
    path = hub.home / "config.yaml"
    wire = {"enabled": True, "token": "shared-token", "response_gate": gate(channels=["alpha-channel"])}
    if adopts_default:
        scope = {"config_path": str(path), "managed_dir": None, "managed_env": None}
        await hub.server._attach_adapter("g1", wire, "default", None, "key", reaction_gate_reload=scope)
        await asyncio.sleep(0)
    await hub.server._attach_adapter("g2", wire, "alpha", None, "key")
    live = SimpleNamespace(adapter=next(iter(hub.server._adapters.values())), path=path)

    await edit(live, gate(channels=["default-edited"]), "r1")

    assert live.adapter._response_gate.config.channels == ("alpha-channel",)
