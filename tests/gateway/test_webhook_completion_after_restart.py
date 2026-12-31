"""A background result of a webhook session reaches the route's destination after a gateway restart.

A webhook session ends with its first turn, so a restarted gateway prunes its ``sessions.json`` entry
and holds nothing in memory: the durable row's session key is all that is left to route by. Real
runner, session store, webhook adapter, watcher and ledger; only the model and the destination are fake.
"""
import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway.run as gateway_run
import hermes_state
from agent.secret_scope import set_multiplex_active
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.webhook import _INSECURE_NO_AUTH, WebhookAdapter
from gateway.session_context import get_session_env
from tools import async_delegation, process_registry

DESTINATION = {"deliver": "discord", "deliver_extra": {"chat_id": "C-reports", "thread_id": "T-7"}}
RENDERED = {"deliver": "discord", "deliver_extra": {"chat_id": "{channel}"}}


class FakeModel:
    """Dispatches real background delegations when asked to, and answers every turn."""

    prompts: list = []
    finish = threading.Event()
    units = ("deleg_hook",)

    def __init__(self, **kwargs):
        self.tools, self.session_id = [], kwargs.get("session_id")

    def run_conversation(self, message, conversation_history=None, task_id=None, **_kwargs):
        type(self).prompts.append(message)
        for unit in type(self).units if "please delegate" in message else ():
            async_delegation.dispatch_async_delegation(
                goal="review", context=None, toolsets=None, role="leaf", model=None, delegation_id=unit,
                session_key=get_session_env("HERMES_SESSION_KEY", ""), parent_session_id=self.session_id,
                runner=lambda: type(self).finish.wait(20) and {"status": "completed", "summary": "REVIEW-RESULT"})
        return {"final_response": f"answer {len(type(self).prompts)}", "messages": [], "api_calls": 1}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    # The suite pins one database for every home; let it follow the active profile, as in production.
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes_state._IMPORT_DEFAULT_DB_PATH)
    monkeypatch.setattr(process_registry, "CHECKPOINT_PATH", tmp_path / "processes.json")
    (tmp_path / "config.yaml").write_text("display:\n  tool_progress: off\n  streaming: false\n")
    monkeypatch.setattr("run_agent.AIAgent", FakeModel)
    monkeypatch.setattr(FakeModel, "prompts", [])
    monkeypatch.setattr(FakeModel, "finish", threading.Event())
    async_delegation._reset_for_tests()
    yield tmp_path
    FakeModel.finish.set()
    async_delegation._reset_for_tests()


@pytest.fixture
def served(home, monkeypatch):
    """``home`` as a multiplexing gateway's default profile, next to a served profile ``sec``."""
    sec = home / "profiles" / "sec"
    sec.mkdir(parents=True)
    for profile_home in (home, sec):
        (profile_home / "config.yaml").write_text(
            "gateway:\n  multiplex_profiles: true\ndisplay:\n  tool_progress: off\n  streaming: false\n")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: home)
    set_multiplex_active(True)
    yield {"default": home, "sec": sec}
    set_multiplex_active(False)


def destination():
    return SimpleNamespace(send=AsyncMock(return_value=SendResult(success=True)))


class Gateway:
    """One gateway process: everything in memory is new, everything on disk is what the last one left."""

    def __init__(self, home, monkeypatch, route, *, per_user=True, served=None):
        extra = {"host": "127.0.0.1", "port": 0, "group_sessions_per_user": per_user,
                 "routes": {"ci": {"secret": _INSECURE_NO_AUTH, **route}} if route is not None else {}}
        platform = PlatformConfig(enabled=True, typing_indicator=False, extra=extra)
        self.registry = process_registry.ProcessRegistry()
        monkeypatch.setattr(process_registry, "process_registry", self.registry)
        async_delegation._reset_for_tests()
        self.runner = gateway_run.GatewayRunner(GatewayConfig(
            platforms={Platform.WEBHOOK: platform}, sessions_dir=home / "sessions",
            group_sessions_per_user=per_user, multiplex_profiles=bool(served)))
        monkeypatch.setattr(self.runner, "_resolve_session_agent_runtime",
                            lambda **_kw: ("fake", {"api_key": "x", "provider": "custom", "skip_memory": True}))
        self.webhook = WebhookAdapter(platform)
        self.webhook.gateway_runner = self.runner
        self.webhook.set_message_handler(self.runner._handle_message)
        self.discord = destination()
        self.runner.adapters = {Platform.WEBHOOK: self.webhook, Platform.DISCORD: self.discord}
        if served:
            self.runner._primary_profile_name = "default"
            self.runner._served_profile_homes = served
            self.sec_discord = destination()
            self.runner._profile_adapters = {"sec": {Platform.DISCORD: self.sec_discord}}

    async def post(self, *, profile=None):
        """What an authenticated POST spawns, up to the end of its turn."""
        await self.webhook._spawn_agent_run(
            {"channel": "C-reports"}, "please delegate", "d-1", 0.0, route_config=self.webhook._routes["ci"],
            route_name="ci", profile=profile, event_type="push")
        await self.idle()

    async def finish_delegations(self):
        FakeModel.finish.set()
        async with asyncio.timeout(20):
            while len(self.queued()) < len(FakeModel.units):
                await asyncio.sleep(0.01)

    async def idle(self):
        while tasks := [t for t in self.webhook._background_tasks if not t.done()]:
            await asyncio.gather(*tasks)

    async def tick(self, times=1):
        """Let the idle watcher offer every queued result, without its pauses between refusals."""
        real_sleep, left = asyncio.sleep, times + 1

        async def sleep(_delay):
            nonlocal left
            left -= 1
            self.runner._running = left > 0
            for evt in self.registry.completion_queue.queue:
                evt.pop("_retry_at", None)
            await real_sleep(0)

        self.runner._running = True
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("gateway.run_notifications.asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
            await self.runner._async_delegation_watcher(interval=0)
        await self.idle()

    def queued(self):
        return [evt["delegation_id"] for evt in self.registry.completion_queue.queue]


def answers(adapter):
    """``(chat, answer number, thread)`` of every model answer the destination received."""
    calls = [(call.args[0], re.match(r"answer (\d+)", call.args[1]), call.kwargs.get("metadata") or {})
             for call in adapter.send.await_args_list]
    return [(chat, int(answer[1]), metadata.get("thread_id")) for chat, answer, metadata in calls if answer]


def row(unit="deleg_hook"):
    return async_delegation.get_durable_delegation(unit)


def warnings_about(caplog, unit):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and unit in r.getMessage()]


async def dispatch_then_restart(home, monkeypatch, route=DESTINATION, *, after=DESTINATION, profile=None,
                                per_user=True, per_user_after=None, served=None):
    """The webhook turn dispatches a delegation and ends; the gateway dies before the result is delivered."""
    first = Gateway(home, monkeypatch, route, per_user=per_user, served=served)
    monkeypatch.setattr(async_delegation, "_owner_stamp", lambda: (2 ** 30, None))  # a process that is gone
    await first.post(profile=profile)
    assert [chat for chat, _answer, _thread in answers(first.sec_discord if profile else first.discord)] == (
        ["C-reports"] if route.get("deliver") == "discord" else [])
    await first.finish_delegations()
    second = Gateway(home, monkeypatch, after, per_user=per_user if per_user_after is None else per_user_after,
                     served=served)
    second.runner.session_store._ensure_loaded()
    if profile:  # its session is closed in the root home's database, so only expiry drops this entry
        second.runner.session_store._entries.clear()
    assert not [key for key in second.runner.session_store._entries if ":webhook:" in key]
    return second


@pytest.mark.asyncio
@pytest.mark.parametrize("per_user", [True, False])
async def test_completion_is_routed_once_to_its_original_session(home, monkeypatch, caplog, per_user):
    gateway = await dispatch_then_restart(home, monkeypatch, per_user=per_user)
    caplog.set_level(logging.WARNING)
    turns = []
    monkeypatch.setattr(gateway.webhook, "on_processing_start", AsyncMock(
        side_effect=lambda event: turns.append(gateway.runner._session_key_for_source(event.source))))

    await gateway.tick()

    assert turns == [row()["origin_session"]], (
        f"requeued={gateway.queued()} attempts={row()['delivery_attempts']} state={row()['delivery_state']}\n{caplog.text}")
    assert [("REVIEW-RESULT" in prompt) for prompt in FakeModel.prompts] == [False, True]
    assert (row()["delivery_state"], gateway.queued()) == ("delivered", [])
    await gateway.tick(3)
    assert len(turns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("per_user", [True, False])
async def test_reply_reaches_the_configured_destination_after_a_restart(home, monkeypatch, per_user):
    gateway = await dispatch_then_restart(home, monkeypatch, per_user=per_user)
    await gateway.tick(3)
    assert answers(gateway.discord) == [("C-reports", 2, "T-7")]


@pytest.mark.asyncio
async def test_reply_reaches_the_destination_when_the_delegation_outlives_the_delivery_record(home, monkeypatch):
    gateway = Gateway(home, monkeypatch, DESTINATION)
    await gateway.post()
    gateway.webhook._prune_delivery_info(time.time())
    await gateway.finish_delegations()
    await gateway.tick(3)
    assert answers(gateway.discord) == [("C-reports", 1, "T-7"), ("C-reports", 2, "T-7")]


@pytest.mark.asyncio
async def test_log_route_still_gets_its_turn(home, monkeypatch, caplog):
    gateway = await dispatch_then_restart(home, monkeypatch, {"deliver": "log"}, after={"deliver": "log"})
    await gateway.tick()
    assert len(FakeModel.prompts) == 2 and row()["delivery_state"] == "delivered"
    assert not warnings_about(caplog, "deleg_hook")


@pytest.mark.asyncio
@pytest.mark.parametrize("route, after, reason", [
    pytest.param(RENDERED, RENDERED, "webhook payload", id="rendered-from-payload"),
    pytest.param(DESTINATION, None, "no longer configured", id="route-removed"),
    pytest.param(DESTINATION, {**DESTINATION, "profile": "sec"}, "profile", id="route-moved-to-another-profile"),
    pytest.param(DESTINATION, {"deliver": "discord"}, "chat_id", id="no-target"),
    pytest.param(DESTINATION, {**DESTINATION, "deliver": "pigeon"}, "pigeon", id="unknown-type"),
])
async def test_lost_destination_drops_the_results_with_one_warning(home, monkeypatch, caplog, route, after, reason):
    monkeypatch.setattr(FakeModel, "units", ("deleg_hook", "deleg_twin"))
    gateway = await dispatch_then_restart(home, monkeypatch, route, after=after)
    caplog.clear()

    await gateway.tick(3)

    assert [row(unit)["delivery_state"] for unit in FakeModel.units] == ["dropped", "dropped"]
    assert gateway.queued() == [] and len(FakeModel.prompts) == 1
    gateway.discord.send.assert_not_awaited()
    [warning] = warnings_about(caplog, "deleg_hook")
    assert warnings_about(caplog, "deleg_twin") == [warning] and reason in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [Platform.WEBHOOK, Platform.DISCORD])
async def test_result_waits_for_an_adapter_that_is_not_connected_yet(home, monkeypatch, missing):
    gateway = await dispatch_then_restart(home, monkeypatch)
    adapter = gateway.runner.adapters.pop(missing)
    await gateway.tick(async_delegation._MAX_DELIVERY_ATTEMPTS + 2)
    assert (row()["delivery_state"], row()["delivery_attempts"], gateway.queued()) == ("pending", 0, ["deleg_hook"])
    assert len(FakeModel.prompts) == 1

    gateway.runner.adapters[missing] = adapter
    await gateway.tick(3)
    assert answers(gateway.discord) == [("C-reports", 2, "T-7")]
    assert (row()["delivery_state"], gateway.queued()) == ("delivered", [])


@pytest.mark.asyncio
async def test_result_that_never_matches_its_session_ends_after_its_attempts(home, monkeypatch, caplog):
    """The restart changed ``group_sessions_per_user``: no source derives the stored key any more."""
    gateway = await dispatch_then_restart(home, monkeypatch, per_user=True, per_user_after=False)
    limit = async_delegation._MAX_DELIVERY_ATTEMPTS
    await gateway.tick(limit - 1)
    assert (row()["delivery_state"], row()["delivery_attempts"], gateway.queued()) == (
        "pending", limit - 1, ["deleg_hook"])
    assert not warnings_about(caplog, "deleg_hook")

    await gateway.tick(3)
    assert (row()["delivery_state"], gateway.queued(), len(FakeModel.prompts)) == ("dropped", [], 1)
    assert len(warnings_about(caplog, "deleg_hook")) == 1


@pytest.mark.asyncio
async def test_result_of_a_named_profile_returns_through_the_shared_listener_and_its_own_bot(
        home, served, monkeypatch):
    route = {**DESTINATION, "profile": "sec"}
    gateway = await dispatch_then_restart(home, monkeypatch, route, after=route, profile="sec", served=served)

    await gateway.tick(3)

    assert answers(gateway.sec_discord) == [("C-reports", 2, "T-7")]
    gateway.discord.send.assert_not_awaited()
    with gateway_run._profile_runtime_scope(served["sec"]):
        assert row()["origin_session"].startswith("agent:sec:webhook:")
        assert row()["delivery_state"] == "delivered"
