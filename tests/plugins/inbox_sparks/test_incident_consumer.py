"""Contract tests for the inbox_sparks gateway-failure incident consumer.

The plugin subscribes to the core ``gateway_failure`` hook (fired at the
adapter fatal boundary, ``gateway/run_adapters.py``) and turns a fatal into
AT MOST one wake prompt in the provisioned inbox. This file covers only the
seams Python owns:

- The hook callback is enqueue-ONLY: no helper resolution, no filesystem, no
  network — ``queue.put`` on the unbounded completion queue is the whole
  contract, so the fatal path never notices the consumer was there.
- Queued events ride the existing ``process_registry.completion_queue`` as
  ``type: "gateway_failure"``; the supervised ``_async_delegation_watcher``
  drains them alongside watch events (no new loop), foreign event types are
  put back untouched, and a "retry" verdict requeues only up to a bounded
  attempt cap.
- Routing never guesses: the destination is ``hermes_starts.provisioned_inbox()``
  and the wake is injected through ``_inject_watch_notification``
  (``admit_internal_event`` — queues when the session is busy, never
  interrupts); the session key comes from the canonical ``build_session_key``.
- The consumer's own failed turn must not mint a new incident (no self-wake
  loop), and the decision path degrades totally — an unavailable helper or
  decision function consumes the event instead of requeueing forever.

The decision BEHAVIOR (normalization, redaction, identity, cooldown/dedup,
journal semantics) is owned and covered by the Go suite in
``internal/incidentwake``; ``test_incident_go_contract.py`` asserts the
Python side matches the built helper case by case over the shared table.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    yield hermes_home


@pytest.fixture
def inbox_sparks_module():
    repo_root = Path(__file__).resolve().parents[3]
    plugin_dir = repo_root / "plugins" / "inbox_sparks"
    module_name = "inbox_sparks_plugin_under_test"
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, plugin_dir / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _payload(**over) -> Dict[str, Any]:
    base = {
        "platform": "discord",
        "error_code": "discord_token_lock",
        "error_message": "Another gateway is using this bot token.",
        "retryable": False,
    }
    base.update(over)
    return base


def _drain_queue(process_registry) -> None:
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


# ---------------------------------------------------------------------------
# Hook registration + enqueue-only contract
# ---------------------------------------------------------------------------


class TestHookRegistration:
    def test_registers_gateway_failure_hooks(self, inbox_sparks_module):
        seen: List[str] = []

        class _Ctx:
            def register_hook(self, name, callback):
                seen.append(name)

            def get_config(self, key, default=None):
                return default

        inbox_sparks_module.register(_Ctx())
        assert "gateway_failure" in seen
        # The drain resolves its consumer through this hook on the registry.
        assert "gateway_failure_consume" in seen

    def test_plugin_yaml_declares_the_hooks(self):
        repo_root = Path(__file__).resolve().parents[3]
        manifest = (repo_root / "plugins" / "inbox_sparks" / "plugin.yaml").read_text()
        assert "gateway_failure" in manifest


class TestEnqueueOnly:
    def test_hook_enqueues_without_touching_helper_or_disk(
        self, inbox_sparks_module, monkeypatch, _isolate_env,
    ):
        """The callback must be a pure enqueue: no helper resolution, no
        provisioned_inbox() read, no subprocess — anything slow here runs on
        the adapter fatal path's loop thread."""
        from tools.process_registry import process_registry

        monkeypatch.setattr(
            inbox_sparks_module, "_decide_incident",
            lambda *a, **k: pytest.fail("helper must not run inside the hook"),
        )
        monkeypatch.setattr(
            inbox_sparks_module, "_resolve_inbox_route",
            lambda *a, **k: pytest.fail("route resolution must not run inside the hook"),
        )
        _drain_queue(process_registry)

        inbox_sparks_module._handle_gateway_failure(**_payload())

        evt = process_registry.completion_queue.get_nowait()
        assert evt["type"] == "gateway_failure"
        assert evt["platform"] == "discord"
        assert evt["error_code"] == "discord_token_lock"
        assert evt["retryable"] is False
        assert isinstance(evt["enqueued_at"], (int, float))

    def test_hook_never_raises_on_garbage_payload(self, inbox_sparks_module):
        """Hook callbacks run synchronously inside the fatal handler; a bad
        payload degrades to a dropped event, never an exception."""
        inbox_sparks_module._handle_gateway_failure()  # no kwargs at all
        inbox_sparks_module._handle_gateway_failure(platform=None, error_message=object())

    def test_hook_bounds_incoming_fields(self, inbox_sparks_module):
        """The queue is persisted; an adapter that sends a novel-length
        error message must be truncated before enqueue."""
        from tools.process_registry import process_registry

        _drain_queue(process_registry)
        inbox_sparks_module._handle_gateway_failure(**_payload(error_message="y" * 10000))
        evt = process_registry.completion_queue.get_nowait()
        assert len(evt["error_message"]) <= 500

    def test_enqueued_event_carries_owning_profile(self, inbox_sparks_module):
        """The enqueue stamps the active profile so a multiplexed gateway's
        shared queue routes the wake to the FAILING profile's inbox, never
        the launch profile's."""
        from tools.process_registry import process_registry

        _drain_queue(process_registry)
        inbox_sparks_module._handle_gateway_failure(**_payload())
        evt = process_registry.completion_queue.get_nowait()
        assert "profile" in evt


# ---------------------------------------------------------------------------
# Plan-level degradation (decision behavior itself is covered in Go)
# ---------------------------------------------------------------------------


class TestPlanDegradation:
    def test_decision_path_unavailable_consumes_without_wake(
        self, inbox_sparks_module, monkeypatch,
    ):
        """No binary and no toolchain -> the event is dropped (consumed), not
        requeued forever and never an exception — even if the decision
        callable itself is gone."""
        monkeypatch.setattr(inbox_sparks_module, "_decide_incident", None)
        decision = inbox_sparks_module._plan_gateway_failure_wake(_payload(), {})
        assert decision["action"] == "consumed"

    def test_helper_failure_is_distinguished_from_a_verdict(
        self, inbox_sparks_module, monkeypatch,
    ):
        """A helper that errors (timeout, bad JSON) is RETRYABLE — distinct
        from a clean suppress verdict so the drain can bound-retry it."""
        monkeypatch.setattr(
            inbox_sparks_module, "_decide_incident",
            lambda payload, state: {"ok": False, "error": "helper exited 2"},
        )
        decision = inbox_sparks_module._plan_gateway_failure_wake(_payload(), {})
        assert decision["action"] == "retry"


# ---------------------------------------------------------------------------
# Routing + injection
# ---------------------------------------------------------------------------


def _wake_decision() -> Dict[str, Any]:
    return {
        "action": "wake", "identity": "discord|discord_token_lock",
        "prompt": "investigate quietly", "redacted_message": "redacted",
        "platform": "discord", "error_code": "discord_token_lock",
    }


class TestRouting:
    def test_missing_inbox_consumes_without_crash(
        self, inbox_sparks_module, monkeypatch, _isolate_env,
    ):
        """No provisioned inbox -> the wake has nowhere to go; consume, log,
        never raise, never requeue."""
        monkeypatch.setattr(inbox_sparks_module, "_resolve_inbox_route", lambda: None)
        result = asyncio.run(inbox_sparks_module._deliver_gateway_failure_wake(
            None, _wake_decision(),
        ))
        assert result == "consumed"

    def test_route_uses_provisioned_inbox_and_build_session_key(
        self, inbox_sparks_module, monkeypatch,
    ):
        """The destination comes from hermes_starts.provisioned_inbox(); the
        session key is derived via the canonical build_session_key on a real
        SessionSource — never a hand-assembled key."""
        from gateway.session import build_session_key

        captured: Dict[str, Any] = {}

        async def _fake_inject(self, synth_text, evt, **kw):
            captured["text"] = synth_text
            captured["evt"] = evt
            return True

        from gateway.run_notifications import GatewayNotificationsMixin
        monkeypatch.setattr(GatewayNotificationsMixin, "_inject_watch_notification", _fake_inject)
        monkeypatch.setattr(
            inbox_sparks_module, "_resolve_inbox_route",
            lambda: {"platform": "discord", "guild_id": "g1", "channel_id": "c1"},
        )
        result = asyncio.run(inbox_sparks_module._deliver_gateway_failure_wake(
            object(), _wake_decision(),
        ))
        assert result == "delivered"
        evt = captured["evt"]
        assert evt["type"] == "gateway_failure"
        assert evt["platform"] == "discord"
        assert evt["chat_id"] == "c1"
        assert evt["scope_id"] == "g1"
        assert evt["chat_type"] == "channel"
        expected_key = build_session_key(
            inbox_sparks_module._inbox_session_source(
                {"platform": "discord", "guild_id": "g1", "channel_id": "c1"},
            ),
        )
        assert evt["session_key"] == expected_key
        assert "investigate quietly" in captured["text"]

    def test_rejected_scheduling_is_retryable(
        self, inbox_sparks_module, monkeypatch,
    ):
        """_inject_watch_notification returning False (adapter busy/absent,
        WakeNotAccepted) is retryable; the requeue cap lives in the drain."""

        async def _reject(self, synth_text, evt, **kw):
            return False

        from gateway.run_notifications import GatewayNotificationsMixin
        monkeypatch.setattr(GatewayNotificationsMixin, "_inject_watch_notification", _reject)
        monkeypatch.setattr(
            inbox_sparks_module, "_resolve_inbox_route",
            lambda: {"platform": "discord", "guild_id": "g1", "channel_id": "c1"},
        )
        assert asyncio.run(
            inbox_sparks_module._deliver_gateway_failure_wake(object(), _wake_decision())
        ) == "retry"


# ---------------------------------------------------------------------------
# Prompt content + self-wake guard
# ---------------------------------------------------------------------------


class TestPromptContract:
    def test_wake_prompt_asks_for_investigation_and_silence(self, inbox_sparks_module):
        prompt = inbox_sparks_module._incident_wake_prompt(
            platform="discord", error_code="discord_token_lock",
            redacted_message="token conflict", retryable=False,
        )
        lowered = prompt.lower()
        assert "investigate" in lowered
        assert "silent" in lowered or "silently" in lowered
        # Bounded redacted context only: the platform and code are named.
        assert "discord" in prompt
        assert "discord_token_lock" in prompt
        assert "token conflict" in prompt

    def test_incident_from_consumer_turn_is_not_reenqueued(
        self, inbox_sparks_module, _isolate_env,
    ):
        """The enqueue hook ignores a gateway_failure whose payload marks it
        as originating from the wake consumption itself (no self-wake loop)."""
        from tools.process_registry import process_registry

        _drain_queue(process_registry)
        inbox_sparks_module._handle_gateway_failure(
            **_payload(), incident_origin="inbox_sparks",
        )
        assert process_registry.completion_queue.empty()


# ---------------------------------------------------------------------------
# Drain integration: the async watcher consumes gateway_failure events
# ---------------------------------------------------------------------------


def _patch_consume_hook(monkeypatch, callback) -> None:
    """Register ``callback`` as the gateway_failure_consume consumer on the real
    plugin registry — the drain resolves its consumer through
    ``hermes_cli.plugins.iter_hook_callbacks`` (never a module import), so the
    registry is the only honest patch seam."""
    from hermes_cli import plugins as plugins_module

    monkeypatch.setattr(
        plugins_module, "iter_hook_callbacks", lambda name: (callback,),
    )


class TestDrainIntegration:
    def _runner(self, tmp_path):
        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.run import GatewayRunner

        config = GatewayConfig(
            platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="t")},
            sessions_dir=tmp_path / "sessions",
        )
        return GatewayRunner(config)

    @pytest.mark.asyncio
    async def test_watcher_drains_gateway_failure_events(
        self, inbox_sparks_module, monkeypatch, tmp_path,
    ):
        """An enqueued gateway_failure event is consumed by the same watcher
        drain that owns watch events — no new loop, and the queue does not
        spin: a handled event is not requeued."""
        from tools.process_registry import process_registry

        _drain_queue(process_registry)
        seen: List[Dict[str, Any]] = []

        async def _fake_handle_event(runner, evt):
            seen.append(evt)
            return "consumed"

        _patch_consume_hook(monkeypatch, _fake_handle_event)
        process_registry.completion_queue.put({
            "type": "gateway_failure", "platform": "discord",
            "error_code": "discord_token_lock",
            "error_message": "token conflict", "retryable": False,
            "enqueued_at": time.time(), "attempts": 0, "profile": "",
        })
        runner = self._runner(tmp_path)
        await runner._drain_gateway_failure_events(process_registry.completion_queue)

        assert [e["error_code"] for e in seen] == ["discord_token_lock"]
        assert process_registry.completion_queue.empty()

    @pytest.mark.asyncio
    async def test_watcher_requeues_retry_verdict_with_bounded_attempts(
        self, inbox_sparks_module, monkeypatch, tmp_path,
    ):
        from tools.process_registry import process_registry

        _drain_queue(process_registry)

        async def _retry(runner, evt):
            return "retry"

        _patch_consume_hook(monkeypatch, _retry)
        evt = {
            "type": "gateway_failure", "platform": "discord",
            "error_code": "x", "error_message": "y", "retryable": True,
            "enqueued_at": time.time(), "attempts": 0, "profile": "",
        }
        process_registry.completion_queue.put(dict(evt))
        runner = self._runner(tmp_path)
        await runner._drain_gateway_failure_events(process_registry.completion_queue)
        requeued = process_registry.completion_queue.get_nowait()
        assert requeued["attempts"] == 1

        # At the drain's cap, a retry verdict is terminal: consumed, not
        # requeued — no unbounded requeue when the failure path never recovers.
        process_registry.completion_queue.put({**evt, "attempts": 3})
        await runner._drain_gateway_failure_events(process_registry.completion_queue)
        assert process_registry.completion_queue.empty()

    @pytest.mark.asyncio
    async def test_watcher_keeps_other_event_types_untouched(
        self, inbox_sparks_module, monkeypatch, tmp_path,
    ):
        """The gateway_failure drain must not swallow async_delegation or
        watch events owned by sibling drains."""
        from tools.process_registry import process_registry

        _drain_queue(process_registry)

        async def _noop(runner, evt):
            return "consumed"

        _patch_consume_hook(monkeypatch, _noop)
        process_registry.completion_queue.put({"type": "async_delegation", "delegation_id": "d1"})
        runner = self._runner(tmp_path)
        await runner._drain_gateway_failure_events(process_registry.completion_queue)
        survivor = process_registry.completion_queue.get_nowait()
        assert survivor["type"] == "async_delegation"
