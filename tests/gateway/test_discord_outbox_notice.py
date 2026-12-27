"""The one-time notice that the home server outbox takes plain messages.

Real adapters and real files; only the Discord connection is a stand-in.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig, ResponseGateConfig
from tests.gateway.test_discord_connect import FakeBot, discord_platform

TEXT = "You can now send plain messages here, no ping needed. Each one gets its own thread."
OUTBOX = {"channels": {"chat": {"outbox": "200"}}}


class HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Profile homes plus a fake Discord that outlives every adapter connected to it."""
    server = SimpleNamespace(sent=[], fetch_error=None, send_error=None, hang=False)

    class Bot(FakeBot):
        def get_channel(self, channel_id):
            return None

        async def fetch_channel(self, channel_id):
            await asyncio.sleep(0)  # lets concurrent connects overlap
            if server.fetch_error:
                raise server.fetch_error
            bot = self
            channel = SimpleNamespace(id=channel_id, name="outbox")

            async def send(content, **_):
                if server.hang:
                    await asyncio.Event().wait()
                if server.send_error:
                    raise server.send_error
                server.sent.append((channel_id, content))
                message = SimpleNamespace(id=len(server.sent), author=bot.user, channel=channel, content=content)
                await bot._events["on_message"](message)  # Discord echoes a bot's own messages
                return message

            channel.send = send
            return channel

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    monkeypatch.setattr("gateway.status.acquire_scoped_lock", lambda scope, identity, metadata=None: (True, None))
    monkeypatch.setattr("gateway.status.release_scoped_lock", lambda scope, identity: None)
    monkeypatch.setattr(discord_platform.Intents, "default", lambda: SimpleNamespace())
    monkeypatch.setattr(discord_platform.commands, "Bot", Bot)
    monkeypatch.setattr(discord_platform.DiscordAdapter, "_resolve_allowed_usernames", AsyncMock())
    monkeypatch.setattr(discord_platform.DiscordAdapter, "_command_sync_mutation_interval_seconds", lambda self: 0.0)

    def provision(profile="owner", state=OUTBOX):
        path = tmp_path / profile / "home_server" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(state if isinstance(state, str) else json.dumps(state), encoding="utf-8")

    async def connect(profile="owner", *, hub_home=None, gate=None, **extra):
        """A new adapter, as after a restart, given time to post."""
        from gateway.run import _profile_runtime_scope

        config = PlatformConfig(enabled=True, token="test-token", extra=extra, response_gate=gate)
        adapter = discord_platform.DiscordAdapter(config)
        adapter._profile_home = hub_home
        adapter.handle_message = AsyncMock()
        with _profile_runtime_scope(tmp_path / profile, prepared_secret_scope={}):
            assert await adapter.connect() is True
        for _ in range(20):
            await asyncio.sleep(0)
        adapter.handle_message.assert_not_awaited()
        return adapter

    async def restart(*args, **kwargs):
        await (await connect(*args, **kwargs)).disconnect()

    return SimpleNamespace(server=server, provision=provision, connect=connect, restart=restart, home=tmp_path)


@pytest.mark.asyncio
async def test_notice_is_posted_once_per_profile_home(rig):
    rig.provision()
    adapter = await rig.connect()
    assert rig.server.sent == [(200, TEXT)]
    await adapter._client._events["on_ready"]()  # Discord starts a new session on the same connection
    await adapter.disconnect()
    await rig.restart()
    assert len(rig.server.sent) == 1

    rig.provision("second", {"channels": {"chat": {"outbox": "300"}}})
    await rig.restart("second")
    assert rig.server.sent[1:] == [(300, TEXT)], "every profile's owner is told"


@pytest.mark.asyncio
async def test_concurrent_connects_post_once(rig):
    rig.provision()
    for adapter in await asyncio.gather(rig.connect(), rig.connect(), rig.connect()):
        await adapter.disconnect()
    assert len(rig.server.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["", '{"channels": {"chat": {"outbox": "20', {"channels": {"chat": {}}}],
                         ids=["empty", "truncated", "no-outbox"])
async def test_nothing_is_posted_without_a_recorded_outbox(rig, state):
    rig.provision(state=state)
    await rig.restart()
    assert rig.server.sent == []
    rig.provision()
    await rig.restart()
    assert len(rig.server.sent) == 1, "a skipped notice is still owed"


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [
    {"free_response_channels": ["200"]},
    {"free_response_channels": "*"},
    {"free_response_channels": ["#outbox"], "free_response_auto_thread": True},
    {"require_mention": False},
    {"auto_thread": False},
    {"no_thread_channels": ["outbox"]},
    {"ignored_channels": ["200"]},
    {"allowed_channels": ["999"]},
    {"gate": ResponseGateConfig(enabled=True, channels=["200"], mode="enforce")},
    {"gate": ResponseGateConfig(enabled=True, echo_channels=["200"], mode="shadow")},
], ids=lambda settings: "-".join(settings))
async def test_nothing_is_posted_when_the_text_would_be_untrue(rig, settings):
    rig.provision()
    await rig.restart(**settings)
    assert rig.server.sent == []
    await rig.restart()
    assert len(rig.server.sent) == 1, "a skipped notice is still owed"


@pytest.mark.asyncio
async def test_a_bot_never_posts_in_another_profiles_outbox(rig):
    rig.provision("launch")
    await rig.restart("other")
    await rig.restart("launch", hub_home="")  # attached to the hub by a gateway that named no home
    assert rig.server.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where, error, retried", [
    ("fetch_error", HTTPError(404), True),
    ("fetch_error", TimeoutError(), True),
    ("send_error", HTTPError(403), True),
    ("send_error", HTTPError(429), True),
    ("send_error", HTTPError(503), False),
    ("send_error", TimeoutError(), False),
    ("send_error", ConnectionResetError(), False),
])
async def test_only_a_send_that_certainly_failed_is_retried(rig, where, error, retried):
    rig.provision()
    setattr(rig.server, where, error)
    await rig.restart()
    setattr(rig.server, where, None)
    await rig.restart()
    assert len(rig.server.sent) == retried


@pytest.mark.asyncio
async def test_disconnect_ends_a_stuck_send_and_does_not_repeat_it(rig):
    rig.provision()
    rig.server.hang = True
    await asyncio.wait_for(rig.restart(), timeout=10)
    assert asyncio.all_tasks() == {asyncio.current_task()}
    rig.server.hang = False
    await rig.restart()
    assert rig.server.sent == [], "the stuck send may have arrived"


@pytest.mark.asyncio
async def test_nothing_is_posted_while_the_claim_cannot_be_stored(rig, monkeypatch):
    rig.provision()
    with monkeypatch.context() as disk:
        disk.setattr("os.fsync", lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        await rig.restart()
    assert rig.server.sent == []
    await rig.restart()
    assert len(rig.server.sent) == 1


def test_notice_rules_match_the_shared_go_table():
    from plugins.home_server import notice_record

    table = json.loads((Path(__file__).resolve().parents[2]
                        / "internal/outboxnotice/testdata/notice_cases.json").read_text("utf-8"))
    for case in table["channel_cases"]:
        assert notice_record.applies(**case["channel"]) is case["want"], case["name"]
    for case in table["failure_cases"]:
        assert notice_record.refused(case["status"]) is case["refused"], case["name"]
