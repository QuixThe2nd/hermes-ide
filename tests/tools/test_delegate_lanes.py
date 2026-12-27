"""Behavior contracts for always-on delegation lanes and the OMP backend."""

import copy
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import tools.delegate_tool as generic_delegate
from hermes_constants import get_hermes_home
from tools import delegate_lane_specs as specs
from tools import delegate_lane_tool as lane_tool
from tools import delegate_tool_omp as omp
from tools.delegate_lane_specs import LANE_NAMES, LANE_TOOL_NAMES, resolve_lane_spec
from tools.registry import registry


@pytest.fixture
def workdir(tmp_path):
    directory = tmp_path / "workspace"
    directory.mkdir()
    return directory

@pytest.fixture(autouse=True)
def _finite_session(monkeypatch):
    """These tests exercise the inline lane chain; the detached dispatch
    contract lives in test_delegate_work_start_nonblocking.py."""
    monkeypatch.setattr(
        "tools.async_delegation._omitted_default_delivery_supported", lambda: False
    )


def _configure(monkeypatch, lanes, omp_config=None, **delegation):
    # Pin the omp binary so the harness probe is host-independent; dispatch
    # tests stub the runner itself.
    config = {"lanes": lanes, "omp": omp_config or {"binary": sys.executable}, **delegation}
    monkeypatch.setattr(specs, "_cfg", lambda: config)
    monkeypatch.setattr(lane_tool, "_cfg", lambda: config)


@pytest.mark.parametrize("lane_name,harness", [
    ("ui_dev", "omp"),
    ("client_dev", "claude"),
    ("backend_dev", "omp"),
    ("reverse_engineer", "subagent"),
])
def test_each_lane_resolves_harness_and_ordered_models(lane_name, harness):
    spec = resolve_lane_spec(lane_name, {
        lane_name: {"harness": harness, "models": ["provider/first", "provider/second"]},
    })
    assert spec["name"] == lane_name
    assert spec["harness"] == harness
    assert spec["models"] == ["provider/first", "provider/second"]


def test_config_can_override_one_field_without_losing_lane_defaults():
    default = resolve_lane_spec("ui_dev", {})
    overridden = resolve_lane_spec("delegate_ui_dev", {"ui_dev": {"reviewer": "UI reviewer"}})
    assert overridden["reviewer"] == "UI reviewer"
    assert overridden["models"] == default["models"]
    assert overridden["soul"] == default["soul"]


@pytest.mark.parametrize("lane_name", LANE_NAMES)
def test_lane_soul_material_contains_single_ownership_guidance(lane_name):
    from tools.delegation_ownership import (
        CODEBASE_OWNERSHIP_GUIDANCE,
        CODEBASE_OWNERSHIP_SENTENCE,
    )

    material = lane_tool._soul_material(resolve_lane_spec(lane_name, {}))

    assert material.count(CODEBASE_OWNERSHIP_SENTENCE) == 1
    assert material.count(CODEBASE_OWNERSHIP_GUIDANCE) == 1
    if lane_name == "reverse_engineer":
        assert "Do not modify the target artifacts." in material
        assert "never to analyzed target artifacts" in material


def test_quota_error_advances_chain_and_receipt_names_winner(monkeypatch, workdir):
    _configure(monkeypatch, {"ui_dev": {"models": ["provider/limited", "provider/winner"]}})
    calls = []

    def _attempt(spec, task, directory, model, timeout, context):
        calls.append(model)
        if model.endswith("limited"):
            return {"success": False, "errorStatus": 429, "error": "quota exhausted"}
        return {"success": True, "final_report": "UI updated\nChecks passed"}

    monkeypatch.setitem(lane_tool._RUNNERS, "omp", _attempt)
    result = json.loads(registry.dispatch(
        "delegate_ui_dev", {"task": "Align the panel", "workdir": str(workdir)}
    ))
    assert calls == ["provider/limited", "provider/winner"]
    assert result["success"] is True
    assert result["model"] == "provider/winner"
    assert "model: provider/winner" in result["receipt"]
    assert result["final_report"].endswith(result["receipt"])
    assert [attempt["success"] for attempt in result["attempts"]] == [False, True]


def test_non_quota_error_does_not_advance_chain(monkeypatch, workdir):
    _configure(monkeypatch, {"backend_dev": {"models": ["first", "second"]}})
    calls = []

    def _failure(*args):
        calls.append(args[3])
        return {"success": False, "error": "migration contract test failed"}

    monkeypatch.setitem(lane_tool._RUNNERS, "omp", _failure)
    result = json.loads(registry.dispatch(
        "delegate_backend_dev", {"task": "Change the API", "workdir": str(workdir)}
    ))
    assert calls == ["first"]
    assert result["success"] is False
    assert result["final_report"].endswith(result["receipt"])


def test_omp_argv_has_required_flags_model_soul_and_tools(tmp_path):
    session_dir = tmp_path / "sessions"
    transcript = session_dir / "session.jsonl"
    argv = omp.build_omp_argv(
        "provider/model", "Inspect the layout", binary="omp",
        soul=Path("soul.md"), tools_allowlist=["read", "grep"],
        session_dir=session_dir,
    )
    assert "--no-session" not in argv
    assert argv[1:6] == ["-p", "--mode", "json", "--auto-approve", "--model"]
    assert argv[6] == "provider/model"
    assert argv[argv.index("--session-dir") + 1] == str(session_dir)
    assert argv[argv.index("--append-system-prompt") + 1] == "soul.md"
    assert argv[argv.index("--tools") + 1] == "read,grep"
    assert argv[-1] == "Inspect the layout"
    assert "test-key" not in " ".join(argv)

    restored = omp.build_omp_argv(
        "provider/model", "Inspect the layout", binary="omp",
        soul=Path("soul.md"), tools_allowlist=["read", "grep"],
        session_dir=session_dir, restore=transcript,
    )
    assert "--no-session" not in restored
    assert restored[restored.index("--resume") + 1] == str(transcript)
    assert "Inspect the layout" not in restored
    assert restored[restored.index("--append-system-prompt") + 1] == "soul.md"
    assert restored[restored.index("--tools") + 1] == "read,grep"
    assert "test-key" not in " ".join(restored)
    assert "--wait-async" in argv and "--wait-async" in restored


def test_omp_run_loads_secret_and_stages_only_declared_mcp(monkeypatch, tmp_path, workdir):
    secrets = tmp_path / "omp.env"
    secrets.write_text("LITELLM_API_KEY=test-key\n", encoding="utf-8")
    soul = tmp_path / "soul.md"
    soul.write_text("Preserve spacing.", encoding="utf-8")
    mcp_source = tmp_path / "analysis.json"
    mcp_source.write_text('{"servers": {}}', encoding="utf-8")
    plain_workdir = tmp_path / "plain-workspace"
    plain_workdir.mkdir()
    invocations = []

    def _completed(argv, **kwargs):
        invocations.append((argv, kwargs))
        event = {"type": "turn_end", "message": {"content": [{"text": "analysis complete"}]}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(event) + "\n", stderr="")

    monkeypatch.setattr(omp.subprocess, "run", _completed)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    config = {"binary": "omp", "secrets_file": str(secrets)}
    re_spec = resolve_lane_spec("reverse_engineer", {"reverse_engineer": {
        # The bundled reverse_engineer default is goal mode; pin the one-shot
        # arm explicitly so this test keeps covering the print path.
        "soul": str(soul), "mcp": str(mcp_source), "tools_allowlist": ["read"],
        "goal": False,
    }})
    ui_spec = resolve_lane_spec("ui_dev", {"ui_dev": {"soul": "", "mcp": None}})
    with_mcp = omp.run_omp_lane(
        re_spec, "Analyze", str(workdir), "provider/model", omp_config=config,
    )
    without_mcp = omp.run_omp_lane(
        ui_spec, "Analyze", str(plain_workdir), "provider/model", omp_config=config,
    )
    assert with_mcp["success"] is True and without_mcp["success"] is True
    assert (workdir / ".omp" / "mcp.json").read_text(encoding="utf-8") == mcp_source.read_text(
        encoding="utf-8"
    )
    assert not (plain_workdir / ".omp" / "mcp.json").exists()
    # subprocess.run is patched globally here, so ancillary calls (e.g. the
    # tailscale viewer-URL probe) are recorded too - pick the omp invocation.
    omp_calls = [(a, k) for a, k in invocations if a and a[0] == "omp"]
    assert omp_calls, invocations
    argv, kwargs = omp_calls[0]
    assert "--append-system-prompt" in argv
    assert kwargs["cwd"] == str(workdir)
    assert kwargs["env"]["LITELLM_API_KEY"] == "test-key"
    assert all("test-key" not in str(argument) for argument in argv)


def test_staged_mcp_calls_may_take_longer_than_omp_allows_by_itself():
    assert omp._MCP_TIMEOUT_MS > 30_000


@pytest.mark.parametrize("server,timeout", [
    ({"command": "ida-mcp", "env": {"KEY": "env-secret"}}, omp._MCP_TIMEOUT_MS),
    ({"url": "https://analysis.test/mcp", "timeout": None}, omp._MCP_TIMEOUT_MS),
    ({"command": "ida-mcp", "timeout": 45_000}, 45_000),
    ({"command": "ida-mcp", "timeout": 0}, 0),
], ids=["absent", "null", "own", "disabled"])
def test_staged_mcp_server_gets_time_for_a_slow_call_unless_it_sets_its_own(tmp_path, workdir, server, timeout):
    source = tmp_path / "analysis.json"
    source.write_text(json.dumps({"mcpServers": {"ida": server, "fast": {"command": "x", "timeout": 1}}, "extra": 1}))
    original = source.read_bytes()
    target = omp.stage_mcp_config(workdir, {"source": str(source)})
    assert json.loads(target.read_text()) == {
        "mcpServers": {"ida": {**server, "timeout": timeout}, "fast": {"command": "x", "timeout": 1}}, "extra": 1}
    assert target.stat().st_mode & 0o777 == 0o600
    assert source.read_bytes() == original


@pytest.mark.parametrize("content", [
    '{"mcpServers": {"ida": {"command": "x", "env": {"KEY": "env-secret"}}}',
    '{"mcpServers": ["env-secret"]}',
    '{"mcpServers": {"ida": "env-secret"}}',
    '["env-secret"]',
], ids=["cut-off", "server-list", "server-string", "list"])
def test_mcp_source_omp_cannot_use_is_staged_as_it_is_and_never_quoted(tmp_path, workdir, caplog, content):
    caplog.set_level("DEBUG")
    source = tmp_path / "analysis.json"
    source.write_text(content)
    target = omp.stage_mcp_config(workdir, str(source))
    assert target.read_text() == source.read_text() == content
    assert target.stat().st_mode & 0o777 == 0o600
    assert "env-secret" not in caplog.text


def test_mcp_source_that_is_the_staged_file_itself_is_not_overwritten(workdir):
    source = workdir / ".omp" / "mcp.json"
    source.parent.mkdir()
    source.write_text('{"mcpServers": {"ida": {"command": "x", "env": {"KEY": "env-secret"}}}}')
    original = source.read_bytes()
    with pytest.raises(OSError) as refused:
        omp.stage_mcp_config(workdir, str(source))
    assert "env-secret" not in str(refused.value)
    assert source.read_bytes() == original


def test_omp_jsonl_extracts_turn_end_text_and_quota_status():
    lines = [
        {"type": "turn_end", "message": {"content": [{"text": "first"}, {"text": " report"}]}},
        {"type": "error", "errorStatus": 403, "error": {"message": "quota exhausted"}},
    ]
    parsed = omp.parse_omp_events("\n".join(json.dumps(line) for line in lines))
    assert parsed["final_report"] == "first report"
    assert parsed["errorStatus"] == 403
    assert parsed["quota"] is True


# --- OMP RPC goal mode --------------------------------------------------------


def _write_fake_omp(tmp_path: Path) -> Path:
    """Write a fake omp RPC stand-in driven by markers in the objective.

    Objective markers pick the transcript: ``REFUSE`` answers the create with
    a failed response, ``BUDGET`` ends the goal ``budget-limited`` after two
    assistant turns, ``EXIT`` closes its output and quits with code 3 after them, ``NOISY`` first fills
    a stderr pipe nobody reads; anything else plays
    ready + accepted create + an assistant turn + a turn that completes the goal
    + the final assistant turn and then idles until terminated (as the real RPC
    server does).
    """
    script = tmp_path / "omp-fake"
    script.write_text(
        """#!__PYTHON__
import json
import os
import sys
import time


def emit(frame):
    print(json.dumps(frame), flush=True)


def emit_turn_end(text):
    emit({"type": "turn_end", "message": {"role": "assistant", "content": [{"text": text}]}})


argv_out = os.environ.get("FAKE_OMP_ARGV_OUT")
if argv_out:
    with open(argv_out, "w", encoding="utf-8") as fh:
        json.dump(sys.argv, fh)

system_out = os.environ.get("FAKE_OMP_SYSTEM_OUT")
if system_out and "--append-system-prompt" in sys.argv:
    prompt_path = sys.argv[sys.argv.index("--append-system-prompt") + 1]
    with open(prompt_path, encoding="utf-8") as source:
        prompt_text = source.read()
    with open(system_out, "w", encoding="utf-8") as target:
        target.write(prompt_text)

emit({"type": "ready", "protocolVersion": 1})
for line in sys.stdin:
    try:
        command = json.loads(line)
    except ValueError:
        continue
    if command.get("type") != "goal":
        continue
    objective = str(command.get("objective") or "")
    objective_out = os.environ.get("FAKE_OMP_OBJECTIVE_OUT")
    if objective_out:
        with open(objective_out, "w", encoding="utf-8") as target:
            target.write(objective)
    if "REFUSE" in objective:
        emit({"id": command["id"], "type": "response", "command": "goal",
              "success": False, "message": "goal mode disabled"})
        break
    if "NOISY" in objective:
        sys.stderr.write("x" * 1_000_000)
    emit({"type": "goal_updated", "goal": {"id": "g1", "objective": objective,
                                           "status": "active"}})
    emit({"id": command["id"], "type": "response", "command": "goal",
          "success": True,
          "data": {"goal": {"id": "g1", "objective": objective,
                            "status": "active"}}})
    emit_turn_end("partial findings")
    if "EXIT" in objective or "BUDGET" in objective:
        emit_turn_end("final analysis complete")
    if "EXIT" in objective:
        os.close(1)
        time.sleep(0.5)
        os._exit(3)
    if "BUDGET" in objective:
        emit({"type": "goal_updated",
              "goal": {"id": "g1", "objective": objective, "status": "budget-limited"}})
        break
    emit({"type": "turn_start"})
    emit({"type": "goal_updated",
          "goal": {"id": "g1", "objective": objective, "status": "complete"}})
    emit_turn_end("completing the goal")
    emit({"type": "turn_start"})
    emit_turn_end("final analysis complete")
    emit({"type": "agent_end", "isTerminal": True})
    emit({"type": "session_settled"})
    while True:
        time.sleep(1)
""".replace("__PYTHON__", sys.executable),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _goal_lane_config(monkeypatch, tmp_path, workdir, *, lanes=None):
    secrets = tmp_path / "omp.env"
    secrets.write_text("LITELLM_API_KEY=test-key\n", encoding="utf-8")
    soul = tmp_path / "soul.md"
    soul.write_text("RE soul rules", encoding="utf-8")
    mcp_source = tmp_path / "analysis.json"
    mcp_source.write_text('{"servers": {}}', encoding="utf-8")
    overlay = {"soul": str(soul), "mcp": str(mcp_source), "tools_allowlist": ["read"]}
    config = {"binary": "", "secrets_file": str(secrets)}
    _configure(monkeypatch, lanes or {"reverse_engineer": overlay})
    return config, mcp_source


def test_reverse_engineer_default_drives_rpc_goal_mode(monkeypatch, tmp_path, workdir):
    fake = _write_fake_omp(tmp_path)
    argv_out = tmp_path / "argv.json"
    config, mcp_source = _goal_lane_config(monkeypatch, tmp_path, workdir)
    config["binary"] = str(fake)
    monkeypatch.setenv("FAKE_OMP_ARGV_OUT", str(argv_out))
    spec = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"mcp": str(mcp_source), "tools_allowlist": ["read"]},
    })
    result = omp.run_omp_lane(
        spec, "Map the binary's string table", str(workdir),
        "provider/model", omp_config=config,
    )
    assert result["success"] is True, result
    argv = json.loads(argv_out.read_text(encoding="utf-8"))
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "rpc"
    assert "--no-ui" in argv and "--auto-approve" in argv
    for forbidden in ("-p", "--print", "--goal", "--no-session", "--profile"):
        assert forbidden not in argv
    overlay_path = Path(argv[argv.index("--config") + 1])
    assert overlay_path.is_file()
    assert "continuationModes" in overlay_path.read_text(encoding="utf-8")
    assert "- rpc" in overlay_path.read_text(encoding="utf-8")
    session_dir = Path(argv[argv.index("--session-dir") + 1])
    assert workdir in session_dir.parents
    assert "test-key" not in json.dumps(argv)
    # Declared MCP is still staged before the spawn.
    assert (workdir / ".omp" / "mcp.json").read_text(encoding="utf-8") == \
        mcp_source.read_text(encoding="utf-8")
    assert result["final_report"] == "final analysis complete"


def test_goal_lane_success_requires_completed_goal(monkeypatch, tmp_path, workdir):
    fake = _write_fake_omp(tmp_path)
    config, mcp_source = _goal_lane_config(monkeypatch, tmp_path, workdir)
    config["binary"] = str(fake)
    spec = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"mcp": str(mcp_source)},
    })
    result = omp.run_omp_lane(
        spec, "Analyze the firmware", str(workdir), "provider/model", omp_config=config,
    )
    # The fake writes its final turn after completing the goal, as the model
    # does; success carries that turn's text.
    assert result["success"] is True
    assert result["final_report"] == "final analysis complete"


@pytest.mark.parametrize("marker,reason", [
    ("BUDGET", "budget-limited"),
    ("REFUSE", "refused"),
])
def test_goal_lane_budget_limited_and_refusal_are_not_success(
    monkeypatch, tmp_path, workdir, marker, reason
):
    fake = _write_fake_omp(tmp_path)
    config, mcp_source = _goal_lane_config(monkeypatch, tmp_path, workdir)
    config["binary"] = str(fake)
    spec = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"mcp": str(mcp_source)},
    })
    result = omp.run_omp_lane(
        spec, f"Analyze the firmware and report {marker}", str(workdir),
        "provider/model", omp_config=config,
    )
    assert result["success"] is False
    assert result["error"]
    if marker == "BUDGET":
        # The wrap-up text from the last completed turn is kept.
        assert result["final_report"] == "final analysis complete"
        assert "budget-limited" in result["error"]


def test_goal_lane_process_exit_before_completion_is_not_success(
    monkeypatch, tmp_path, workdir
):
    fake = _write_fake_omp(tmp_path)
    config, mcp_source = _goal_lane_config(monkeypatch, tmp_path, workdir)
    config["binary"] = str(fake)
    spec = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"mcp": str(mcp_source)},
    })
    result = omp.run_omp_lane(
        spec, "Analyze and then EXIT", str(workdir), "provider/model", omp_config=config,
    )
    assert result["success"] is False
    assert "exited with code 3 before the goal completed" in result["error"]


def test_goal_lane_goes_on_whatever_omp_writes_to_stderr(monkeypatch, tmp_path, workdir):
    config, mcp_source = _goal_lane_config(monkeypatch, tmp_path, workdir)
    config["binary"] = str(_write_fake_omp(tmp_path))
    spec = resolve_lane_spec("reverse_engineer", {"reverse_engineer": {"mcp": str(mcp_source)}})
    result = omp.run_omp_lane(
        spec, "Analyze the NOISY firmware", str(workdir), "provider/model", omp_config=config, timeout_seconds=20,
    )
    assert result["success"] is True, result


def test_explicit_goal_false_and_one_shot_lanes_stay_print_mode(monkeypatch, tmp_path, workdir):
    secrets = tmp_path / "omp.env"
    secrets.write_text("LITELLM_API_KEY=test-key\n", encoding="utf-8")
    config = {"binary": "omp", "secrets_file": str(secrets)}
    invocations = []

    def _completed(argv, **kwargs):
        invocations.append(argv)
        event = {"type": "turn_end", "message": {"content": [{"text": "done"}]}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(event) + "\n", stderr="")

    monkeypatch.setattr(omp.subprocess, "run", _completed)
    re_one_shot = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"soul": "", "goal": False},
    })
    for spec in (re_one_shot, resolve_lane_spec("ui_dev", {"ui_dev": {"soul": ""}}),
                 resolve_lane_spec("backend_dev", {"backend_dev": {"soul": ""}})):
        result = omp.run_omp_lane(
            spec, "Do the thing", str(workdir), "provider/model", omp_config=config,
        )
        assert result["success"] is True
    for argv in invocations:
        # Print mode stays one-shot: -p with JSON events on stdout, never the
        # interactive RPC goal mode, and the task rides as the positional prompt.
        assert argv[1] == "-p"
        assert argv[2:4] == ["--mode", "json"]
        assert "--mode" not in argv[4:]
        assert argv[-1] == "Do the thing"


def test_operator_overlay_omitting_goal_keeps_goal_default():
    default_spec = resolve_lane_spec("reverse_engineer", {})
    partial = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"tools_allowlist": ["read"]},
    })
    explicit_off = resolve_lane_spec("reverse_engineer", {
        "reverse_engineer": {"goal": False},
    })
    assert default_spec["goal"] is True
    assert partial["goal"] is True
    assert explicit_off["goal"] is False
    assert resolve_lane_spec("client_dev", {})["goal"] is False
    assert resolve_lane_spec("backend_dev", {})["goal"] is False


# --- Lanes are always on: no opt-in config exists ------------------------------


def _write_profile_config(body):
    config = get_hermes_home() / "config.yaml"
    if body is None:
        config.unlink(missing_ok=True)
    else:
        config.write_text(body, encoding="utf-8")


@pytest.mark.parametrize("config_body", [
    None,
    "delegation:\n  max_concurrent_children: 3\n",
    "delegation:\n  lanes: {}\n",
    "delegation:\n  lanes: false\n",
], ids=["absent", "delegation-without-lanes", "empty-mapping", "false"])
def test_lane_tools_visible_without_lanes_config(config_body):
    _write_profile_config(config_body)
    definitions = registry.get_definitions(set(LANE_TOOL_NAMES), quiet=True)
    assert {item["function"]["name"] for item in definitions} == set(LANE_TOOL_NAMES)


def test_lane_tools_reach_the_model_surface_with_no_lanes_config():
    _write_profile_config(None)
    from model_tools import get_tool_definitions

    exposed = get_tool_definitions(enabled_toolsets=["delegation"], quiet_mode=True)
    assert set(LANE_TOOL_NAMES) <= {item["function"]["name"] for item in exposed}


# --- Harness reachability: a missing omp falls back, never hides ---------------


def _reachability(monkeypatch, *reachable):
    """One seam for both the fallback probe and the visibility check."""
    monkeypatch.setattr(
        specs, "harness_reachable",
        lambda harness, omp_config=None: harness in reachable,
    )


def test_missing_omp_runs_the_lane_on_claude(monkeypatch, workdir):
    _reachability(monkeypatch, "claude")
    _configure(monkeypatch, {})
    captured = {}

    def _dispatch(args, **kwargs):
        captured.update(args)
        return json.dumps({"success": True, "final_report": "done"})

    monkeypatch.setattr(generic_delegate, "_delegate_agent_handler", _dispatch)
    result = json.loads(registry.dispatch(
        "delegate_client_dev", {"task": "Implement", "workdir": str(workdir)}
    ))
    assert result["success"] is True
    assert result["harness"] == "claude"
    assert captured["backend"] == "claude"


def test_missing_omp_and_claude_runs_the_lane_on_the_subagent(monkeypatch, workdir):
    _reachability(monkeypatch, "subagent")
    _configure(monkeypatch, {})
    captured = {}

    def _subagent(**kwargs):
        captured.update(kwargs)
        return json.dumps({"results": [{"status": "completed", "summary": "done"}]})

    monkeypatch.setattr(generic_delegate, "delegate_agent", _subagent)
    result = json.loads(registry.dispatch(
        "delegate_ui_dev", {"task": "Align the panel", "workdir": str(workdir)},
        parent_agent=object(),
    ))
    assert result["success"] is True
    assert result["harness"] == "subagent"
    assert captured["goal"].startswith("# Task")


def test_reachable_omp_stays_omp(monkeypatch, workdir):
    _reachability(monkeypatch, "omp")
    _configure(monkeypatch, {})

    def _runner(*args):
        return {"success": True, "final_report": "done"}

    monkeypatch.setitem(lane_tool._RUNNERS, "omp", _runner)
    result = json.loads(registry.dispatch(
        "delegate_backend_dev", {"task": "Change the API", "workdir": str(workdir)}
    ))
    assert result["success"] is True
    assert result["harness"] == "omp"


def test_unreachable_pinned_harness_hides_only_that_lane(monkeypatch):
    _reachability(monkeypatch, "omp", "subagent")
    _configure(monkeypatch, {"client_dev": {"harness": "claude", "models": ["p/m"]}})
    definitions = registry.get_definitions(set(LANE_TOOL_NAMES), quiet=True)
    visible = {item["function"]["name"] for item in definitions}
    assert visible == set(LANE_TOOL_NAMES) - {"delegate_client_dev"}


@pytest.mark.parametrize("lane_name,harness", [("client_dev", "claude"), ("backend_dev", "claude")])
def test_existing_harnesses_use_shared_dispatch_and_inject_prompt_material(
    monkeypatch, tmp_path, workdir, lane_name, harness
):
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("Complete skill instructions", encoding="utf-8")
    tools = ["Read", "Bash"]
    _configure(monkeypatch, {lane_name: {
        "harness": harness, "models": ["provider/model"], "soul": "Lane instructions",
        "skills": [str(skill)], "tools_allowlist": tools,
    }})
    captured = {}

    def _dispatch(args, **kwargs):
        captured.update(args)
        captured["_kw"] = kwargs
        # The lane deletes the claude soul temp file once the run returns, so
        # its content must be captured here, at dispatch time.
        if args.get("system_prompt_file"):
            captured["_soul_text"] = Path(args["system_prompt_file"]).read_text(encoding="utf-8")
        return json.dumps({"success": True, "final_report": "done"})

    monkeypatch.setattr(generic_delegate, "_delegate_agent_handler", _dispatch)
    result = json.loads(registry.dispatch(
        f"delegate_{lane_name}", {"task": "Implement", "workdir": str(workdir)}
    ))
    assert result["success"] is True
    assert captured["backend"] == harness
    assert captured["model"] == "provider/model"
    assert "background" not in captured  # not a model-visible arg anymore
    # The lane pins its inline-receipt contract through the trusted kw
    # channel, never through model-visible args.
    assert captured["_kw"]["background"] is False
    assert captured.get("allowed_tools") == (",".join(tools) if tools else None)
    # Soul material is pinned at the harness level via a system prompt
    # file (deleted after the run), not concatenated into the goal.
    soul_path = captured.get("system_prompt_file")
    assert soul_path
    assert "Lane instructions" in captured["_soul_text"]
    assert "Complete skill instructions" in captured["_soul_text"]
    assert "# Task" in captured["goal"]
    assert "Lane instructions" not in captured["goal"]
    assert not Path(soul_path).exists()


def test_subagent_lane_uses_native_dispatch_and_routing_config(monkeypatch, workdir):
    _configure(
        monkeypatch,
        {"reverse_engineer": {"harness": "subagent", "models": ["provider/model"]}},
        provider="openrouter",
    )
    captured = {}
    parent = object()

    def _subagent(**kwargs):
        captured.update(kwargs)
        return json.dumps({"results": [{"status": "completed", "summary": "evidence"}]})

    monkeypatch.setattr(generic_delegate, "delegate_agent", _subagent)
    result = json.loads(registry.dispatch(
        "delegate_reverse_engineer", {"task": "Inspect statically", "workdir": str(workdir)},
        parent_agent=parent,
    ))
    assert result["success"] is True
    assert captured["parent_agent"] is parent
    assert captured["background"] is False
    assert captured["credentials_cfg"]["provider"] == "openrouter"
    assert captured["credentials_cfg"]["model"] == "provider/model"
    assert str(workdir) in captured["context"]


def test_existing_delegate_schema_and_behavior_are_untouched(monkeypatch):
    schema_before = copy.deepcopy(generic_delegate.DELEGATE_TASK_SCHEMA)
    entry = registry.get_entry("delegate_agent")
    called = {}

    def _fake_delegate(**kwargs):
        called.update(kwargs)
        return json.dumps({"results": []})

    monkeypatch.setattr(generic_delegate, "delegate_agent", _fake_delegate)
    result = json.loads(registry.dispatch(
        "delegate_agent", {"tasks": [{"goal": "keep generic behavior"}], "background": False},
        parent_agent=object(),
    ))
    assert result == {"results": []}
    assert called["tasks"] == [{"goal": "keep generic behavior"}]
    assert called["background"] is False
    assert registry.get_entry("delegate_agent") is entry
    assert generic_delegate.DELEGATE_TASK_SCHEMA == schema_before


def test_claude_lane_pins_soul_in_system_prompt_file(monkeypatch, tmp_path, workdir):
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("Skill body text", encoding="utf-8")
    _configure(monkeypatch, {"client_dev": {
        "harness": "claude", "models": ["provider/model"], "soul": "Soul rules here",
        "skills": [str(skill_dir)],
    }})
    captured = {}

    def _dispatch(args, **kwargs):
        captured.update(args)
        # The lane deletes the soul temp file after the run, so capture its
        # content now, at dispatch time.
        if args.get("system_prompt_file"):
            captured["_soul_text"] = Path(args["system_prompt_file"]).read_text(encoding="utf-8")
        return json.dumps({"success": True, "final_report": "ok"})

    monkeypatch.setattr(generic_delegate, "_delegate_agent_handler", _dispatch)
    result = json.loads(registry.dispatch(
        "delegate_client_dev", {"task": "Implement", "workdir": str(workdir)}
    ))
    assert result["success"] is True
    soul_path = captured.get("system_prompt_file")
    assert soul_path
    assert Path(soul_path).suffix == ".md"
    assert Path(soul_path).name.startswith("hermes-claude-soul-")
    assert "Soul rules here" in captured["_soul_text"]
    assert "Skill body text" in captured["_soul_text"]
    assert "# Lane instructions" in captured["_soul_text"]
    assert "# Injected skill:" in captured["_soul_text"]
    assert "# Task" in captured["goal"]
    assert "Soul rules here" not in captured["goal"]
    assert not Path(soul_path).exists()


def test_claude_lane_without_soul_still_sends_ownership_prompt_file(monkeypatch, workdir):
    from tools.delegation_ownership import (
        CODEBASE_OWNERSHIP_GUIDANCE,
        CODEBASE_OWNERSHIP_SENTENCE,
    )

    # An empty custom soul still receives the shared ownership guidance.
    _configure(monkeypatch, {"client_dev": {
        "harness": "claude", "models": ["provider/model"], "soul": "",
    }})
    captured = {}

    def _dispatch(args, **kwargs):
        captured.update(args)
        if args.get("system_prompt_file"):
            captured["_soul_text"] = Path(args["system_prompt_file"]).read_text(encoding="utf-8")
        return json.dumps({"success": True, "final_report": "ok"})

    monkeypatch.setattr(generic_delegate, "_delegate_agent_handler", _dispatch)
    result = json.loads(registry.dispatch(
        "delegate_client_dev", {"task": "Implement", "workdir": str(workdir)}
    ))
    assert result["success"] is True
    soul_path = captured.get("system_prompt_file")
    assert soul_path
    assert captured["_soul_text"].count(CODEBASE_OWNERSHIP_SENTENCE) == 1
    assert captured["_soul_text"].count(CODEBASE_OWNERSHIP_GUIDANCE) == 1
    assert not Path(soul_path).exists()
    assert "# Task" in captured["goal"]


def test_subagent_lane_prepends_soul_to_child_system_prompt(monkeypatch, workdir):
    _configure(
        monkeypatch,
        {"reverse_engineer": {
            "harness": "subagent", "models": ["provider/model"], "soul": "RE soul rules",
        }},
        provider="openrouter",
    )
    parent = MagicMock()
    parent.base_url = ""
    parent.api_key = "x"
    parent.provider = None
    parent.api_mode = None
    parent.model = None
    parent.platform = "cli"
    parent.providers_allowed = None
    parent.providers_ignored = None
    parent.providers_order = None
    parent.provider_sort = None
    parent._session_db = None
    parent._delegate_depth = 0
    parent._oneshot_children_spawned = 0
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = None
    parent.tool_progress_callback = None
    parent.thinking_callback = None
    parent.enabled_toolsets = ["terminal"]

    monkeypatch.setattr(
        generic_delegate, "_resolve_delegation_credentials",
        lambda *a, **k: {
            "provider": None, "base_url": None, "api_key": None,
            "api_mode": None, "model": None,
        },
    )
    monkeypatch.setattr(generic_delegate, "_load_config", lambda: {"max_spawn_depth": 2})

    with patch("run_agent.AIAgent") as MockAgent:
        mock_child = MagicMock()
        mock_child.run_conversation.return_value = {
            "final_response": "done", "completed": True,
            "api_calls": 1, "messages": [],
        }
        mock_child._delegate_saved_tool_names = []
        mock_child._credential_pool = None
        mock_child.session_prompt_tokens = 0
        mock_child.session_completion_tokens = 0
        mock_child.model = "test"
        MockAgent.return_value = mock_child

        result = json.loads(registry.dispatch(
            "delegate_reverse_engineer", {"task": "Inspect statically", "workdir": str(workdir)},
            parent_agent=parent,
        ))

    assert result["success"] is True
    child_prompt = MockAgent.call_args[1]["ephemeral_system_prompt"]
    assert "RE soul rules" in child_prompt
    assert "# Lane instructions" in child_prompt
    assert "You are a focused subagent" in child_prompt
    assert child_prompt.index("RE soul rules") < child_prompt.index("You are a focused subagent")


# --- Reviewer pass -----------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ({"provider": "custom:litellm", "model": "grok-4.6"},
     {"provider": "custom:litellm", "model": "grok-4.6"}),
    ({"provider": "custom:litellm", "model": "grok-4.6", "reasoning_effort": "medium"},
     {"provider": "custom:litellm", "model": "grok-4.6", "reasoning_effort": "medium"}),
    ("custom:litellm:grok-4.6", {"provider": "custom:litellm", "model": "grok-4.6"}),
    ("openrouter:grok-4.6", {"provider": "openrouter", "model": "grok-4.6"}),
    ("grok-4.6", {"provider": "", "model": "grok-4.6"}),
    ("grok-4.6-medium (moa)",
     {"provider": "", "model": "grok-4.6", "reasoning_effort": "medium"}),
    ("gpt-5.2-low", {"provider": "", "model": "gpt-5.2", "reasoning_effort": "low"}),
    ("requesting agent", None),
    ("the requesting agent will review", None),
    ("", None),
    (None, None),
])
def test_parse_reviewer_grammar(raw, expected):
    from tools.delegate_lane_review import _parse_reviewer

    assert _parse_reviewer(raw) == expected


def _review_lane(monkeypatch, workdir, reviewer, reply=None, error=None):
    """Drive one ui_dev lane attempt with a stubbed reviewer LLM call."""
    import agent.auxiliary_client as aux
    import agent.moa_loop as moa
    from tools import delegate_lane_review

    _configure(monkeypatch, {"ui_dev": {"models": ["provider/model"], "reviewer": reviewer}})
    calls = []

    monkeypatch.setitem(lane_tool._RUNNERS, "omp", lambda *args: (
        {"success": True, "final_report": "done: checks pass"}
    ))
    monkeypatch.setattr(moa, "_slot_runtime",
                        lambda slot: {"provider": slot["provider"], "model": slot["model"]})
    monkeypatch.setattr(moa, "_slot_reasoning_config", lambda slot: None)
    monkeypatch.setattr(moa, "_extract_text", lambda response: response)

    def _call_llm(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return reply

    monkeypatch.setattr(aux, "call_llm", _call_llm)
    result = json.loads(registry.dispatch(
        "delegate_ui_dev", {"task": "Align the panel", "workdir": str(workdir)}
    ))
    return result, calls, delegate_lane_review


def test_successful_attempt_with_approved_review(monkeypatch, workdir):
    result, calls, _ = _review_lane(
        monkeypatch, workdir,
        {"provider": "custom:litellm", "model": "grok-4.6"}, reply="APPROVED",
    )
    assert result["success"] is True
    assert result["review"]["status"] == "approved"
    assert "(review: approved)" in result["receipt"]
    assert len(calls) == 1
    assert calls[0]["task"] == "lane_review"
    assert calls[0]["model"] == "grok-4.6"
    assert "Agent report:\ndone: checks pass" in calls[0]["messages"][0]["content"]


def test_blocked_review_fails_the_lane(monkeypatch, workdir):
    result, calls, _ = _review_lane(
        monkeypatch, workdir,
        {"provider": "custom:litellm", "model": "grok-4.6"},
        reply="BLOCKED: no evidence the layout was verified",
    )
    assert result["success"] is False
    assert "reviewer blocked" in result["error"]
    assert "no evidence" in result["error"]
    assert result["review_blocked"] is True
    assert result["review"]["status"] == "blocked"
    assert "(review: blocked)" in result["receipt"]
    assert "reviewer blocked" in result["verdict"]
    assert result["receipt_data"]["review_detail"] == "BLOCKED: no evidence the layout was verified"


def test_prose_reviewer_is_skipped_without_an_llm_call(monkeypatch, workdir):
    result, calls, _ = _review_lane(monkeypatch, workdir, "requesting agent")
    assert result["success"] is True
    assert result["review"]["status"] == "skipped"
    assert calls == []


def test_reviewer_transport_error_never_fails_the_lane(monkeypatch, workdir):
    result, calls, _ = _review_lane(
        monkeypatch, workdir,
        {"provider": "custom:litellm", "model": "grok-4.6"},
        error=RuntimeError("provider unreachable"),
    )
    assert result["success"] is True
    assert result["review"]["status"] == "failed"
    assert "provider unreachable" in result["review"]["detail"]
    assert "(review: failed)" in result["receipt"]
    assert "provider unreachable" in result["receipt_data"]["review_detail"]


def test_failed_attempt_is_not_reviewed(monkeypatch, workdir):
    from tools import delegate_lane_review

    _configure(monkeypatch, {"ui_dev": {"models": ["provider/model"]}})
    monkeypatch.setitem(
        lane_tool._RUNNERS, "omp",
        lambda *args: {"success": False, "error": "migration contract test failed"},
    )
    invoked = []
    monkeypatch.setattr(
        delegate_lane_review, "apply_review",
        lambda *args, **kwargs: invoked.append(args) or args[2],
    )
    result = json.loads(registry.dispatch(
        "delegate_ui_dev", {"task": "Change the API", "workdir": str(workdir)}
    ))
    assert result["success"] is False
    assert invoked == []
    assert "review" not in result["backend_result"]


# Routing hint: delegate_agent's schema points lane-shaped work at the lane
# tools, but only when a lane tool is actually present in the session.

_LANE_ROUTING_SENTENCE = (
    " For UI, client-logic, backend, or reverse-engineering work, prefer the dedicated "
    "delegate_ui_dev / delegate_client_dev / delegate_backend_dev / delegate_reverse_engineer "
    "lane tools; use delegate_agent only for parallel fan-out of non-lane work or tasks that "
    "match no lane."
)


def _agent_def(description="Delegate a task."):
    return {"type": "function", "function": {"name": "delegate_agent", "description": description}}


def test_delegate_agent_routing_hint_with_lanes_present():
    from model_tools import _apply_dynamic_schemas

    defs = [_agent_def()] + [
        {"type": "function", "function": {"name": n, "description": "lane."}}
        for n in LANE_TOOL_NAMES
    ]
    out = _apply_dynamic_schemas(defs)
    agent = next(d for d in out if d["function"]["name"] == "delegate_agent")
    assert agent["function"]["description"].endswith(_LANE_ROUTING_SENTENCE)


def test_delegate_agent_routing_hint_silent_without_lanes():
    from model_tools import _apply_dynamic_schemas

    out = _apply_dynamic_schemas([_agent_def()])
    assert out[0]["function"]["description"] == "Delegate a task."


def test_lane_tool_descriptions_carry_routing_clause():
    for lane_name in LANE_NAMES:
        description = lane_tool._DESCRIPTIONS[lane_name]
        assert "Preferred over delegate_agent(backend=...) for this work class." in description
        assert "LiteLLM gateway" in description
        assert "reviewer verdict" in description
    # And the registered schemas render those descriptions.
    assert "Preferred over delegate_agent(backend=...)" in lane_tool._schema("ui_dev")["description"]


def test_tool_definitions_route_delegation_to_lanes():
    from model_tools import get_tool_definitions

    exposed = get_tool_definitions(
        enabled_toolsets=["delegation"], quiet_mode=True,
    )
    agent = next(d for d in exposed if d["function"]["name"] == "delegate_agent")
    assert "delegate_ui_dev" in agent["function"]["description"]


# --- Progress description (user-facing phrase; never part of the task) -------


@pytest.mark.parametrize("lane_name", LANE_NAMES)
def test_lane_schema_has_optional_progress_description(lane_name):
    properties = lane_tool._schema(lane_name)["parameters"]["properties"]
    assert "description" in properties
    assert properties["description"]["type"] == "string"
    assert "description" not in lane_tool._schema(lane_name)["parameters"]["required"]
    assert "Shown to the user as progress" in properties["description"]["description"]


def test_handler_ignores_progress_description_in_prompt(monkeypatch, workdir):
    _configure(monkeypatch, {"backend_dev": {"models": ["provider/m"]}})
    captured = {}

    def _attempt(spec, task, directory, model, timeout, context):
        captured["prompt"] = task
        return {"success": True, "final_report": "done"}

    monkeypatch.setitem(lane_tool._RUNNERS, "omp", _attempt)
    result = json.loads(registry.dispatch(
        "delegate_backend_dev",
        {
            "task": "Change the API",
            "workdir": str(workdir),
            "description": "implementing the retry gate",
        },
    ))
    assert result["success"] is True
    assert "Change the API" in captured["prompt"]
    assert "retry gate" not in captured["prompt"]
    assert "description" not in captured["prompt"]


# --- OMP session resume (same session, turns already on disk) -----------------


_MAX_OMP_SPAWNS = 3


@pytest.mark.parametrize(
    "error,returncode,session_exists,expected",
    [
        ("Connection closed", 1, False, True),
        ("Timeout on reading data from socket", 1, False, True),
        ("", 0, True, True),
        (None, 0, True, True),
        ("OMP returned no final assistant text", 0, True, True),
        (None, None, True, True),
        ("task failed", None, True, True),
        ("429 all deployments are in cooldown", 1, True, False),
        ("in cooldown", 1, True, False),
        ("connection refused", 1, True, False),
        ("401 invalid api key", 1, True, False),
        ("invalid api key", 1, True, False),
        ("", 0, False, False),
        (None, None, False, False),
        ("task failed", 1, True, False),
    ],
)
def test_recoverable_lane_failure_classifies_interruptions_not_quota(
    error, returncode, session_exists, expected
):
    assert omp.recoverable_lane_failure(error, returncode, session_exists) is expected


def _lane_secrets(tmp_path):
    secrets = tmp_path / "omp.env"
    secrets.write_text("LITELLM_API_KEY=test-key\n", encoding="utf-8")
    soul = tmp_path / "soul.md"
    soul.write_text("Preserve spacing.\n", encoding="utf-8")
    spec = resolve_lane_spec("ui_dev", {"ui_dev": {
        "soul": str(soul), "mcp": None, "tools_allowlist": ["read", "grep"],
    }})
    return spec, {"binary": sys.executable, "secrets_file": str(secrets)}


def _plant_omp_log(pid, body, *, date):
    directory = omp.omp_log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"omp.{date}.{pid}.log"
    path.write_text(body if str(body).endswith("\n") else str(body) + "\n", encoding="utf-8")
    return path


def _turn_end(text):
    return json.dumps({
        "type": "turn_end", "message": {"content": [{"text": text}]},
    }) + "\n"


def _completed(argv, code, stdout="", stderr="", pid=None):
    proc = subprocess.CompletedProcess(argv, 0 if code is None else code, stdout=stdout, stderr=stderr)
    proc.returncode = code
    if pid is not None:
        proc.pid = pid
    return proc


_NO_TEXT = {"type": "turn_end", "message": {"role": "assistant", "stopReason": "stop", "content": []}}


def _done(text):
    return {"type": "turn_end", "message": {
        "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}],
    }}


def _print_mode_omp(monkeypatch, tmp_path, *runs):
    """Install a print-mode omp whose Nth launch plays the Nth run; the last run repeats.

    A run is ``{"events": [...], "code": 0}``. Like the real CLI, the fake
    refuses ``--restore`` outside a terminal, starts one transcript per new
    session and extends the transcript it resumes. ``"session": False`` dies
    before writing a transcript; ``"subagent": True`` also leaves a newer
    subagent transcript where omp nests them. Returns the lane spec, its omp
    config, and a reader for the argv of every launch.
    """
    script = tmp_path / "omp-print"
    launches = tmp_path / "launches.jsonl"
    script.write_text(f"#!{sys.executable}\nRUNS = {runs!r}\nLAUNCHES = {str(launches)!r}\n" + """
import json, os, pathlib, sys

argv = sys.argv[1:]
with open(LAUNCHES, "a+", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
    log.seek(0)
    count = len(log.readlines())
if "--restore" in argv:
    print("Error: --restore requires an interactive terminal (not --print or --mode).", file=sys.stderr)
    sys.exit(2)
run = RUNS[min(count, len(RUNS)) - 1]
if run.get("session", True):
    if "--resume" in argv:
        transcript = pathlib.Path(argv[argv.index("--resume") + 1])
    else:
        transcript = pathlib.Path(argv[argv.index("--session-dir") + 1], f"session-{count}.jsonl")
    with transcript.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"prompt": argv[-1]}) + "\\n")
    if run.get("subagent"):
        child = transcript.with_suffix("") / "Scout.jsonl"
        child.parent.mkdir()
        child.write_text("{}\\n", encoding="utf-8")
        newer = transcript.stat().st_mtime + 60
        os.utime(child, (newer, newer))
for event in run["events"]:
    print(json.dumps(event))
sys.exit(run["code"])
""", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    spec, config = _lane_secrets(tmp_path)
    config["binary"] = str(script)
    return spec, config, lambda: [
        json.loads(line) for line in launches.read_text(encoding="utf-8").splitlines()
    ]


def _assert_one_session(result, argvs):
    """Every launch worked in one transcript, and the task was handed over once."""
    (transcript,) = Path(result["session_dir"]).glob("*.jsonl")
    prompts = [json.loads(line)["prompt"] for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert len(prompts) == len(argvs)
    assert prompts[0] == "Align the panel"
    assert all(prompt and "Align the panel" not in prompt for prompt in prompts[1:])


def test_omp_lane_resumes_its_own_session_in_print_mode(monkeypatch, tmp_path, workdir):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path,
        {"events": [_NO_TEXT], "code": 0, "subagent": True},
        {"events": [_done("panel aligned")], "code": 0},
    )
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert result["success"] is True, result
    assert result["final_report"] == "panel aligned"
    assert len(launches()) == 2
    _assert_one_session(result, launches())


def test_omp_lane_never_resumes_an_earlier_runs_session(monkeypatch, tmp_path, workdir):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path,
        {"events": [_done("first task done")], "code": 0},
        {"events": [_NO_TEXT], "code": 0, "session": False},
    )
    for task in ("First task", "Second task"):
        result = omp.run_omp_lane(spec, task, str(workdir), "provider/model", omp_config=config)
    assert result["success"] is False
    assert len(launches()) == 2


# The router is back 18-30 seconds after a restart drops its connections.
_ROUTER_RETURN_SECONDS = 30

_DROPPED = (
    "ECONNRESET: The socket connection was closed unexpectedly. For more information, "
    "pass `verbose: true` in the second argument to fetch()"
)
_REFUSED = (
    "Couldn't connect to 192.168.30.21:4000 (connection refused). "
    "Check that the server is running and reachable."
)
_COOLDOWN = (
    '429 {"type":"error","error":{"type":"rate_limit_error","message":"No deployments available '
    'for selected model. All deployments for selected model are in cooldown."}}'
)


def _failed(text, **status):
    """A failed model request: print mode reports it on the assistant message only."""
    message = {
        "role": "assistant", "provider": "litellm", "model": "backend_dev",
        "stopReason": "error", "errorMessage": text, "content": [], **status,
    }
    return [
        {"type": "turn_end", "message": message, "toolResults": []},
        {"type": "agent_end", "messages": [message], "isTerminal": True, "yielded": True},
    ]


def _retried(text):
    """The same failure when omp retries the request itself instead of exiting."""
    return [_failed(text)[0], {
        "type": "auto_retry_start", "attempt": 1, "maxAttempts": 10, "delayMs": 500, "errorMessage": text,
    }]


class _Clock:
    """Stands in for the runner's ``time`` module: sleeping only moves it forward."""

    def __init__(self):
        self.now = 1000.0
        self.slept = 0.0

    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, seconds):
        self.now += seconds
        self.slept += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(omp, "time", fake)
    return fake


@pytest.mark.parametrize("interrupted", [
    [_failed(_DROPPED)],
    [_failed(_DROPPED), _failed(_REFUSED)],
    [_retried(_DROPPED) + _failed(_REFUSED)],
], ids=["dropped", "dropped-then-refused", "dropped-then-refused-in-one-launch"])
def test_omp_lane_resumes_the_session_once_a_lost_router_is_back(
    monkeypatch, tmp_path, workdir, clock, interrupted,
):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path,
        *({"events": events, "code": 1} for events in interrupted),
        {"events": [_done("panel aligned")], "code": 0},
    )
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert result["success"] is True, result
    assert result["final_report"] == "panel aligned"
    assert len(launches()) == len(interrupted) + 1
    _assert_one_session(result, launches())
    assert clock.slept >= _ROUTER_RETURN_SECONDS * len(interrupted)


def test_omp_lane_reports_the_drop_when_restores_run_out(monkeypatch, tmp_path, workdir, clock):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path, {"events": _failed(_DROPPED), "code": 1},
    )
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert result["success"] is False
    assert result["error"] == _DROPPED
    assert result["quota"] is False
    assert len(launches()) == _MAX_OMP_SPAWNS
    _assert_one_session(result, launches())


@pytest.mark.parametrize("events", [
    _failed(_REFUSED),
    _retried(_REFUSED) + _failed(_REFUSED),
    _retried(_DROPPED) + _failed("401 invalid api key", errorStatus=401),
], ids=["refused", "refused-throughout", "auth-after-a-drop"])
def test_omp_lane_reports_failures_a_resume_cannot_fix(monkeypatch, tmp_path, workdir, clock, events):
    spec, config, launches = _print_mode_omp(monkeypatch, tmp_path, {"events": events, "code": 1})
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert result["success"] is False
    assert result["error"] == events[-1]["messages"][0]["errorMessage"]
    assert result["quota"] is False
    assert len(launches()) == 1
    assert clock.slept == 0


def test_omp_quota_error_on_the_assistant_message_advances_the_model_chain(
    monkeypatch, tmp_path, workdir, clock,
):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path,
        {"events": _failed(_COOLDOWN, errorStatus=429), "code": 1},
        {"events": [_done("UI updated")], "code": 0},
    )
    _configure(monkeypatch, {"ui_dev": {
        "models": ["provider/limited", "provider/winner"], "soul": spec["soul"], "mcp": None,
    }}, omp_config=config)
    result = json.loads(registry.dispatch(
        "delegate_ui_dev", {"task": "Align the panel", "workdir": str(workdir)},
    ))
    assert result["success"] is True, result
    assert result["model"] == "provider/winner"
    assert result["attempts"][0]["quota"] is True
    assert result["attempts"][0]["error"] == _COOLDOWN
    assert [argv[argv.index("--model") + 1] for argv in launches()] == ["provider/limited", "provider/winner"]
    assert clock.slept == 0


@pytest.mark.parametrize("error", [_DROPPED, _COOLDOWN], ids=["dropped", "cooldown"])
def test_omp_lane_succeeds_when_omp_recovered_by_itself(monkeypatch, tmp_path, workdir, clock, error):
    spec, config, launches = _print_mode_omp(monkeypatch, tmp_path, {
        "events": [
            *_retried(error), _done("panel aligned"),
            {"type": "auto_retry_end", "success": True, "attempt": 1},
        ],
        "code": 0,
    })
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert result["success"] is True, result
    assert result["error"] is None
    assert result["quota"] is False
    assert len(launches()) == 1


def test_omp_lane_timeout_covers_the_wait_and_every_resume(monkeypatch, tmp_path, workdir, clock):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path, {"events": _failed(_DROPPED), "code": 1},
    )
    real_run = subprocess.run
    windows = []

    def _run(argv, **kwargs):
        if argv[0] == config["binary"]:
            windows.append((clock.now, kwargs["timeout"]))
            clock.now += 200
        return real_run(argv, **kwargs)

    monkeypatch.setattr(omp.subprocess, "run", _run)
    started = clock.now
    result = omp.run_omp_lane(
        spec, "Align the panel", str(workdir), "provider/model", omp_config=config, timeout_seconds=420,
    )
    assert result["error"] == _DROPPED
    assert len(windows) == 2, "a third launch would start after the deadline"
    assert windows[0] == (started, 420)
    assert all(timeout > 0 and at + timeout <= started + 420 for at, timeout in windows)


def test_omp_lane_does_not_wait_past_its_timeout(monkeypatch, tmp_path, workdir, clock):
    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path, {"events": _failed(_DROPPED), "code": 1},
    )
    result = omp.run_omp_lane(
        spec, "Align the panel", str(workdir), "provider/model", omp_config=config, timeout_seconds=20,
    )
    assert result["error"] == _DROPPED
    assert len(launches()) == 1
    assert clock.slept == 0


def test_omp_lane_cancelled_while_waiting_does_not_resume(monkeypatch, tmp_path, workdir, clock):
    from tools.interrupt import set_interrupt

    spec, config, launches = _print_mode_omp(
        monkeypatch, tmp_path, {"events": _failed(_DROPPED), "code": 1},
    )
    sleep = clock.sleep

    def _cancelled_during(seconds):
        sleep(seconds)
        set_interrupt(True)

    clock.sleep = _cancelled_during
    try:
        result = omp.run_omp_lane(
            spec, "Align the panel", str(workdir), "provider/model", omp_config=config,
        )
    finally:
        set_interrupt(False)
    assert result["success"] is False
    assert result["error"] == _DROPPED
    assert len(launches()) == 1
    assert 0 < clock.slept < _ROUTER_RETURN_SECONDS


def test_omp_lane_writes_live_session_before_spawn_on_success_and_failure(monkeypatch, tmp_path, workdir):
    spec, config = _lane_secrets(tmp_path)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    seen = {}

    def _run(argv, **kwargs):
        live = json.loads((workdir / ".hermes-lane" / "live.json").read_text(encoding="utf-8"))
        seen["live"] = live
        seen["argv"] = list(argv)
        assert Path(live["session_dir"]).is_absolute()
        assert live["session_dir"] == str((workdir / ".hermes-lane" / "provider" / "model").resolve())
        return _completed(argv, 0, stdout=_turn_end("layout aligned"))

    monkeypatch.setattr(omp.subprocess, "run", _run)
    success = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert success["success"] is True
    assert success["session_dir"] == seen["live"]["session_dir"]
    assert seen["live"]["model"] == "provider/model"
    assert "--no-session" not in seen["argv"]
    assert seen["argv"][seen["argv"].index("--session-dir") + 1] == success["session_dir"]

    def _fail(argv, **kwargs):
        return _completed(argv, 1, stderr="connection refused")

    monkeypatch.setattr(omp.subprocess, "run", _fail)
    failure = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert failure["success"] is False
    assert failure["session_dir"] == success["session_dir"]
    assert failure["quota"] is False


def test_omp_lane_restores_session_when_log_reports_connection_closed(monkeypatch, tmp_path, workdir, clock):
    spec, config = _lane_secrets(tmp_path)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    pid = 424242101
    decoy_pid = 424242102
    planted = []
    calls = []

    def _run(argv, **kwargs):
        if not argv or argv[0] != config["binary"]:
            # Ancillary probes (e.g. the tailscale viewer-URL lookup) share the
            # patched subprocess.run; they are not lane invocations.
            return _completed(argv, 0)
        calls.append(list(argv))
        live = json.loads((workdir / ".hermes-lane" / "live.json").read_text(encoding="utf-8"))
        session_dir = Path(live["session_dir"])
        (session_dir / "session.jsonl").write_text('{"type":"turn"}\n', encoding="utf-8")
        if len(calls) == 1:
            planted.append(_plant_omp_log(
                pid, '{"pid": %s, "errorMessage": "Connection closed"}\n' % pid, date="1999-03-07",
            ))
            planted.append(_plant_omp_log(
                decoy_pid, '{"pid": %s, "errorMessage": "429 in cooldown"}\n' % decoy_pid, date="2042-12-31",
            ))
            return _completed(argv, 0, pid=pid)
        return _completed(argv, 0, stdout=_turn_end("resumed from disk"))

    monkeypatch.setattr(omp.subprocess, "run", _run)
    try:
        result = omp.run_omp_lane(
            spec, "Align the panel", str(workdir), "provider/model", omp_config=config,
        )
    finally:
        for path in planted:
            path.unlink(missing_ok=True)
    assert result["success"] is True
    assert result["final_report"] == "resumed from disk"
    assert result["session_dir"] == str((workdir / ".hermes-lane" / "provider" / "model").resolve())
    assert len(calls) == 2
    assert "--resume" not in calls[0]
    assert calls[0][-1] == "Align the panel"
    restore = calls[1]
    assert restore[restore.index("--resume") + 1] == str(Path(result["session_dir"]) / "session.jsonl")
    assert "Align the panel" not in restore
    assert "--append-system-prompt" in restore and "--tools" in restore
    assert all("test-key" not in argument for argv in calls for argument in argv)


def test_omp_cooldown_log_does_not_restore_and_still_advances_model_chain(monkeypatch, tmp_path, workdir):
    spec, config = _lane_secrets(tmp_path)
    _configure(
        monkeypatch,
        {"ui_dev": {
            "models": ["provider/limited", "provider/winner"],
            "soul": spec["soul"], "mcp": None, "tools_allowlist": ["read", "grep"],
        }},
        omp_config=config,
    )
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    pid = 424242201
    decoy_pid = 424242202
    planted = []
    calls = []

    def _run(argv, **kwargs):
        if not argv or argv[0] != config["binary"]:
            # Ancillary probes (e.g. the tailscale viewer-URL lookup) share the
            # patched subprocess.run; they are not lane invocations.
            return _completed(argv, 0)
        calls.append(list(argv))
        model = argv[argv.index("--model") + 1]
        if not model.endswith("limited"):
            return _completed(argv, 0, stdout=_turn_end("UI updated"))
        session_dir = (workdir / ".hermes-lane" / "provider" / "limited").resolve()
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "session.jsonl").write_text("{}\n", encoding="utf-8")
        if len(calls) == 1:
            planted.append(_plant_omp_log(
                pid, '{"pid": %s, "errorMessage": "429 all deployments are in cooldown"}\n' % pid,
                date="2001-01-09",
            ))
            decoy = _plant_omp_log(
                decoy_pid, '{"pid": %s, "errorMessage": "Connection closed"}\n' % decoy_pid,
                date="2041-08-08",
            )
            os.utime(decoy, (decoy.stat().st_atime, decoy.stat().st_mtime + 50))
            planted.append(decoy)
        return _completed(argv, 0, pid=pid)

    monkeypatch.setattr(omp.subprocess, "run", _run)
    try:
        result = json.loads(registry.dispatch(
            "delegate_ui_dev", {"task": "Align the panel", "workdir": str(workdir)},
        ))
    finally:
        for path in planted:
            path.unlink(missing_ok=True)
    limited = [argv for argv in calls if "provider/limited" in argv]
    assert len(limited) == 1
    assert "--resume" not in limited[0]
    assert result["success"] is True
    assert result["model"] == "provider/winner"
    assert result["attempts"][0]["quota"] is True


def test_omp_lane_caps_restores_at_two(monkeypatch, tmp_path, workdir, clock):
    spec, config = _lane_secrets(tmp_path)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    calls = []

    def _run(argv, **kwargs):
        calls.append(list(argv))
        live = json.loads((workdir / ".hermes-lane" / "live.json").read_text(encoding="utf-8"))
        Path(live["session_dir"]).joinpath("session.jsonl").write_text("{}\n", encoding="utf-8")
        if len(calls) > _MAX_OMP_SPAWNS:
            return _completed(argv, 1, stderr="connection refused")
        return _completed(argv, None, stderr="Connection closed")

    monkeypatch.setattr(omp.subprocess, "run", _run)
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert len(calls) == _MAX_OMP_SPAWNS
    assert result["success"] is False
    assert "Connection closed" in result["error"]
    assert "--resume" not in calls[0]
    assert calls[0][-1] == "Align the panel"
    for argv in calls[1:]:
        assert "--resume" in argv
        assert "Align the panel" not in argv
    assert result["session_dir"] == str((workdir / ".hermes-lane" / "provider" / "model").resolve())


@pytest.mark.parametrize("stderr,code", [
    ("connection refused", 1),
    ("401 invalid api key", 1),
])
def test_omp_lane_does_not_restore_terminal_failures(monkeypatch, tmp_path, workdir, stderr, code):
    spec, config = _lane_secrets(tmp_path)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    calls = []

    def _run(argv, **kwargs):
        calls.append(list(argv))
        live = json.loads((workdir / ".hermes-lane" / "live.json").read_text(encoding="utf-8"))
        Path(live["session_dir"]).joinpath("session.jsonl").write_text("{}\n", encoding="utf-8")
        return _completed(argv, code, stderr=stderr)

    monkeypatch.setattr(omp.subprocess, "run", _run)
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert len(calls) == 1
    assert result["success"] is False
    assert result["quota"] is False
    assert "--resume" not in calls[0]


def test_omp_lane_does_not_restore_empty_result_without_a_session(monkeypatch, tmp_path, workdir):
    spec, config = _lane_secrets(tmp_path)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    calls = []

    def _run(argv, **kwargs):
        calls.append(list(argv))
        return _completed(argv, 0)

    monkeypatch.setattr(omp.subprocess, "run", _run)
    result = omp.run_omp_lane(spec, "Align the panel", str(workdir), "provider/model", omp_config=config)
    assert len(calls) == 1
    assert result["success"] is False
    assert result["quota"] is False
    assert "session_dir" in result
