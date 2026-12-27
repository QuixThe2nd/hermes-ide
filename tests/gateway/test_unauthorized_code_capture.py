"""OTP capture for ignored unauthorized DMs.

When ``unauthorized_dm_behavior: ignore`` drops a stranger's DM and the text
looks like a one-time verification code (the classic "I gave the bot's number
to a service" accident), the gateway keeps one private copy under
``<hermes_home>/state/unauthorized_code_captures.jsonl`` (mode 0600) so the
owner can recover the code. Nothing else changes: no reply to the stranger, no
pairing state, the WARNING log line and owner notice stay byte-identical, and
``pair`` / ``decline`` never capture.

The decision rule is a shared contract: ``gateway.otp_capture`` (the Python
twin that decides whether a process spawn is warranted) and
``internal/otpcode`` (the Go twin that writes) are both pinned by
``internal/otpcode/testdata/cases.json``.
"""

import json
import logging
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource

_TABLE = Path(__file__).resolve().parents[2] / "internal" / "otpcode" / "testdata" / "cases.json"
_CASES = json.loads(_TABLE.read_text(encoding="utf-8"))["cases"] if _TABLE.is_file() else []

CODE_TEXT = "Your verification code is 482916"
PLAIN_TEXT = "call me at 0415 758 114"
JID = "15551234567@s.whatsapp.net"


def _port():
    from gateway import otp_capture

    return otp_capture


def _capture_file(home: Path) -> Path:
    return home / "state" / "unauthorized_code_captures.jsonl"


def _make_runner(config: GatewayConfig):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = config
    adapter = SimpleNamespace(send=AsyncMock())
    runner.adapters = {Platform.WHATSAPP: adapter}
    runner.pairing_store = MagicMock()
    runner.pairing_store.is_approved.return_value = False
    runner.pairing_store._is_rate_limited.return_value = False
    runner.pairing_store.has_recent_decline.return_value = False
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._update_prompts = {}
    runner.hooks = SimpleNamespace(dispatch=AsyncMock(return_value=None))
    runner._sessions = {}
    return runner, adapter


def _config_for(behavior: str) -> GatewayConfig:
    return GatewayConfig(
        platforms={
            Platform.WHATSAPP: PlatformConfig(enabled=True, extra={"unauthorized_dm_behavior": behavior}),
        },
    )


def _dm_event(text: str) -> MessageEvent:
    return MessageEvent(
        text=text,
        message_id="m1",
        source=SessionSource(
            platform=Platform.WHATSAPP, user_id=JID, chat_id=JID, user_name="Eve", chat_type="dm",
        ),
    )


def _assert_one_record(home: Path, text: str) -> None:
    capture = _capture_file(home)
    assert capture.is_file(), "a code-shaped ignored DM must persist one private record"
    assert stat.S_IMODE(capture.stat().st_mode) == 0o600
    lines = capture.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["platform"] == "whatsapp"
    assert record["sender_id"] == JID
    assert record["sender_name"] == "Eve"
    assert record["text"] == text
    assert record["ts"].endswith("Z"), "ts is ISO-8601 UTC"


def test_shared_table_is_nonempty():
    assert _CASES, "internal/otpcode/testdata/cases.json must pin the shared decision rule"


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_python_port_matches_shared_table(case):
    assert _port().is_verification_code(case["text"]) is case["expect"], case["name"]


@pytest.mark.asyncio
async def test_report_ignored_dm_captures_code_text(tmp_path, monkeypatch, caplog):
    """The drop-site hook: an ignored unauthorized DM whose text is a code keeps one record."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, adapter = _make_runner(_config_for("ignore"))
    stranger = SessionSource(
        platform=Platform.WHATSAPP, chat_id=JID, user_id=JID, user_name="Eve", chat_type="dm",
    )

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await runner._hm_report_ignored_dm(stranger, CODE_TEXT)

    _assert_one_record(tmp_path, CODE_TEXT)
    adapter.send.assert_not_awaited(), "the stranger must never receive a reply"
    runner.pairing_store.generate_code.assert_not_called()
    assert any("Unauthorized user (ignored)" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_ignored_dm_with_code_text_is_captured_end_to_end(tmp_path, monkeypatch, caplog):
    """The full drop path: _handle_message under behaviour ``ignore`` persists the code."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, adapter = _make_runner(_config_for("ignore"))

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        result = await runner._handle_message(_dm_event(CODE_TEXT))

    assert result is None, "the drop itself is unchanged"
    _assert_one_record(tmp_path, CODE_TEXT)
    adapter.send.assert_not_awaited()
    runner.pairing_store.generate_code.assert_not_called()
    assert any("Unauthorized user (ignored)" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_ignored_dm_with_ordinary_text_never_captures(tmp_path, monkeypatch, caplog):
    """Ordinary chat (even with phone-like numbers) spawns no helper and writes no file."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, adapter = _make_runner(_config_for("ignore"))
    calls = []
    monkeypatch.setattr(
        _port(), "capture_unauthorized_code", lambda **kw: calls.append(kw) or True,
    )

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        result = await runner._handle_message(_dm_event(PLAIN_TEXT))

    assert result is None
    assert calls == [], "a non-code message must never reach the capture helper"
    assert not _capture_file(tmp_path).exists()
    adapter.send.assert_not_awaited()
    assert any("Unauthorized user (ignored)" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_capture_failure_is_swallowed_and_drop_is_unchanged(tmp_path, monkeypatch, caplog):
    """A failing capture (disk error, missing toolchain) never alters the drop."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, adapter = _make_runner(_config_for("ignore"))

    def _boom(**_kw):
        raise OSError("disk full")

    monkeypatch.setattr(_port(), "capture_unauthorized_code", _boom)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        result = await runner._handle_message(_dm_event(CODE_TEXT))

    assert result is None
    assert not _capture_file(tmp_path).exists()
    adapter.send.assert_not_awaited()
    assert any("Unauthorized user (ignored)" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["pair", "decline"])
async def test_pair_and_decline_behaviors_never_capture(tmp_path, monkeypatch, behavior):
    """Only the silent ``ignore`` drop captures; ``pair`` and ``decline`` never touch the file."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, _adapter = _make_runner(_config_for(behavior))
    runner.pairing_store.generate_code.return_value = "ABC12DEF"
    calls = []
    monkeypatch.setattr(
        _port(), "capture_unauthorized_code", lambda **kw: calls.append(kw) or True,
    )

    result = await runner._handle_message(_dm_event(CODE_TEXT))

    assert result is None
    assert calls == []
    assert not _capture_file(tmp_path).exists()
