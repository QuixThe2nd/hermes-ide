"""Contract tests for the ``gateway_failure`` plugin-hook fire-site.

The real adapter fatal boundary (``gateway/run_adapters.py::
_handle_adapter_fatal_error_impl``) must publish a bounded, redacted
``gateway_failure`` observation to the plugin hook surface exactly once per
fatal notification: sync-dispatch so ordering relative to teardown is
deterministic, additive payload keys only, bounded field sizes, unconditional
egress-grade redaction on the error message, and a stale-notification gate so
a superseded adapter instance never publishes.

Emission is observer-only: a raising or slow callback must not change the
fatal path's outcome (status write, reconnect queue, disconnect), and the
hook MUST NOT be ``invoke_hook``-timeout-bounded on the loop thread — a
hung consumer is isolated by the fire site's own guard, not by abandoning
the fatal handler.

Companion consumer: ``plugins/inbox_sparks`` (see
``tests/plugins/inbox_sparks/test_incident_consumer.py``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.run import GatewayRunner


class _FatalRuntimeAdapter(BasePlatformAdapter):
    """A connected adapter that goes fatal mid-run."""

    def __init__(self, *, code: str, message: str, retryable: bool):
        super().__init__(PlatformConfig(enabled=True, token="token"), Platform.WHATSAPP)
        self._fatal_spec = (code, message, retryable)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        raise NotImplementedError

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}

    def go_fatal(self) -> None:
        code, message, retryable = self._fatal_spec
        self._set_fatal_error(code, message, retryable=retryable)


def _runner(tmp_path, platforms=None) -> GatewayRunner:
    config = GatewayConfig(
        platforms=platforms or {
            Platform.WHATSAPP: PlatformConfig(enabled=True, token="token")
        },
        sessions_dir=tmp_path / "sessions",
    )
    return GatewayRunner(config)


def _capture(monkeypatch) -> List[Dict[str, Any]]:
    """Patch ``hermes_cli.lifecycle.invoke_hook``; return the recorded payloads."""
    calls: List[Dict[str, Any]] = []

    def _fake_invoke(hook_name: str, **kwargs: Any):
        calls.append({"hook": hook_name, "kwargs": kwargs})
        return []

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", _fake_invoke)
    monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda name: True)
    return calls


async def _run_fatal(runner: GatewayRunner, adapter: _FatalRuntimeAdapter) -> None:
    adapter.go_fatal()
    runner.adapters = {adapter.platform: adapter}
    runner.delivery_router.adapters = runner.adapters
    runner.stop = AsyncMock()
    await runner._handle_adapter_fatal_error(adapter)


@pytest.mark.asyncio
async def test_fatal_boundary_emits_gateway_failure_hook(monkeypatch, tmp_path):
    calls = _capture(monkeypatch)
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(
        code="whatsapp_bridge_exited",
        message="WhatsApp bridge process exited unexpectedly (code 1).",
        retryable=True,
    )

    await _run_fatal(runner, adapter)

    failures = [c for c in calls if c["hook"] == "gateway_failure"]
    assert len(failures) == 1, f"expected exactly one gateway_failure emit, got {calls}"
    payload = failures[0]["kwargs"]
    assert payload["platform"] == "whatsapp"
    assert payload["error_code"] == "whatsapp_bridge_exited"
    assert payload["error_message"] == "WhatsApp bridge process exited unexpectedly (code 1)."
    assert payload["retryable"] is True


@pytest.mark.asyncio
async def test_non_retryable_fatal_emits_retryable_false(monkeypatch, tmp_path):
    calls = _capture(monkeypatch)
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(
        code="auth_failed", message="token rejected", retryable=False,
    )

    await _run_fatal(runner, adapter)

    failures = [c for c in calls if c["hook"] == "gateway_failure"]
    assert len(failures) == 1
    assert failures[0]["kwargs"]["retryable"] is False


@pytest.mark.asyncio
async def test_stale_fatal_from_superseded_adapter_emits_nothing(monkeypatch, tmp_path):
    """A fatal notification from an adapter instance that no longer owns the
    platform slot is ignored by the impl — it must not publish either."""
    calls = _capture(monkeypatch)
    runner = _runner(tmp_path)
    old = _FatalRuntimeAdapter(code="stale", message="old instance", retryable=True)
    new = _FatalRuntimeAdapter(code="live", message="new instance", retryable=True)
    old.go_fatal()
    runner.adapters = {Platform.WHATSAPP: new}  # slot owned by the replacement
    runner.delivery_router.adapters = runner.adapters
    runner.stop = AsyncMock()

    await runner._handle_adapter_fatal_error(old)

    assert [c for c in calls if c["hook"] == "gateway_failure"] == []


@pytest.mark.asyncio
async def test_gateway_failure_payload_keys_are_additive_and_bounded(monkeypatch, tmp_path):
    calls = _capture(monkeypatch)
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(
        code="boom", message="x" * 5000, retryable=True,
    )

    await _run_fatal(runner, adapter)

    payload = [c for c in calls if c["hook"] == "gateway_failure"][0]["kwargs"]
    # Frozen v1 payload: exactly these keys, so consumers can rely on the shape.
    assert set(payload) == {"platform", "error_code", "error_message", "retryable"}
    assert len(payload["error_message"]) <= 500
    assert isinstance(payload["platform"], str) and payload["platform"]
    assert isinstance(payload["error_code"], str)


@pytest.mark.asyncio
async def test_gateway_failure_error_message_is_redacted(monkeypatch, tmp_path):
    """The emitted message passes the unconditional egress scrub: an adapter
    error that echoes a credential must not reach plugin callbacks raw."""
    from agent.redact import register_vault_redaction_value

    calls = _capture(monkeypatch)
    register_vault_redaction_value("sk-live-ABC123def456")
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(
        code="auth_failed",
        message="upstream rejected sk-live-ABC123def456 while refreshing",
        retryable=False,
    )

    await _run_fatal(runner, adapter)

    payload = [c for c in calls if c["hook"] == "gateway_failure"][0]["kwargs"]
    assert "sk-live-ABC123def456" not in payload["error_message"]


@pytest.mark.asyncio
async def test_raising_hook_callback_does_not_change_fatal_outcome(monkeypatch, tmp_path):
    """Observer isolation: a consumer that raises inside invoke_hook (or a
    dispatch that itself fails) must not stop the status write, reconnect
    queue or teardown."""

    def _boom(hook_name: str, **kwargs: Any):
        raise RuntimeError("consumer exploded")

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", _boom)
    monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda name: True)
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(
        code="whatsapp_bridge_exited", message="bridge died", retryable=True,
    )

    await _run_fatal(runner, adapter)

    # Fatal handling completed exactly as if no hook existed.
    assert Platform.WHATSAPP in runner._failed_platforms
    assert adapter.platform not in runner.adapters
    runner.stop.assert_not_awaited()
    assert runner._exit_with_failure is False


@pytest.mark.asyncio
async def test_gateway_failure_is_not_emitted_on_healthy_paths(monkeypatch, tmp_path):
    """Guard against regressions that fire the hook on ordinary turns or
    successful connects: the hook's only fire-site is the fatal boundary."""
    calls = _capture(monkeypatch)
    runner = _runner(tmp_path)
    adapter = _FatalRuntimeAdapter(code="n/a", message="n/a", retryable=True)
    connected = await runner._connect_adapter_with_timeout(adapter, Platform.WHATSAPP)
    assert connected is True
    assert [c for c in calls if c["hook"] == "gateway_failure"] == []
