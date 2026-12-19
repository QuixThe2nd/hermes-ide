"""Opt-in, dry-run-by-default Jev friction retrospective → papercuts contracts.

The verdict contract, evidence summarisation and draft assembly are owned and
table-tested in Go (``internal/jevnotices``); these tests pin the Python
boundary: fail-closed bridge behaviour, the config gates, the skip rules, and
that collected records and bridge results flow through unchanged.
"""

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
_SUMMARY = "tools called (2): terminal, read_file; tool results reporting errors: 1"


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


def _draft(**kwargs) -> dict:
    """Mirror of the Go draft contract for stubbing; Go table tests own the real text."""
    return {
        "summary": (
            f"[auto] Jev retrospective detected {kwargs['category']} friction "
            f"({kwargs['confidence']:.2f}): {kwargs['message']}"
        ),
        "observed": (
            f"User message: {kwargs['message']}\n"
            f"Final response: {kwargs['final_response']}"
        ),
        "suggested_fix": (
            f"Review the turn and confirm the {kwargs['category']} friction; "
            "auto-detection flags candidates but cannot propose a concrete fix."
        ),
    }


# ── bridge boundary (gateway/jev_friction.py) ────────────────────────────

requires_go = pytest.mark.skipif(
    go_formatter_binary() is None, reason="friction bridge needs the Go binary"
)


@requires_go
def test_real_go_bridge_fails_closed_without_a_credential(monkeypatch):
    from gateway.jev_friction import detect_friction

    monkeypatch.setattr("hermes_cli.goal_intent._litellm_credential", lambda: "")
    result = detect_friction("the deploy failed", "I worked around it.")

    assert result["friction"] is False
    assert result["category"] == ""
    assert result["severity"] == ""
    assert result["error"] == "missing_credential"


def _stub_bridge_run(monkeypatch, payload):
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


@pytest.mark.parametrize(
    "payload",
    [
        # not a dict at all
        "not a verdict",
        # non-boolean friction flag
        {"friction": "yes", "category": "tool", "severity": "minor", "confidence": 0.9, "error": ""},
        # non-numeric confidence
        {"friction": False, "category": "", "severity": "", "confidence": "high", "error": ""},
        # missing fields
        {"friction": False},
    ],
)
def test_bridge_rejects_shape_violations(monkeypatch, payload):
    """The Python boundary performs a minimal shape check; the consistency
    rules are owned by Go (SanitizeFrictionResult, table-tested there)."""
    from gateway.jev_friction import detect_friction

    _stub_bridge_run(monkeypatch, payload)

    result = detect_friction("message", "response")

    assert result["friction"] is False
    assert result["category"] == ""
    assert result["severity"] == ""
    assert result["error"] == "invalid_bridge_result"


def test_bridge_passes_shape_valid_verdicts_through(monkeypatch):
    from gateway.jev_friction import detect_friction

    payload = _verdict(True, category="tool", severity="minor", confidence=0.9)
    _stub_bridge_run(monkeypatch, payload)

    assert detect_friction("message", "response") == payload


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


@requires_go
def test_real_go_bridge_summarizes_tool_activity():
    """The evidence op runs in Go; payloads never enter the string."""
    from gateway.jev_friction import summarize_tool_activity

    activity = summarize_tool_activity(
        ["terminal", "read_file"], ['{"success": false, "error": "boom"}']
    )

    assert activity == _SUMMARY


@requires_go
def test_real_go_bridge_drafts_the_papercut():
    from gateway.jev_friction import draft_friction_papercut

    draft = draft_friction_papercut(
        message="the deploy failed",
        final_response="I worked around it.",
        tool_activity=_SUMMARY,
        category="tool",
        severity="major",
        confidence=0.9,
        platform="discord",
    )

    assert draft is not None
    assert draft["summary"].startswith(
        "[auto] Jev retrospective detected tool friction (0.90): "
    )
    assert "User message: the deploy failed" in draft["observed"]
    assert "Final response: I worked around it." in draft["observed"]
    assert f"Tool activity: {_SUMMARY}" in draft["observed"]
    assert "Platform: discord" in draft["observed"]
    assert "the tool friction" in draft["suggested_fix"]


@requires_go
def test_real_go_bridge_pure_ops_fail_closed(monkeypatch):
    """A failed bridge yields empty evidence / no draft, never an exception."""
    from gateway.jev_friction import draft_friction_papercut, summarize_tool_activity

    monkeypatch.setattr("gateway.jev_notice.go_formatter_binary", lambda: None)

    assert summarize_tool_activity(["terminal"], ["❌ boom"]) == ""
    assert (
        draft_friction_papercut(
            message="m",
            final_response="r",
            tool_activity="",
            category="tool",
            severity="minor",
            confidence=0.5,
            platform="",
        )
        is None
    )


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
) -> SimpleNamespace:
    """Drive the mixin method; stub only the Go bridge module."""
    event = event or _event()
    bridge = SimpleNamespace(
        detect_friction=Mock(return_value=verdict),
        summarize_tool_activity=Mock(return_value=_SUMMARY),
        draft_friction_papercut=Mock(side_effect=_draft),
    )
    with patch.dict(sys.modules, {"gateway.jev_friction": bridge}):
        await runner._friction_retrospective_after_turn(
            event=event,
            source=event.source,
            session_entry=SimpleNamespace(session_id="session-1"),
            agent_result=agent_result if agent_result is not None else {},
            final_response=final_response,
            is_internal=bool(event.internal),
        )
    return bridge


@pytest.mark.asyncio
async def test_opt_in_default_off_never_calls_the_bridge(runner):
    bridge = await _run_friction_pass(
        runner, verdict=_verdict(True, category="tool", severity="minor", confidence=0.9)
    )
    bridge.detect_friction.assert_not_called()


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
    bridge = await _run_friction_pass(
        runner, verdict=_verdict(True, category="tool", severity="minor", confidence=0.9), event=event
    )
    bridge.detect_friction.assert_not_called()


@pytest.mark.asyncio
async def test_dry_run_default_logs_candidate_without_touching_the_store(
    runner, hermes_home, caplog
):
    _enable_config(hermes_home)  # enabled, dry_run unset → default true
    with caplog.at_level(logging.INFO, logger="gateway.run"):
        bridge = await _run_friction_pass(
            runner,
            verdict=_verdict(True, category="tool", severity="major", confidence=0.9),
        )

    assert bridge.detect_friction.call_count == 1
    bridge.draft_friction_papercut.assert_not_called()  # dry-run never drafts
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
    bridge = await _run_friction_pass(
        runner,
        verdict=_verdict(True, category="tool", severity="major", confidence=0.9),
    )

    assert bridge.detect_friction.call_count == 1
    assert bridge.draft_friction_papercut.call_count == 1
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
    bridge = await _run_friction_pass(
        runner, verdict=_verdict(False, confidence=0.95)
    )

    assert bridge.detect_friction.call_count == 1
    assert _store_events(hermes_home) == []


@pytest.mark.asyncio
async def test_error_verdict_writes_nothing(runner, hermes_home):
    _enable_config(hermes_home, dry_run=False)
    bridge = await _run_friction_pass(
        runner, verdict=_verdict(False, error="http_500")
    )

    assert bridge.detect_friction.call_count == 1
    assert _store_events(hermes_home) == []


@pytest.mark.asyncio
async def test_tool_activity_records_reach_the_bridge(runner, hermes_home):
    """Python collects names in call order plus bounded result heads; Go
    assembles the evidence string, and that string is what the detector sees."""
    _enable_config(hermes_home, dry_run=True)
    long_payload = '{"success": false, "error": "' + "x" * 500 + '"}'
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
            {"role": "tool", "content": long_payload},
            {"role": "assistant", "content": "worked around it"},
        ],
    }
    bridge = await _run_friction_pass(
        runner,
        verdict=_verdict(False, confidence=0.8),
        agent_result=agent_result,
    )

    names, heads = bridge.summarize_tool_activity.call_args.args
    assert names == ["terminal", "read_file"]
    assert len(heads) == 1
    assert len(heads[0]) == 200  # payloads are bounded before they cross
    assert heads[0] == long_payload[:200]
    # the detector receives the bridge-assembled string, never the raw records
    activity = bridge.detect_friction.call_args.kwargs["tool_activity"]
    assert activity == _SUMMARY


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
