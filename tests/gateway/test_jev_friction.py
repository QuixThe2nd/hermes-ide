"""Opt-in, dry-run-by-default Jev friction retrospective → papercuts contracts."""

from __future__ import annotations

import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.jev_notice import go_formatter_binary
from gateway.session import SessionSource

SESSION_KEY = "agent:main:discord:dm:1001"


def _source(*, bot: bool = False) -> SessionSource:
    return SessionSource(
        platform=Platform.DISCORD,
        chat_id="chat-1",
        chat_type="dm",
        user_id="user-1",
        user_name="operator",
        is_bot=bot,
    )


def _event(
    text: str = "the deploy script failed again", *, internal: bool = False, bot: bool = False
) -> MessageEvent:
    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=_source(bot=bot),
        internal=internal,
    )


def _verdict(
    friction: bool,
    *,
    category: str = "",
    severity: str = "",
    confidence: float = 0.0,
    error: str = "",
) -> dict:
    return {
        "friction": friction,
        "category": category,
        "severity": severity,
        "confidence": confidence,
        "error": error,
    }


# ── bridge boundary (gateway/jev_friction.py) ────────────────────────────


@pytest.mark.skipif(
    go_formatter_binary() is None, reason="friction bridge needs the Go binary"
)
def test_real_go_bridge_fails_closed_without_a_credential(monkeypatch):
    from gateway.jev_friction import detect_friction

    monkeypatch.setattr("hermes_cli.goal_intent._litellm_credential", lambda: "")
    result = detect_friction("the deploy failed", "I worked around it.")

    assert result["friction"] is False
    assert result["category"] == ""
    assert result["severity"] == ""
    assert result["error"] == "missing_credential"


@pytest.mark.parametrize(
    "payload",
    [
        # friction=true without a category can never become a papercut
        _verdict(True, category="", severity="minor", confidence=0.9),
        # a category outside the plugin's set is rejected, not passed through
        _verdict(True, category="everything", severity="minor", confidence=0.9),
        # error classes carry no detail past the token shape
        _verdict(False, error="http_500 private detail"),
        # out-of-range confidence
        _verdict(True, category="tool", severity="minor", confidence=1.5),
        # non-boolean friction flag
        {"friction": "yes", "category": "tool", "severity": "minor", "confidence": 0.9, "error": ""},
        # a success verdict missing its severity
        _verdict(True, category="tool", severity="", confidence=0.9),
    ],
)
def test_bridge_rejects_malformed_and_unsafe_results(monkeypatch, payload):
    from gateway.jev_friction import detect_friction

    monkeypatch.setattr(
        "gateway.jev_notice.go_formatter_binary", lambda: "/fake/jevnotice"
    )
    monkeypatch.setattr(
        "hermes_cli.goal_intent._litellm_credential", lambda: "scoped-key"
    )
    monkeypatch.setattr(
        "gateway.jev_friction.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload)
        ),
    )

    result = detect_friction("message", "response")

    assert result["friction"] is False
    assert result["category"] == ""
    assert result["severity"] == ""
    assert result["error"] == "invalid_bridge_result"


@pytest.mark.parametrize("error", ["bridge_unavailable", "bridge_exit", "bridge_error"])
def test_local_bridge_failures_fail_closed(monkeypatch, error):
    from gateway.jev_friction import detect_friction

    monkeypatch.setattr(
        "gateway.jev_notice.go_formatter_binary",
        lambda: None if error == "bridge_unavailable" else "/fake/jevnotice",
    )
    monkeypatch.setattr(
        "hermes_cli.goal_intent._litellm_credential", lambda: "scoped-key"
    )
    if error == "bridge_exit":
        monkeypatch.setattr(
            "gateway.jev_friction.subprocess.run",
            lambda *args, **kwargs: SimpleNamespace(returncode=2, stdout=""),
        )
    elif error == "bridge_error":
        monkeypatch.setattr(
            "gateway.jev_friction.subprocess.run",
            Mock(side_effect=TimeoutError("timed out")),
        )

    result = detect_friction("message", "response")

    assert result["friction"] is False
    assert result["error"] == error


def test_bridge_sends_op_and_scoped_credential_over_stdin(monkeypatch):
    from gateway.jev_friction import detect_friction

    monkeypatch.setattr(
        "gateway.jev_notice.go_formatter_binary", lambda: "/fake/jevnotice"
    )
    monkeypatch.setattr(
        "hermes_cli.goal_intent._litellm_credential", lambda: "scoped-key"
    )
    seen = []

    def _run(*args, **kwargs):
        seen.append(json.loads(kwargs["input"]))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(_verdict(False, confidence=0.9)),
        )

    monkeypatch.setattr("gateway.jev_friction.subprocess.run", _run)

    result = detect_friction("message", "response", tool_activity="tools: terminal")

    assert result["friction"] is False
    assert result["error"] == ""
    assert seen[0]["op"] == "detect_friction"
    assert seen[0]["credential"] == "scoped-key"
    assert seen[0]["message"] == "message"
    assert seen[0]["final_response"] == "response"
    assert seen[0]["tool_activity"] == "tools: terminal"


# ── gateway mixin (gateway/run_friction_retrospective.py) ────────────────


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.fixture
def runner(hermes_home, monkeypatch):
    import gateway.run as gateway_run

    monkeypatch.setattr(gateway_run, "_hermes_home", hermes_home)
    instance = gateway_run.GatewayRunner(
        GatewayConfig(sessions_dir=hermes_home / "sessions")
    )
    monkeypatch.setattr(
        instance, "_session_key_for_source", lambda _source: SESSION_KEY
    )
    yield instance
    executor = getattr(instance, "_executor", None)
    if executor is not None:
        executor.shutdown(wait=True, cancel_futures=True)


def _enable_config(hermes_home, *, dry_run=None):
    lines = ["papercuts:", "  retrospective:", "    enabled: true"]
    if dry_run is not None:
        lines.append(f"    dry_run: {'true' if dry_run else 'false'}")
    (hermes_home / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _store_events(home) -> list[dict]:
    path = home / "papercuts" / "events.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def _run_friction_pass(
    runner,
    *,
    verdict: dict,
    event: MessageEvent | None = None,
    final_response: str = "I worked around it by editing the unit file.",
    agent_result: dict | None = None,
) -> Mock:
    """Drive the mixin method; stub only the Go bridge."""
    event = event or _event()
    detect = Mock(return_value=verdict)
    bridge = SimpleNamespace(detect_friction=detect)
    with patch.dict(sys.modules, {"gateway.jev_friction": bridge}):
        await runner._friction_retrospective_after_turn(
            event=event,
            source=event.source,
            session_entry=SimpleNamespace(session_id="session-1"),
            agent_result=agent_result if agent_result is not None else {},
            final_response=final_response,
            is_internal=bool(event.internal),
        )
    return detect


@pytest.mark.asyncio
async def test_opt_in_default_off_never_calls_the_bridge(runner):
    detect = await _run_friction_pass(runner, verdict=_verdict(True, category="tool", severity="minor", confidence=0.9))
    detect.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        _event(internal=True),
        _event(bot=True),
        _event("/papercuts list"),
    ],
)
async def test_internal_bot_and_slash_messages_are_skipped(runner, hermes_home, event):
    _enable_config(hermes_home, dry_run=False)
    detect = await _run_friction_pass(
        runner, verdict=_verdict(True, category="tool", severity="minor", confidence=0.9), event=event
    )
    detect.assert_not_called()


@pytest.mark.asyncio
async def test_dry_run_default_logs_candidate_without_touching_the_store(
    runner, hermes_home, caplog
):
    _enable_config(hermes_home)  # enabled, dry_run unset → default true
    with caplog.at_level(logging.INFO, logger="gateway.run"):
        detect = await _run_friction_pass(
            runner,
            verdict=_verdict(True, category="tool", severity="major", confidence=0.9),
        )

    assert detect.call_count == 1
    assert _store_events(hermes_home) == []
    dry_run_lines = [
        record.getMessage()
        for record in caplog.records
        if "friction retrospective" in record.getMessage()
    ]
    assert dry_run_lines, "dry-run candidate must be visible in the log"
    assert "dry-run" in dry_run_lines[0]
    assert "tool" in dry_run_lines[0]


@pytest.mark.asyncio
async def test_enabled_without_dry_run_logs_a_real_papercut(runner, hermes_home):
    _enable_config(hermes_home, dry_run=False)
    detect = await _run_friction_pass(
        runner,
        verdict=_verdict(True, category="tool", severity="major", confidence=0.9),
    )

    assert detect.call_count == 1
    events = _store_events(hermes_home)
    assert len(events) == 1
    cut = events[0]
    assert cut["kind"] == "cut"
    assert cut["category"] == "tool"
    assert cut["severity"] == "major"
    assert cut["session_id"] == "session-1"
    # auto-detected candidates are marked as such, never passed off as
    # agent-confirmed friction
    assert cut["summary"].startswith("[auto]")
    # the store lives under the temp profile home, never the live one
    assert str(hermes_home) in str(
        (hermes_home / "papercuts" / "events.jsonl").resolve()
    )


@pytest.mark.asyncio
async def test_no_friction_verdict_writes_nothing(runner, hermes_home):
    _enable_config(hermes_home, dry_run=False)
    detect = await _run_friction_pass(
        runner, verdict=_verdict(False, confidence=0.95)
    )

    assert detect.call_count == 1
    assert _store_events(hermes_home) == []


@pytest.mark.asyncio
async def test_error_verdict_writes_nothing(runner, hermes_home):
    _enable_config(hermes_home, dry_run=False)
    detect = await _run_friction_pass(
        runner, verdict=_verdict(False, error="http_500")
    )

    assert detect.call_count == 1
    assert _store_events(hermes_home) == []


@pytest.mark.asyncio
async def test_tool_activity_summary_reaches_the_bridge(runner, hermes_home):
    _enable_config(hermes_home, dry_run=True)
    agent_result = {
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "the deploy script failed again"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "terminal", "arguments": "{}"}},
                    {"function": {"name": "read_file", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "content": '{"success": false, "error": "boom"}'},
            {"role": "assistant", "content": "worked around it"},
        ],
    }
    detect = await _run_friction_pass(
        runner,
        verdict=_verdict(False, confidence=0.8),
        agent_result=agent_result,
    )

    activity = detect.call_args.kwargs["tool_activity"]
    assert "terminal" in activity
    assert "read_file" in activity
    assert "1" in activity  # one failing tool result
    assert "boom" not in activity  # payloads never leave the process


@pytest.mark.asyncio
async def test_post_turn_hooks_invoke_the_friction_pass(runner, hermes_home):
    """The completed-turn pipeline wires the friction retrospective in."""
    event = _event()
    friction = AsyncMock()
    with (
        patch.object(runner, "_take_pending_auto_goal_decision", AsyncMock(return_value=None)),
        patch.object(runner, "_retrospective_auto_goal_decision", AsyncMock(return_value=None)),
        patch.object(runner, "_post_turn_goal_continuation", AsyncMock()),
        patch.object(runner, "_post_turn_loop_completion", AsyncMock()),
        patch.object(runner, "_friction_retrospective_after_turn", friction),
    ):
        await runner._run_post_turn_hooks(
            agent_result={"final_response": "I worked around it."},
            source=event.source,
            is_internal=False,
            event=event,
        )

    assert friction.await_count == 1
    assert friction.await_args.kwargs["final_response"] == "I worked around it."
    assert friction.await_args.kwargs["event"] is event
