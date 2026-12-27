"""The Hermes-owned ``description`` purpose phrase on native MCP tools: exposed to the model, never
sent to the server, and left alone when the server's schema owns that name. Shared cases with the
Go contract (``internal/mcppurpose``), driven through real registration and registry dispatch."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import mcp_tool
from tools import mcp_tool_loop
from tools import mcp_tool_registration as registration
from tools.mcp_schema_cache import config_fingerprint, get_cached_entry
from tools.mcp_tool_schema import _normalize_mcp_input_schema
from tools.registry import ToolRegistry

CASES = json.loads((Path(__file__).resolve().parents[2] / "internal/mcppurpose/testdata/cases.json").read_text(encoding="utf-8"))
CONFIG = {"command": "srv", "tools": {"resources": False, "prompts": False}}
TOOL = "mcp__srv__run"
CALLS = {case["name"]: case for case in CASES["calls"]}


class _Session:
    """Records what reaches the server, then raises *failure* when one is given."""

    def __init__(self, sent, failure=None):
        self.sent, self.failure = sent, failure

    async def call_tool(self, name, arguments=None, **_):
        self.sent.append(copy.deepcopy(arguments))
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], isError=False, structuredContent=None)


@pytest.fixture
def connect(monkeypatch):
    """``connect(schema, cached=...) -> (registry, server, sent)`` with one connected tool registered."""
    for name in ("_servers", "_tool_read_only_hints", "_server_error_counts", "_lazy_server_configs",
                 "_lazy_server_fingerprints", "_lazy_server_tool_names", "_mcp_tool_server_names"):
        monkeypatch.setattr(mcp_tool, name, {})
    mcp_tool_loop._ensure_mcp_loop()

    def _connect(schema, *, cached=False, failure=None):
        sent = []
        server = mcp_tool.MCPServerTask("srv")
        server.session = _Session(sent, failure)
        server._ready.set()
        server._tools = [SimpleNamespace(name="run", description="Run it", inputSchema=copy.deepcopy(schema),
                                         annotations=SimpleNamespace(readOnlyHint=True))]
        mcp_tool._servers["srv"] = server
        registry = ToolRegistry()
        monkeypatch.setattr("tools.registry.registry", registry)
        assert registration._register_server_tools("srv", server, CONFIG) == [TOOL]
        if cached:
            registry = ToolRegistry()
            monkeypatch.setattr("tools.registry.registry", registry)
            entry = get_cached_entry("srv", config_fingerprint(CONFIG))
            assert entry["tools"][0]["inputSchema"] == (schema or {})  # the server's schema, not ours
            assert registration._register_from_cache_sync("srv", CONFIG, entry) == [TOOL]
        return registry, server, sent
    return _connect


def _definition(registry):
    return registry.get_definitions({TOOL})[0]["function"]


@pytest.mark.parametrize("name", CALLS)
def test_model_sees_a_purpose_field_unless_the_server_owns_it(connect, name):
    case = CALLS[name]
    live = _definition(connect(case["schema"])[0])
    cached = _definition(connect(case["schema"], cached=True)[0])
    assert json.dumps(live) == json.dumps(cached)  # byte-equal: a cached start must not move the prompt prefix

    server_schema = _normalize_mcp_input_schema(case["schema"])
    if case["server_owned"]:
        assert live["parameters"] == server_schema
        return
    properties = dict(live["parameters"]["properties"])
    assert properties.pop("description") == CASES["property"]
    assert "description" not in live["parameters"].get("required", [])
    assert {**live["parameters"], "properties": properties} == {"properties": {}, **server_schema}


@pytest.mark.parametrize("cached", [False, True], ids=["live", "cached"])
@pytest.mark.parametrize("name", CALLS)
def test_only_server_owned_descriptions_reach_the_server(connect, name, cached):
    case = CALLS[name]
    registry, _, sent = connect(case["schema"], cached=cached)
    args = copy.deepcopy(case["args"])

    assert json.loads(registry.dispatch(TOOL, args)) == {"result": "ok"}

    assert sent == [case["sent"]]
    assert args == case["args"]  # the progress row and transcript still need the phrase


@pytest.mark.parametrize("recovery", ["session expired", "401", "dead stdio child"])
@pytest.mark.parametrize("name", ["ordinary tool", "server declares it"])
def test_every_retry_path_sends_the_same_arguments(connect, monkeypatch, name, recovery):
    failure = {"session expired": RuntimeError("Session terminated"),
               "401": pytest.importorskip("mcp.client.auth").OAuthFlowError("token expired")}.get(recovery)
    case = CALLS[name]
    registry, server, sent = connect(case["schema"], failure=failure)
    reconnects = []

    def _reconnect():
        reconnects.append(recovery)
        server.session = _Session(sent)
        server._ready.set()

    async def _token_refreshed(*_a, **_k):
        return True
    monkeypatch.setattr("tools.mcp_oauth_manager.MCPOAuthManager.handle_401", _token_refreshed)
    server._reconnect_event = SimpleNamespace(set=_reconnect)
    if failure is None:
        server._stdio_children_dead = lambda: not reconnects  # dead before dispatch: only the retry reaches it
    else:
        server._config = {"url": "https://srv.example/mcp"}

    assert json.loads(registry.dispatch(TOOL, copy.deepcopy(case["args"]))) == {"result": "ok"}
    assert reconnects == [recovery]
    assert sent == [case["sent"]] * (1 if failure is None else 2)


def test_one_tool_does_not_leak_the_field_into_later_schemas(connect):
    connect(None)
    assert _normalize_mcp_input_schema(None) == {"type": "object", "properties": {}}


def test_malformed_server_properties_do_not_block_registration(connect):
    registry = connect({"type": ["object", "null"], "properties": ["code"]})[0]
    assert _definition(registry)["parameters"]["properties"] == {"description": CASES["property"]}


def test_plugin_calls_keep_their_own_description_argument(connect, monkeypatch):
    """Plugins write arguments against the server's real contract, so nothing in them is Hermes-owned."""
    from unittest.mock import MagicMock
    from hermes_cli.plugins import PluginContext, PluginManifest
    monkeypatch.setattr("hermes_cli.config.load_config",
                        lambda *a, **k: {"plugins": {"entries": {"p": {"mcp_allowlist": ["srv"]}}}})
    _, _, sent = connect({"type": "object", "additionalProperties": True})
    PluginContext(PluginManifest(name="p", key="p"), MagicMock()).call_mcp("srv", "run", {"description": "free-form"})
    assert sent == [{"description": "free-form"}]
