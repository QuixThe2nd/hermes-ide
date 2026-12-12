"""Unit tests for gateway.runtime_footer — the opt-in runtime-metadata footer
appended to final gateway replies."""

from __future__ import annotations

import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run_turn import GatewayTurnMixin
from gateway.runtime_footer import (
    _home_relative_cwd,
    _model_short,
    build_footer_line,
    format_runtime_footer,
)
from gateway.session import SessionEntry, SessionSource


# ---------------------------------------------------------------------------
# _model_short + _home_relative_cwd
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "model,expected",
    [
        ("openai/gpt-5.4", "gpt-5.4"),
        ("anthropic/claude-sonnet-4.6", "sonnet-4.6"),
        ("claude-opus-5-5", "opus-5-5"),
        ("gpt-5.4", "gpt-5.4"),
        ("gemini-3.1-pro", "gemini-3.1-pro"),
        ("claude", "claude"),
        ("", ""),
        (None, ""),
    ],
)
def test_model_short_drops_vendor_and_maker_prefix(model, expected):
    assert _model_short(model) == expected


def test_home_relative_cwd_collapses_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    # On Windows os.path.expanduser("~") reads USERPROFILE, not HOME.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    sub = tmp_path / "projects" / "hermes"
    sub.mkdir(parents=True)
    result = _home_relative_cwd(str(sub))
    assert result == os.path.join("~", "projects", "hermes")


# ---------------------------------------------------------------------------
# format_runtime_footer
# ---------------------------------------------------------------------------

def test_format_footer_all_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    # On Windows os.path.expanduser("~") reads USERPROFILE, not HOME.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path / "projects" / "hermes"))
    (tmp_path / "projects" / "hermes").mkdir(parents=True)
    out = format_runtime_footer(
        model="openrouter/openai/gpt-5.4",
        context_tokens=68000,
        context_length=100000,
        cwd=None,  # falls back to TERMINAL_CWD env var
        fields=("model", "context_pct", "cwd"),
    )
    assert out == "gpt-5.4 · 68% · " + os.path.join("~", "projects", "hermes")


def test_format_footer_skips_missing_context_length():
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=500,
        context_length=None,
        cwd="/tmp/wd",
        fields=("model", "context_pct", "cwd"),
    )
    # context_pct dropped silently; no "?%" artifact
    assert "%" not in out
    assert "gpt-5.4" in out
    assert os.path.abspath("/tmp/wd") in out


# ---------------------------------------------------------------------------
# build_footer_line — top-level entry point used by gateway/run.py
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# latency — opt-in wall-clock turn duration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0.0, "<1s"),
        (0.4, "<1s"),
        (0.999, "<1s"),
        (1.0, "1s"),
        (22.0, "22s"),
        (22.4, "22s"),
        (59.4, "59s"),
        (59.6, "1m00s"),
        (60.0, "1m00s"),
        (65.0, "1m05s"),
        (125.0, "2m05s"),
        (3600.0, "60m00s"),
    ],
)
def test_format_latency(seconds, expected):
    from gateway.runtime_footer import _format_latency

    assert _format_latency(seconds) == expected


def test_format_footer_latency_renders():
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=22.0,
        fields=("latency",),
    )
    assert out == "22s"


def test_format_footer_latency_skipped_when_unmeasured():
    """A call site that doesn't measure timing leaves the field out entirely."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=None,
        fields=("latency",),
    )
    assert out == ""


def test_format_footer_latency_skipped_when_negative():
    """A nonsensical (negative) duration is dropped rather than rendered."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=-1.0,
        fields=("latency",),
    )
    assert out == ""


def test_format_footer_latency_zero_renders_sub_second():
    """Zero is a real measurement (a very fast turn), not missing data."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=0.0,
        fields=("latency",),
    )
    assert out == "<1s"


def test_format_footer_latency_in_field_order(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    # On Windows os.path.expanduser("~") reads USERPROFILE, not HOME.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=68_000,
        context_length=100_000,
        cwd=str(tmp_path),
        turn_seconds=65.0,
        fields=("model", "context_pct", "latency", "cwd"),
    )
    assert out == "gpt-5.4 · 68% · 1m05s · ~"


# ---------------------------------------------------------------------------
# Default behaviour: footer is ON with the timing + call-count fields; cwd,
# latency and served_model stay opt-in.
# ---------------------------------------------------------------------------

_DEFAULT_FOOTER_FIELDS = [
    "model", "context_pct", "turn_time", "api_time", "tool_time", "overhead_time",
    "api_calls", "tool_calls",
]
# An absolute path that survives _home_relative_cwd unchanged on every host
# (os.path.abspath("/var/data") -> "C:\\var\\data" on Windows, "/var/data" on POSIX).
_VAR_DATA = os.path.abspath("/var/data")


def test_default_fields_include_timing_and_exclude_optins():
    from gateway.runtime_footer import _DEFAULT_FIELDS
    fields = list(_DEFAULT_FIELDS)
    assert fields == _DEFAULT_FOOTER_FIELDS
    for optin in ("cwd", "latency", "served_model"):
        assert optin not in fields


def test_default_fields_have_no_standalone_reasoning_segment():
    """Order contract: there is no standalone reasoning segment; tool_calls stays last."""
    from gateway.runtime_footer import _DEFAULT_FIELDS

    assert "reasoning" not in _DEFAULT_FIELDS
    assert _DEFAULT_FIELDS[-1] == "tool_calls"


# ---------------------------------------------------------------------------
# reasoning effort tag — the footer shows the effort the agent resolved for
# the turn; the proxy does not report the served effort back on the response
# ---------------------------------------------------------------------------


class _FooterEffortHost(GatewayTurnMixin):
    """Bare mixin host whose resident agent carries a configurable
    ``reasoning_config``, so the real footer build can be driven with each
    effort level the live call site might resolve."""

    def __init__(self, reasoning_config=None):
        self._reasoning_config = reasoning_config

    def _resident_agent_for(self, session_key):
        return SimpleNamespace(reasoning_config=self._reasoning_config)


@pytest.mark.parametrize("reasoning_config,expected", [
    ({"enabled": True, "effort": "medium"}, "opus-5-5 (med.)"),
    ({"enabled": True, "effort": "minimal"}, "opus-5-5 (min.)"),
    ({"enabled": True, "effort": "low"}, "opus-5-5 (low)"),
    ({"enabled": True, "effort": "high"}, "opus-5-5 (high)"),
    ({"enabled": True, "effort": "xhigh"}, "opus-5-5 (xhigh)"),
    ({"enabled": True, "effort": "max"}, "opus-5-5 (max)"),
    ({"enabled": False, "effort": "high"}, "opus-5-5 (off)"),
    (None, "opus-5-5"),
    ({"enabled": True, "effort": None}, "opus-5-5"),
    ({"enabled": True, "effort": ""}, "opus-5-5"),
])
def test_footer_renders_agent_resolved_effort_tag(monkeypatch, reasoning_config, expected):
    """The model field carries the effort the agent resolved for the turn:
    medium/minimal shorten to med./min., off and any other level render
    verbatim, and a missing/empty effort leaves the bare model name.

    Drives the real ``_build_turn_footer_line`` (extracted from the live call
    site in ``_handle_message_with_agent``) with the effort derived from the
    host's resident agent exactly the way the call site derives it."""
    monkeypatch.setattr("gateway.run._terminal_scope_cwd", lambda default="": "")
    host = _FooterEffortHost(reasoning_config)
    cfg = getattr(host._resident_agent_for("k"), "reasoning_config", None) or {}
    effort = "off" if cfg.get("enabled") is False else cfg.get("effort")
    line = host._build_turn_footer_line(
        {"model": "claude-opus-5-5"},
        turn_seconds=2.0, response_time=None, api_calls=0,
        reasoning_effort=effort if isinstance(effort, str) and effort else None,
    )
    assert line == expected


# ---------------------------------------------------------------------------
# live call site — the footer built inside _handle_message_with_agent carries
# the resident agent's resolved effort (guards against an unbound name there)
# ---------------------------------------------------------------------------


def _effort_source():
    return SessionSource(
        platform=Platform.DISCORD,
        chat_id="-1001",
        chat_type="group",
        user_id="12345",
    )


def _effort_runner(monkeypatch, tmp_path):
    """Real GatewayRunner wired the way tests/gateway/test_gateway_silence_tokens.py
    wires it: only the agent run and the resident-agent lookup are stubbed."""
    runner = gateway_run.GatewayRunner(GatewayConfig())
    runner.adapters = {}
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._pending_messages = {}
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._handle_active_session_busy_message = AsyncMock(return_value=False)
    runner._session_db = MagicMock()
    runner._cache_session_source = lambda _key, _source: None
    runner._is_session_run_current = lambda _key, _gen: True
    runner._reply_anchor_for_event = lambda _event: None
    runner._get_guild_id = lambda _event: None
    runner._should_send_voice_reply = lambda *_a, **_kw: False
    runner.hooks = MagicMock()
    runner.hooks.emit = AsyncMock()

    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = SessionEntry(
        session_key="agent:main:discord:group:-1001:12345",
        session_id="sess-effort",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.DISCORD,
        chat_type="group",
    )
    runner.session_store.load_transcript.return_value = []
    runner.session_store.append_to_transcript = MagicMock()
    runner.session_store.update_session = MagicMock()

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"}
    )
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100_000,
    )
    return runner


@pytest.mark.asyncio
async def test_live_call_site_footer_carries_resolved_effort(monkeypatch, tmp_path):
    """The real ``_handle_message_with_agent`` resolves the resident agent's
    reasoning effort and the footer it appends renders ``model (effort)``."""
    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value={
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "tools": [],
        "history_offset": 0,
        "last_prompt_tokens": 0,
        "api_calls": 1,
        "failed": False,
        "model": "opus-5-5",
    })

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-7"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "opus-5-5 (max)" in response



@pytest.mark.asyncio
async def test_live_call_site_router_owned_footer_shows_served_effort(monkeypatch, tmp_path):
    """Router-owned route: the configured effort (``max``) never reaches the wire,
    so the footer shows only the effort the router returned on the response. The
    route flag rides the turn result — the resident agent's configured effort
    must never leak through."""
    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value={
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "tools": [],
        "history_offset": 0,
        "last_prompt_tokens": 0,
        "api_calls": 1,
        "failed": False,
        "model": "opus-5-5",
        "router_reasoning": True,
        "served_reasoning_effort": "high",
    })

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-8"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "opus-5-5 (high)" in response
    assert "max" not in response


@pytest.mark.asyncio
async def test_live_call_site_router_owned_footer_omits_effort_when_unknown(monkeypatch, tmp_path):
    """Router-owned route whose response carried no reasoning.effort: bare model,
    never the configured client effort the router ignored."""
    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value={
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "tools": [],
        "history_offset": 0,
        "last_prompt_tokens": 0,
        "api_calls": 1,
        "failed": False,
        "model": "opus-5-5",
        "router_reasoning": True,
    })

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-9"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "opus-5-5" in response
    assert "(max)" not in response


@pytest.mark.asyncio
async def test_live_call_site_router_owned_footer_without_resident_agent(monkeypatch, tmp_path):
    """Missing resident agent (cache eviction): the route flag rides the turn
    result, so the footer still shows the served effort instead of demoting to
    the configured fallback config that never existed."""
    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: None
    runner._run_agent = AsyncMock(return_value={
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "tools": [],
        "history_offset": 0,
        "last_prompt_tokens": 0,
        "api_calls": 1,
        "failed": False,
        "model": "opus-5-5",
        "router_reasoning": True,
        "served_reasoning_effort": "high",
    })

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-10"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "opus-5-5 (high)" in response


def _shape_agent_result_via_run_sync(agent_result):
    """Drive the real ``TurnRunner.run_sync`` — the executor body that rebuilds
    the agent result into the gateway result dict — with only the turn
    collaborator seams stubbed (same recipe as
    tests/gateway/test_turn_runner_phase_timing.py::_drive_run_sync)."""
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext

    runner = MagicMock()
    runner._resolve_session_agent_runtime.return_value = ("m", {})
    agent = SimpleNamespace(context_compressor=None, model=agent_result.get("model", "m"))
    ctx = TurnContext(
        source=SessionSource(platform=Platform.DISCORD, chat_id="c", user_id="u"),
        message="question", history=[], session_id="sid", session_key="key",
        user_config={}, _run_still_current=lambda: True,
    )
    turn = TurnRunner(runner, ctx)

    def _resolve_turn_agent(*_a, **_kw):
        ctx.agent_holder[0] = agent  # mirrors the real collaborator (interrupt support + usage read)
        return agent, False

    none = lambda *a, **kw: None  # noqa: E731
    stubs = {
        "_wire_turn_agent_callbacks": none, "_finish_stream_consumer": none,
        "_setup_stream_consumer": lambda *a, **kw: (None, None, None, False),
        "_resolve_turn_agent": _resolve_turn_agent,
        "_load_turn_history": lambda *a, **kw: ([], None, []),
        "_prepare_turn_message": lambda *a, **kw: MagicMock(blocked_error=None, agent_history=[]),
        "_run_conversation_with_session": lambda *a, **kw: agent_result,
        "_sync_session_after_run": lambda *a, **kw: (False, "sid", 0),
    }
    for name, stub in stubs.items():
        setattr(turn, name, stub)
    return turn.run_sync()


@pytest.mark.asyncio
async def test_live_footer_shows_served_effort_after_run_sync_shapes_the_result(monkeypatch, tmp_path):
    """Observed defect: ``run_sync`` rebuilds the agent result into the gateway
    result and dropped the router-effort keys, so the footer fell back to the
    resident agent's configured effort (``max``) instead of the effort the
    router reported back (``medium``) on a router-owned route.

    Shapes the result through the real ``run_sync`` (the rebuild under test),
    then feeds that exact gateway result into the live footer path."""
    agent_result = {
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "api_calls": 1,
        "failed": False,
        "model": "opus-5-5",
        "router_reasoning": True,
        "served_reasoning_effort": "medium",
    }
    shaped = _shape_agent_result_via_run_sync(agent_result)
    assert shaped.get("router_reasoning") is True
    assert shaped.get("served_reasoning_effort") == "medium"

    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value=shaped)

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-11"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "opus-5-5 (med.)" in response
    assert "(max)" not in response


def _codex_capture_agent(router_reasoning):
    """Minimal stand-in for ``run_codex_stream`` (same shape as
    tests/agent/test_served_model.py's), so the live footer test drives the
    real stream-capture path instead of hand-setting the turn result."""
    return SimpleNamespace(
        session_id="",
        provider="custom:litellm",
        model="hermes",
        last_served_reasoning_effort=None,
        _router_reasoning=router_reasoning,
        _interrupt_requested=False,
        _last_api_first_chunk_at=None,
        _touch_activity=lambda *_: None,
        _fire_stream_delta=lambda *_: None,
        _fire_reasoning_delta=lambda *_: None,
        _client_log_context=lambda: "",
    )


def _footer_result_from_stream(model, agent):
    from agent.served_model import served_reasoning_effort

    return {
        "final_response": "done",
        "messages": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "done"},
        ],
        "tools": [],
        "history_offset": 0,
        "last_prompt_tokens": 0,
        "api_calls": 1,
        "failed": False,
        "model": model,
        "router_reasoning": True,
        "served_reasoning_effort": served_reasoning_effort(agent),
    }


@pytest.mark.asyncio
async def test_live_call_site_router_owned_footer_no_tag_when_stream_reports_no_applied_effort(monkeypatch, tmp_path):
    """Observed defect, end to end: router-owned route whose config effort is
    ``max``; the upstream echoes ``max`` as its own default on the terminal
    frame while the router reports no applied effort (no ``six_effort``). The
    footer must render the bare model name with no parenthetical."""
    from agent.codex_runtime import run_codex_stream

    def events():
        yield {"type": "response.output_text.delta", "delta": "Yes."}
        yield {"type": "response.completed",
               "response": {"id": "fixture", "status": "completed",
                            "reasoning": {"effort": "max"}}}

    agent = _codex_capture_agent(router_reasoning=True)
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **_: events()))
    run_codex_stream(agent, {"model": "hermes", "input": "Say Yes."}, client=client)

    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value=_footer_result_from_stream("k3.1-pro", agent))

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-11"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "k3.1-pro" in response
    assert "k3.1-pro (" not in response
    assert "(max)" not in response


@pytest.mark.asyncio
async def test_live_call_site_router_owned_footer_shows_router_applied_effort(monkeypatch, tmp_path):
    """The router's ``six_effort`` stamp (the effort actually sent upstream)
    renders verbatim; the configured client effort ``max`` never leaks in."""
    from agent.codex_runtime import run_codex_stream

    def events():
        yield {"type": "response.created", "six_effort": "high",
               "response": {"id": "fixture", "status": "in_progress"}}
        yield {"type": "response.output_text.delta", "delta": "Yes."}
        yield {"type": "response.completed", "six_effort": "high",
               "response": {"id": "fixture", "status": "completed"}}

    agent = _codex_capture_agent(router_reasoning=True)
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **_: events()))
    run_codex_stream(agent, {"model": "hermes", "input": "Say Yes."}, client=client)

    runner = _effort_runner(monkeypatch, tmp_path)
    runner._resident_agent_for = lambda _key: SimpleNamespace(
        reasoning_config={"enabled": True, "effort": "max"}
    )
    runner._run_agent = AsyncMock(return_value=_footer_result_from_stream("k3.1-pro", agent))

    response = await runner._handle_message_with_agent(
        MessageEvent(text="question", source=_effort_source(), message_id="msg-12"),
        _effort_source(), "agent:main:discord:group:-1001:12345", 1,
    )

    assert "k3.1-pro (high)" in response
    assert "max" not in response


def test_enabled_without_fields_gives_timing():
    out = build_footer_line(
        model="openai/gpt-5.4",
        context_tokens=50_000, context_length=1_000_000,
        turn_time=20.0, api_time=12.0, tool_time=5.0, api_calls=3, tool_calls=9,
    )
    assert out == "gpt-5.4 · 5% · 20s · api 12s · tools 5.0s · other 3.0s · 3 calls · 9 tools"


def test_footer_compact_reference_case():
    """Compact-format contract case: a claude model with no tool activity drops
    the maker prefix, renders `tools 0`, and has no reasoning segment or effort
    parenthetical. Vendor-prefixed input gives the same line."""
    common = dict(
        context_tokens=23_000, context_length=100_000,
        turn_time=14.9, api_time=11.0, tool_time=0.0, api_calls=1, tool_calls=0,
    )
    expected = "opus-5-5 · 23% · 15s · api 11s · tools 0 · other 3.9s · 1 call"
    assert build_footer_line(model="claude-opus-5-5", **common) == expected
    assert build_footer_line(model="anthropic/claude-opus-5-5", **common) == expected


def test_served_model_alias_uses_maker_stripped_name():
    """The opt-in `alias → served` line shortens the alias with the same rules
    as the model field; a served model equal to the raw (un-shortened) alias
    is still the same model and is skipped."""
    line = format_runtime_footer(
        model="anthropic/claude-opus-5-5", context_tokens=0, context_length=None, cwd="/x",
        served_model="grok-4.6", fields=["served_model"])
    assert line == "opus-5-5 → grok-4.6"
    assert format_runtime_footer(
        model="anthropic/claude-opus-5-5", context_tokens=0, context_length=None, cwd="/x",
        served_model="claude-opus-5-5", fields=["served_model"]) == ""


@pytest.mark.parametrize("count,expected", [(1, "1 tool"), (9, "9 tools"), (0, ""), (None, "")])
def test_tool_calls_field(count, expected):
    out = format_runtime_footer(model=None, context_tokens=0, context_length=None,
                                tool_calls=count, fields=("tool_calls",))
    assert out == expected


def test_turn_metrics_keeps_timing_tool_calls_and_phase_times():
    from gateway.runtime_footer import turn_metrics

    result = {"api_time": 1.5, "tool_time": 2.5, "tool_calls": 4, "final_response": "x"}
    assert turn_metrics(result) == {
        "api_time": 1.5, "tool_time": 2.5, "tool_calls": 4,
        "mem_time": None, "setup_time": None, "compress_time": None, "save_time": None,
        "router_reasoning": None, "served_reasoning_effort": None,
    }
    result["mem_time"] = 3.2
    result["router_reasoning"] = True
    result["served_reasoning_effort"] = "medium"
    assert turn_metrics(result)["mem_time"] == 3.2
    assert turn_metrics(result)["router_reasoning"] is True
    assert turn_metrics(result)["served_reasoning_effort"] == "medium"
    assert turn_metrics(None) == {
        "api_time": None, "tool_time": None, "tool_calls": None,
        "mem_time": None, "setup_time": None, "compress_time": None, "save_time": None,
        "router_reasoning": None, "served_reasoning_effort": None,
    }


@pytest.mark.parametrize(
    "model,tokens,window,cwd,expected",
    [
        ("openai/gpt-5.4", 50_247, 1_000_000, _VAR_DATA, "gpt-5.4 · 5%"),
        ("m", 0, None, _VAR_DATA, "m"),
        ("", 10, 100, "", "10%"),
    ],
)
def test_default_footer_omits_cwd_and_unmeasured_fields(
    monkeypatch, model, tokens, window, cwd, expected
):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = format_runtime_footer(
        model=model, context_tokens=tokens, context_length=window, cwd=cwd, turn_seconds=22.0,
    )
    assert out == expected


def test_default_build_footer_line_ignores_turn_seconds(monkeypatch):
    """build_footer_line with default fields is unaffected by turn_seconds."""
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    common = dict(
        model="openai/gpt-5.4",
        context_tokens=50_247,
        context_length=1_000_000,
        cwd=_VAR_DATA,
    )
    baseline = build_footer_line(**common)
    with_timing = build_footer_line(**common, turn_seconds=125.0)
    assert baseline == "gpt-5.4 · 5%"
    assert with_timing == baseline


# ---------------------------------------------------------------------------
# Default `model` field — shows short served model when proxy differs from request
# ---------------------------------------------------------------------------


def test_default_model_field_shows_served_when_differs(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = format_runtime_footer(
        model="hermes",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model="xai/grok-4.6",
    )
    assert out.startswith("grok-4.6")
    assert not out.startswith("hermes")


def test_default_model_field_unchanged_without_served_model(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = format_runtime_footer(
        model="hermes",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model=None,
    )
    assert out.startswith("hermes")


def test_default_model_field_unchanged_when_served_equals_request(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = format_runtime_footer(
        model="hermes",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model="hermes",
    )
    assert out.startswith("hermes")

    out2 = format_runtime_footer(
        model="grok-4.6",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model="xai/grok-4.6",
    )
    assert out2.startswith("grok-4.6")


def test_format_footer_served_model_is_opt_in_and_skips_same_model():
    """#54864: `served_model` renders `alias → served` only when listed AND the served model
    differs from the requested one; the default field set never shows it."""
    # Default fields: served model is invisible.
    assert "→" not in format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20")
    line = format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20", fields=["served_model"])
    assert line == "hermes-router → gpt-4o-2024-11-20"
    # Hermes fallback route: requested primary → active model.
    line = format_runtime_footer(
        model="qwen/qwen3.8-max", context_tokens=0, context_length=None, cwd="/x",
        requested_model="gpt-5.6-sol", served_model="qwen/qwen3.8-max", fields=["served_model"])
    assert line == "gpt-5.6-sol → qwen/qwen3.8-max"
    # Served == requested (no header, no fallback): field skipped, nothing empty rendered.
    assert format_runtime_footer(
        model="gpt-5.4", context_tokens=0, context_length=None, cwd="/x",
        served_model=None, fields=["served_model"]) == ""


def test_default_model_field_ignores_undisplayable_served_hash(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    hash_served = "31324f758efb073636feda516865fd641caf2eb384a3e86bd0fe7e5d80aca6c4"
    out = format_runtime_footer(
        model="hermes",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model=hash_served,
    )
    assert out.startswith("hermes")
    assert hash_served not in out

    out_served_field = format_runtime_footer(
        model="hermes",
        context_tokens=0,
        context_length=None,
        cwd="",
        served_model=hash_served,
        fields=["served_model"],
    )
    assert out_served_field == ""
