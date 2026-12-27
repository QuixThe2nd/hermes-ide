"""Lifecycle tests for the LiteLLM custom-callback quota hook."""

from __future__ import annotations

import json
import sys
import types

import pytest

from plugins.quota_channels import litellm_quota_proxy as proxy

MASTER_KEY = "sk-litellm-master-TESTKEY"
KIMI_KEY = "sk-kimi-UPSTREAMSECRET"
KIMI_KEY_TWO = "sk-kimi-SECONDSECRET"
ALL_SECRETS = (MASTER_KEY, KIMI_KEY, KIMI_KEY_TWO)

class FakeApp:
    """FastAPI-app stand-in: records include_router; owns its routes."""

    def __init__(self):
        self.included = []
        self.routes = {("GET", "/health"): "ok"}  # pre-existing proxy routes

    def include_router(self, router):
        self.included.append(router)


class FakeRouter:
    def __init__(self, routes, tokens, http_get):
        self.routes, self.tokens, self.http_get = routes, tokens, http_get


def _router_factory(routes, *, allowed_tokens, http_get=None):
    return FakeRouter(routes, allowed_tokens, http_get)


@pytest.fixture
def proxy_server(monkeypatch):
    """Fake litellm.proxy.proxy_server: app reachable, llm_router absent."""
    server = types.SimpleNamespace(app=FakeApp(), llm_router=None)
    pkg = types.ModuleType("litellm.proxy")
    pkg.proxy_server = server
    monkeypatch.setitem(sys.modules, "litellm", types.ModuleType("litellm"))
    monkeypatch.setitem(sys.modules, "litellm.proxy", pkg)
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", server)
    return server

def _deployment(route_id, model, key):
    params = {"model": model, "api_key": key, "api_base": "https://api.kimi.com/coding/v1"}
    return {"model_name": model, "litellm_params": params, "model_info": {"id": route_id}}


def _usage_payload():
    return json.dumps({"usage": {"remaining": 92, "resetTime": "2099-01-01T00:00:00Z"}}).encode()


def _deploy(server, *deployments):
    server.llm_router = types.SimpleNamespace(model_list=list(deployments))


def _mount(server, environ, **kwargs):
    kwargs.setdefault("router_factory", _router_factory)
    hook = proxy.QuotaChannelsQuotaHook(environ=environ, **kwargs)
    assert hook.mounted
    assert len(server.app.included) == 1
    return hook


def _request(server, method, path, token=""):
    router = server.app.included[0]
    return proxy.handle_quota_request(
        method,
        path,
        routes=router.routes,
        allowed_tokens=router.tokens,
        authorization=token,
        http_get=router.http_get,
    )


class TestMountLifecycle:
    def test_mounts_once_before_llm_router_exists(self, proxy_server):
        hook = _mount(
            proxy_server,
            {"LITELLM_MASTER_KEY": MASTER_KEY},
            http_get=lambda req, timeout: (200, b""),
        )
        # Normal proxy routes are untouched; events never re-register.
        assert proxy_server.app.routes == {("GET", "/health"): "ok"}
        hook.log_success_event()
        hook.log_success_event()
        assert len(proxy_server.app.included) == 1

    def test_event_retry_mounts_when_app_appears_late(self, monkeypatch, proxy_server):
        # Import before proxy_server.app is reachable: no litellm modules.
        for name in ("litellm", "litellm.proxy", "litellm.proxy.proxy_server"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        hook = proxy.QuotaChannelsQuotaHook(
            environ={"LITELLM_MASTER_KEY": MASTER_KEY}, router_factory=_router_factory
        )
        assert not hook.mounted
        # The app appears later; the next callback event mounts it.
        pkg = types.ModuleType("litellm.proxy")
        pkg.proxy_server = proxy_server
        monkeypatch.setitem(sys.modules, "litellm", types.ModuleType("litellm"))
        monkeypatch.setitem(sys.modules, "litellm.proxy", pkg)
        hook.log_success_event()
        assert hook.mounted
        assert len(proxy_server.app.included) == 1


class TestFirstRequestResolution:
    def test_env_ref_credentials_resolved_at_request_time(self, proxy_server):
        environ = {"LITELLM_MASTER_KEY": MASTER_KEY, "KIMI_UPSTREAM_KEY": KIMI_KEY}
        seen = []

        def http_get(req, timeout):
            seen.append(req)
            return 200, _usage_payload()

        _mount(proxy_server, environ, http_get=http_get)
        # The router is populated AFTER the callback import/mount.
        _deploy(proxy_server, _deployment("dep-kimi-1", "kimi/claude-kimi-k3", "os.environ/KIMI_UPSTREAM_KEY"))
        status, body = _request(proxy_server, "GET", "/quota/routes/dep-kimi-1", token=f"Bearer {MASTER_KEY}")
        assert status == 200
        assert body["usage"]["remaining"] == 92 and body["route_id"] == "dep-kimi-1"
        # The upstream call carried the env-resolved secret, never the ref.
        assert seen[0].get_header("Authorization") == f"Bearer {KIMI_KEY}"
        assert proxy_server.app.routes == {("GET", "/health"): "ok"}
        blob = json.dumps(body) + json.dumps([r.full_url for r in seen])
        for secret in ALL_SECRETS:
            assert secret not in blob
class TestCallbackAuth:
    def test_absent_master_key_never_mounts(self, proxy_server):
        hook = proxy.QuotaChannelsQuotaHook(environ={}, router_factory=_router_factory)
        assert not hook.mounted
        assert proxy_server.app.included == []
        assert proxy_server.app.routes == {("GET", "/health"): "ok"}

    def test_wrong_and_missing_tokens_denied(self, proxy_server):
        called = []

        def http_get(req, timeout):
            called.append(req)
            return 200, _usage_payload()

        _mount(proxy_server, {"LITELLM_MASTER_KEY": MASTER_KEY}, http_get=http_get)
        _deploy(proxy_server, _deployment("dep-kimi-1", "kimi/claude-kimi-k3", "os.environ/KIMI_UPSTREAM_KEY"))
        for token in ("", "Bearer sk-nope", MASTER_KEY.lower()):
            status, _ = _request(proxy_server, "GET", "/quota/routes/dep-kimi-1", token=token)
            assert status == 401, token
        assert not called

class TestRouteMap:
    def test_unknown_route_and_non_get_denied(self, proxy_server):
        called = []
        _mount(
            proxy_server,
            {"LITELLM_MASTER_KEY": MASTER_KEY},
            http_get=lambda req, timeout: called.append(req) or (200, _usage_payload()),
        )
        _deploy(proxy_server, _deployment("dep-kimi-1", "kimi/claude-kimi-k3", "os.environ/KIMI_UPSTREAM_KEY"))
        for method, path in (
            ("GET", "/quota/routes/nope"),
            ("GET", "/quota/routes/"),
            ("GET", "/v1/models"),
            ("POST", "/quota/routes/dep-kimi-1"),
        ):
            status, _ = _request(proxy_server, method, path, token=f"Bearer {MASTER_KEY}")
            assert status in (404, 405), (method, path, status)
        assert not called

    def test_late_deployments_become_routable(self, proxy_server):
        environ = {
            "LITELLM_MASTER_KEY": MASTER_KEY,
            "KIMI_UPSTREAM_KEY": KIMI_KEY,
            "KIMI_KEY_TWO": KIMI_KEY_TWO,
        }
        clock = [1000.0]
        _mount(
            proxy_server,
            environ,
            ttl_seconds=30.0,
            now_fn=lambda: clock[0],
            http_get=lambda req, timeout: (200, _usage_payload()),
        )
        _deploy(proxy_server, _deployment("dep-kimi-1", "kimi/claude-kimi-k3", "os.environ/KIMI_UPSTREAM_KEY"))
        status, _ = _request(proxy_server, "GET", "/quota/routes/dep-kimi-1", token=f"Bearer {MASTER_KEY}")
        assert status == 200
        proxy_server.llm_router.model_list.append(
            _deployment("dep-kimi-2", "kimi/k3-twin", "os.environ/KIMI_KEY_TWO")
        )
        # Within the bounded cache window the map is stable...
        status, _ = _request(proxy_server, "GET", "/quota/routes/dep-kimi-2", token=f"Bearer {MASTER_KEY}")
        assert status == 404
        # ...and after it expires the new deployment is routable.
        clock[0] += 31.0
        status, body = _request(proxy_server, "GET", "/quota/routes/dep-kimi-2", token=f"Bearer {MASTER_KEY}")
        assert status == 200 and body["route_id"] == "dep-kimi-2"
