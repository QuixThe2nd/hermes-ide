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
    _parse_kimi_usage as proxy_parse,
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
    def _upstream(self, host, path, auth):
        assert host == "api.kimi.com"
        assert path == "/coding/v1/usages"
        assert auth == f"Bearer {ROUTE_KEY}"
        return 200, json.dumps(
            {"usage": {"remaining": 92, "resetTime": "2030-01-01T00:00:00+00:00"}}
        ).encode()

    def test_success_normalized_shape(self):
        routes = routes_from_deployments(_deployments())
        status, body = _handle(
            "GET", f"{ROUTE_PREFIX}kimi-deploy-1", routes=routes, http_get=_http_get(self._upstream)
        )
        assert status == 200
        assert body["remaining"] == 92
        assert body["reset_seconds"] > 0
        assert body["route_id"] == "kimi-deploy-1"
        assert ROUTE_KEY not in json.dumps(body)

    RESET = "2030-01-01T00:00:00Z"
    WINDOW = {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}
    STATED = {"window": WINDOW, "detail": {"resetTime": RESET}}

    def _read(self, payload):
        return _handle(
            "GET",
            f"{ROUTE_PREFIX}kimi-deploy-1",
            routes=routes_from_deployments(_deployments()),
            http_get=_http_get(lambda *_: (200, json.dumps(payload).encode())),
        )

    def test_states_the_upstream_windows_and_nothing_else(self):
        """Units and entries go through uninterpreted; every other upstream
        field, at any depth, stays inside the proxy."""
        private = {"id": "acct-private", "owner": {"id": "acct-private"}}
        other = {
            "window": {"duration": 1, "timeUnit": "TIME_UNIT_MONTH"},
            "detail": {"resetTime": "2030-01-09T00:00:00Z"},
        }
        status, body = self._read({
            **private,
            "usage": {"limit": "100", "used": "8", "resetTime": self.RESET, **private},
            "limits": [
                {"window": {**limit["window"], **private}, "detail": {"used": "1", **limit["detail"], **private}, **private}
                for limit in (self.STATED, other)
            ],
        })
        assert (status, body.pop("remaining"), body.pop("route_id")) == (200, 92, "kimi-deploy-1")
        assert body.pop("reset_seconds") > 0
        assert body == {"kimi_usage": {"usage": {"resetTime": self.RESET}, "limits": [self.STATED, other]}}

    @pytest.mark.parametrize("limits", [
        None, [], {}, 7, "x", {"a": 1}, ["x"], [None], [{"detail": "x"}], [STATED, {"detail": {}}],
        [{"window": WINDOW, "detail": {"resetTime": {"id": "acct-private"}}}],
        # Values the JSON response cannot carry would turn the read into a 500.
        [{"window": {"duration": float("inf")}, "detail": {}}],
        [{"window": {"timeUnit": "\ud800"}, "detail": {}}],
    ])
    def test_malformed_limits_never_fail_the_read(self, limits):
        status, body = self._read({"usage": {"remaining": 92, "resetTime": self.RESET}, "limits": limits})
        assert status == 200
        assert set(body) == {"remaining", "reset_seconds", "route_id"}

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
        assert body["remaining"] == 41
        assert body["reset_seconds"] > 0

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


class TestKimiParserAgreement:
    """The bind-mounted proxy keeps its own copy of the Kimi usage parser so
    it needs nothing from the Hermes tree. Both parsers must agree on every
    payload shape: same (remaining, reset_secs) on success, both raise on
    invalid input."""

    NOW = 1_800_000_000.0

    def _parse_both(self, payload):
        from plugins.quota_channels.core import parse_kimi_usage

        text = json.dumps(payload)
        core_result = parse_kimi_usage(text, now_fn=lambda: self.NOW)
        proxy_result = proxy_parse(text, lambda: self.NOW)
        return core_result, proxy_result

    def test_remaining_shape_agrees(self):
        payload = {"usage": {"remaining": 92, "resetTime": "2030-01-01T00:00:00Z"}}
        core_result, proxy_result = self._parse_both(payload)
        assert core_result == proxy_result

    def test_limit_used_shape_agrees(self):
        payload = {
            "usage": {"limit": 1000, "used": 230, "resetTime": "2030-01-01T00:00:00Z"}
        }
        core_result, proxy_result = self._parse_both(payload)
        assert core_result == proxy_result

    def test_numeric_strings_and_clamp_agree(self):
        payload = {
            "usage": {"limit": "100", "used": "250", "resetTime": "2030-01-01T00:00:00+00:00"}
        }
        core_result, proxy_result = self._parse_both(payload)
        assert core_result == proxy_result

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"usage": {}},
            {"usage": {"remaining": "not-a-number"}},
            {"usage": {"limit": 0, "used": 5, "resetTime": "2030-01-01T00:00:00Z"}},
            {"usage": {"remaining": 50}},
            {"usage": {"remaining": 50, "resetTime": "not-a-date"}},
            {"usage": {"remaining": 50, "resetTime": "2030-01-01T00:00:00"}},  # naive
        ],
    )
    def test_invalid_payloads_both_raise(self, payload):
        from plugins.quota_channels.core import parse_kimi_usage

        text = json.dumps(payload)
        with pytest.raises(Exception):
            parse_kimi_usage(text, now_fn=lambda: self.NOW)
        with pytest.raises(Exception):
            proxy_parse(text, lambda: self.NOW)
