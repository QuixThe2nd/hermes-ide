"""Legacy values resolve onto the opencode delegate route (regression for the
opencode-only external delegate route)."""

import pytest

import tools.delegate_tool as delegate_tool


def test_backends_are_exactly_subagent_and_opencode():
    assert delegate_tool._BACKENDS == ("subagent", "opencode")


def test_schema_backend_enum_is_exactly_subagent_and_opencode():
    schema = delegate_tool.DELEGATE_TASK_SCHEMA
    backend = schema["parameters"]["properties"]["backend"]
    assert backend["enum"] == ["subagent", "opencode"]


def _patch_opencode(monkeypatch, result="HANDLED"):
    captured = {}

    def _handler(args, **kw):
        captured["args"] = dict(args)
        captured["kw"] = dict(kw)
        return result

    monkeypatch.setattr("tools.opencode_agent_tool.check_opencode_requirements", lambda: True)
    monkeypatch.setattr("tools.opencode_agent_tool._handle_delegate_opencode_agent", _handler)
    return captured


def test_legacy_value_reaches_opencode_handler(monkeypatch):
    captured = _patch_opencode(monkeypatch)
    out = delegate_tool._delegate_agent_handler(
        {"backend": "claude", "goal": "do the thing", "workdir": "/tmp"}
    )
    assert out == "HANDLED"
    assert captured["args"]["task"] == "do the thing"


def test_legacy_code_value_reaches_opencode_handler(monkeypatch):
    captured = _patch_opencode(monkeypatch, result="ALIAS")
    out = delegate_tool._delegate_agent_handler(
        {"backend": "claude-code", "goal": "do the thing", "workdir": "/tmp"}
    )
    assert out == "ALIAS"
    assert captured["args"]["task"] == "do the thing"


def test_legacy_context_is_folded_into_goal(monkeypatch):
    captured = _patch_opencode(monkeypatch)
    delegate_tool._delegate_agent_handler(
        {
            "backend": "claude",
            "goal": "do the thing",
            "context": "the reason",
            "workdir": "/tmp",
        }
    )
    assert captured["args"]["task"] == "do the thing\n\nContext:\nthe reason"
    assert "context" not in captured["args"]


def test_non_opencode_model_is_dropped(monkeypatch):
    captured = _patch_opencode(monkeypatch)
    delegate_tool._delegate_agent_handler(
        {
            "backend": "claude",
            "goal": "do the thing",
            "workdir": "/tmp",
            "model": "claude-sonnet-4",
        }
    )
    assert not captured["args"].get("model")


def test_opencode_model_is_kept(monkeypatch):
    captured = _patch_opencode(monkeypatch)
    delegate_tool._delegate_agent_handler(
        {
            "backend": "claude",
            "goal": "do the thing",
            "workdir": "/tmp",
            "model": "opencode/deepseek-v4.1-flash-free",
        }
    )
    assert captured["args"]["model"] == "opencode/deepseek-v4.1-flash-free"


def test_subagent_backend_is_untouched(monkeypatch):
    captured = {}

    def _fake_delegate_agent(**kwargs):
        captured.update(kwargs)
        return "SUBAGENT"

    monkeypatch.setattr("tools.delegate_tool.delegate_agent", _fake_delegate_agent)
    out = delegate_tool._delegate_agent_handler(
        {
            "backend": "subagent",
            "goal": "do the thing",
            "context": "the reason",
        }
    )
    assert out == "SUBAGENT"
    assert captured["context"] == "the reason"


@pytest.mark.parametrize(
    "backend,args,route,goal,model,ok",
    [
        ("claude", {"goal": "do it"}, "opencode", "do it", "", True),
        ("claude-code", {}, "opencode", "", "", True),
        ("claudecode", {}, "opencode", "", "", True),
        ("  Claude  ", {}, "opencode", "", "", True),
        ("subagent", {"goal": "g", "model": "m", "context": "c"}, "subagent", "g", "m", False),
        (
            "claude",
            {"goal": "do it", "context": "why it matters"},
            "opencode",
            "do it\n\nContext:\nwhy it matters",
            "",
            True,
        ),
        (
            "claude",
            {"task": "do it", "context": "why it matters"},
            "opencode",
            "do it\n\nContext:\nwhy it matters",
            "",
            True,
        ),
        (
            "claude",
            {"goal": "", "task": "from task", "context": "c"},
            "opencode",
            "from task\n\nContext:\nc",
            "",
            True,
        ),
        (
            "claude",
            {"model": "opencode/deepseek-v4.1-flash-free"},
            "opencode",
            "",
            "opencode/deepseek-v4.1-flash-free",
            True,
        ),
        ("claude", {"model": "claude-sonnet-4"}, "opencode", "", "", True),
        ("claude", {"goal": "do it", "context": "   "}, "opencode", "do it", "", True),
    ],
)
def test_resolve_route_matches_go_table(backend, args, route, goal, model, ok):
    working = dict(args)
    normalized = delegate_tool._normalize_backend(backend)
    assert delegate_tool._resolve_route(normalized, working) == route
    if not ok:
        assert working == args
        return
    if "goal" in args or "task" in args:
        assert working["goal"] == goal
    if model:
        assert working["model"] == model
    else:
        assert not working.get("model")
    assert "context" not in working
