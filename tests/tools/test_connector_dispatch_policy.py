"""Disabled connectors stay unreachable through a stale schema (batch dispatch removed in #659)."""

import json


def test_disabled_connections_cannot_be_called_through_a_stale_schema(monkeypatch):
    from tools.connectors import managed
    from tools.connectors.gateway import config
    from tools.registry import registry

    monkeypatch.setattr(config, "connectors_available", lambda: False)
    monkeypatch.setattr(managed, "_default_client",
                        lambda: (_ for _ in ()).throw(AssertionError("disabled connector attempted I/O")))
    result = json.loads(registry.dispatch("manage_connections", {"action": "connect", "connectors": ["gmail"]}))
    assert "not available" in result["error"]
