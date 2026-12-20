"""Real-FastAPI wiring tests for the LiteLLM quota proxy module.

``test_litellm_quota_hook.py`` exercises the hook lifecycle with a fake
router factory and never builds a FastAPI app, so a broken ``get_router``
annotation slipped through: with ``from __future__ import annotations``
the ``request: Request`` annotation is the string ``"Request"``, FastAPI
cannot resolve it against module globals (``Request`` is a lazy local
import) and treats ``request`` as a required query parameter — every
call to the mounted endpoint answered 422 in production.

These tests build a real ``fastapi.FastAPI`` app and drive it through
``fastapi.testclient.TestClient``. The host venv has no fastapi (the
module's lazy-import contract), so the file skips there; it runs for
real inside the production LiteLLM image via a plain-python driver that
imports this module with a minimal ``pytest`` stand-in (no pytest in
that image). Keep the test functions fixture-free so both runners can
call them directly.
"""

import json
import sys
import types

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from plugins.quota_channels import litellm_quota_proxy as proxy  # noqa: E402

MASTER_KEY = "sk-litellm-master-TESTKEY"
KIMI_KEY = "sk-kimi-UPSTREAMSECRET"
AUTH = {"Authorization": f"Bearer {MASTER_KEY}"}
USAGE = json.dumps({"usage": {"remaining": 92, "resetTime": "2099-01-01T00:00:00Z"}}).encode()
DEPLOYMENT = {
    "model_name": "claude-kimi-k3",
    "litellm_params": {
        "model": "kimi/claude-kimi-k3",
        "api_key": KIMI_KEY,
        "api_base": "https://api.kimi.com/coding/v1",
    },
    "model_info": {"id": "dep-kimi-1"},
}
ROUTES = {
    "dep-kimi-1": {
        "provider": "kimi",
        "api_key": KIMI_KEY,
        "api_base": "https://api.kimi.com/coding/v1",
    }
}


def _http_get(req, timeout):
    return 200, USAGE


def test_get_router_serves_quota_under_real_fastapi():
    app = fastapi.FastAPI()
    app.include_router(proxy.get_router(ROUTES, allowed_tokens=[MASTER_KEY], http_get=_http_get))
    client = TestClient(app)

    ok = client.get("/quota/routes/dep-kimi-1", headers=AUTH)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["remaining"] == 92
    assert body["route_id"] == "dep-kimi-1"
    assert body["reset_seconds"] > 0

    missing = client.get("/quota/routes/dep-kimi-1")
    assert missing.status_code == 401, missing.text
    wrong = client.get("/quota/routes/dep-kimi-1", headers={"Authorization": "Bearer sk-wrong"})
    assert wrong.status_code == 401, wrong.text
    unknown = client.get("/quota/routes/dep-nope", headers=AUTH)
    assert unknown.status_code == 404, unknown.text
    post = client.post("/quota/routes/dep-kimi-1", headers=AUTH)
    assert post.status_code == 405, post.text


def test_hook_mounts_and_serves_on_real_fastapi():
    server = types.SimpleNamespace(app=fastapi.FastAPI(), llm_router=None)
    pkg = types.ModuleType("litellm.proxy")
    pkg.proxy_server = server
    fakes = {
        "litellm": types.ModuleType("litellm"),
        "litellm.proxy": pkg,
        "litellm.proxy.proxy_server": server,
    }
    saved = {name: sys.modules.get(name) for name in fakes}
    sys.modules.update(fakes)
    try:
        hook = proxy.QuotaChannelsQuotaHook(
            environ={"LITELLM_MASTER_KEY": MASTER_KEY}, http_get=_http_get
        )
        assert hook.mounted
        # Deployments arrive after the callback import/mount, as in the
        # real proxy boot sequence.
        server.llm_router = types.SimpleNamespace(model_list=[DEPLOYMENT])
        resp = TestClient(server.app).get("/quota/routes/dep-kimi-1", headers=AUTH)
        assert resp.status_code == 200, resp.text
        assert resp.json()["remaining"] == 92
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
