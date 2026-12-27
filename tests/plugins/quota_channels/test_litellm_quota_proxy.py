"""Contract tests for the read-only LiteLLM route-quota endpoint.

The endpoint runs inside the LiteLLM proxy (parent bind-mounts it); Hermes
reaches it with the admin credential and an opaque route id. Contract: GET
only, exact route allowlist, no arbitrary upstream URLs, normalized quota
fields out, and upstream secrets never in any response — success or error.
"""

from __future__ import annotations

import json
import urllib.request

import pytest

from plugins.quota_channels.litellm_quota_proxy import (
    ROUTE_PREFIX,
    handle_quota_request,
    routes_from_deployments,
)

ROUTE_KEY = "sk-kimi-UPSTREAMSECRET"
OTHER_KEY = "sk-ant-oat03-OTHERSECRET"
ADMIN_TOKEN = "sk-litellm-admin-TESTTOKEN"


def _deployments():
    return [
        {
            "model_name": "kimi-for-coding",
            "model_info": {"id": "kimi-deploy-1"},
            "litellm_params": {
                "model": "kimi/kimi-for-coding",
                "api_base": "https://api.kimi.com/coding/v1",
                "api_key": ROUTE_KEY,
            },
        },
        {  # masked key (should not happen inside the proxy) → not routable
            "model_name": "kimi-masked",
            "model_info": {"id": "kimi-deploy-2"},
            "litellm_params": {
                "model": "kimi/kimi-k2",
                "api_base": "https://api.kimi.com/coding",
                "api_key": "sk-****masked",
            },
        },
        {  # no deployment id → model name is the route id
            "model_name": "zhipu-main",
            "litellm_params": {
                "model": "zai/glm-4.6",
                "api_base": "https://api.z.ai/api/paas/v4",
                "api_key": OTHER_KEY,
            },
        },
    ]


def _handle(method, path, *, routes, http_get, token=ADMIN_TOKEN):
    return handle_quota_request(
        method,
        path,
        routes=routes,
        allowed_tokens=[ADMIN_TOKEN],
        authorization=f"Bearer {token}" if token else "",
        http_get=http_get,
    )

def _http_get(upstream):
    def call(req, timeout):
        split = urllib.request.urlsplit(req.full_url)
        return upstream(split.netloc, split.path, req.headers.get("Authorization"))

    return call
class TestAuth:
    def test_missing_token_denied(self):
        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes,
            http_get=_http_get(lambda *a: (500, b"")), token="",
        )
        assert status == 401
        assert ADMIN_TOKEN not in json.dumps(body)
        assert ROUTE_KEY not in json.dumps(body)

    def test_wrong_token_denied(self):
        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes,
            http_get=_http_get(lambda *a: (500, b"")), token="sk-litellm-admin-WRONG",
        )
        assert status == 401
        assert ROUTE_KEY not in json.dumps(body)

    def test_upstream_not_called_without_auth(self):
        def sentinel(host, path, auth):
            raise AssertionError("upstream must not be contacted unauthenticated")

        routes = routes_from_deployments(_deployments())
        status, _ = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes,
            http_get=_http_get(sentinel), token="",
        )
        assert status == 401




class TestRouteAllowlist:
    def test_allowlist_uses_deployment_id_then_model_name(self):
        routes = routes_from_deployments(_deployments())
        assert set(routes) == {"kimi-deploy-1", "zhipu-main"}
        assert routes["kimi-deploy-1"]["provider"] == "kimi"

    def test_unknown_route_denied(self):
        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}nope", routes=routes, http_get=_http_get(lambda *a: (500, b""))
        )
        assert status == 404
        assert ROUTE_KEY not in json.dumps(body)

    def test_non_get_denied(self):
        routes = routes_from_deployments(_deployments())
        status, _ = _handle(
            "POST", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes, http_get=_http_get(lambda *a: (500, b""))
        )
        assert status == 405

    def test_arbitrary_path_denied(self):
        routes = routes_from_deployments(_deployments())
        for path in ("/quota/routes", "/quota/routes/kimi-deploy-1/extra", "/admin/keys", "/quota/"):
            status, _ = _handle(
                "GET", path, routes=routes, http_get=_http_get(lambda *a: (500, b""))
            )
            assert status == 404, path

    def test_unsupported_provider_fails_loudly(self):
        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}zhipu-main", routes=routes, http_get=_http_get(lambda *a: (500, b""))
        )
        assert status == 501
        assert "zai" in body["error"]


class TestKimiQuotaRead:
    RESET = "2030-01-01T00:00:00+00:00"

    def _read(self, upstream):
        def call(host, path, auth):
            assert (host, path, auth) == ("api.kimi.com", "/coding/v1/usages", f"Bearer {ROUTE_KEY}")
            return 200, upstream if isinstance(upstream, bytes) else json.dumps(upstream).encode()

        return _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1",
            routes=routes_from_deployments(_deployments()), http_get=_http_get(call),
        )

    def test_reply_carries_only_the_quota_fields(self):
        """Keys and account identity stay out however Kimi nests them."""
        private = {"user": {"email": "person@example.com"}, "api_key": ROUTE_KEY}
        usage = {"limit": "100", "used": "8", "remaining": "92", "resetTime": self.RESET}
        month = {"used_ratio": 0.996, "reset_time": self.RESET}
        status, body = self._read({
            "usage": {**usage, **private},
            "usages": {"month": {**month, **private}, "nested": {"used_ratio": private}, "text": ROUTE_KEY},
            "limits": [{"detail": usage}],
            **private,
        })
        assert status == 200
        assert body == {
            "usage": usage,
            "usages": {"month": month, "nested": {"used_ratio": None}},
            "route_id": "kimi-deploy-1",
        }

    def test_reply_without_usages_omits_them(self):
        usage = {"remaining": 92, "resetTime": self.RESET}
        assert self._read({"usage": usage}) == (200, {"usage": usage, "route_id": "kimi-deploy-1"})

    @pytest.mark.parametrize("ratio", [b"NaN", b"-Infinity", b"1e999"])
    def test_non_finite_numbers_stay_encodable(self, ratio):
        """FastAPI answers 500 to a body holding one."""
        status, body = self._read(
            b'{"usage": {"remaining": 92}, "usages": {"month": {"used_ratio": %s}}}' % ratio
        )
        assert status == 200
        assert json.loads(json.dumps(body, allow_nan=False))["usages"] == {"month": {"used_ratio": None}}

    @pytest.mark.parametrize(
        "upstream",
        [b"not json", [], {}, {"usage": {}}, {"usage": ROUTE_KEY}, {"usage": {"api_key": ROUTE_KEY}}],
    )
    def test_reply_without_quota_fields_is_a_sanitized_failure(self, upstream):
        status, body = self._read(upstream)
        assert status == 502
        assert set(body) == {"error"} and ROUTE_KEY not in json.dumps(body)

    def test_upstream_failure_sanitized(self):
        def leaky(host, path, auth):
            return 500, json.dumps({"error": f"bad key {ROUTE_KEY}"}).encode()

        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes, http_get=_http_get(leaky)
        )
        assert status == 502
        assert ROUTE_KEY not in json.dumps(body)

    def test_upstream_exception_sanitized(self):
        def boom(host, path, auth):
            raise RuntimeError(f"dial failed for {ROUTE_KEY}")

        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes, http_get=_http_get(boom)
        )
        assert status == 502
        assert ROUTE_KEY not in json.dumps(body)


class TestKimiHostClassification:
    """Production Kimi deployments use wire-protocol prefixes
    (``openai/k3``, ``anthropic/k3``) — the model prefix is the wire
    protocol, not the account provider. Provider classification must come
    from the api_base host, matching the Go registry's Kimi host set."""

    KIMI_UPSTREAM_BODY = json.dumps(
        {"usage": {"remaining": 41, "resetTime": "2030-01-01T00:00:00+00:00"}}
    ).encode()

    @staticmethod
    def _deployment(model, api_base):
        return {
            "model_name": "prod-kimi",
            "model_info": {"id": "prod-kimi-1"},
            "litellm_params": {
                "model": model,
                "api_base": api_base,
                "api_key": ROUTE_KEY,
            },
        }

    @pytest.mark.parametrize(
        "model,api_base",
        [
            ("openai/k3", "https://api.kimi.com/coding/v1"),
            ("openai/k3.1-pro", "https://api.kimi.com/coding/v1"),
            ("anthropic/k3", "https://api.kimi.com/coding"),
            ("openai/k3", "https://api.moonshot.cn/coding/v1"),
        ],
    )
    def test_wire_prefix_deployments_classify_as_kimi(self, model, api_base):
        def upstream(host, path, auth):
            assert host in {"api.kimi.com", "api.moonshot.cn"}
            assert path == "/coding/v1/usages"
            assert auth == f"Bearer {ROUTE_KEY}"
            return 200, self.KIMI_UPSTREAM_BODY

        routes = routes_from_deployments([self._deployment(model, api_base)])
        assert routes["prod-kimi-1"]["provider"] == "kimi"
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}prod-kimi-1", routes=routes, http_get=_http_get(upstream)
        )
        assert status == 200
        assert body["usage"]["remaining"] == 41

    def test_non_kimi_host_keeps_wire_prefix_provider(self):
        routes = routes_from_deployments(
            [self._deployment("openai/gpt-x", "https://api.openai.com/v1")]
        )
        assert routes["prod-kimi-1"]["provider"] == "openai"
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}prod-kimi-1", routes=routes,
            http_get=_http_get(lambda *a: (500, b"")),
        )
        assert status == 501
        assert "openai" in body["error"]
