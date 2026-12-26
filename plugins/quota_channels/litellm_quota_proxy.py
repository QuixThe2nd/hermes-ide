"""Read-only per-route quota endpoint for the LiteLLM proxy.

Production LiteLLM omits upstream secrets from Admin ``/model/info``, so the
module runs INSIDE the LiteLLM proxy process — the parent bind-mounts it
onto the local proxy and names :data:`quota_channels_quota_hook` in
LiteLLM's ``litellm_settings.callbacks`` — where the deployment keys
already live. It exposes exactly one route::

    GET /quota/routes/<route_id>  ->  {"remaining": int, "reset_seconds": float,
                                       "kimi_usage": {...}, "route_id": str}

``kimi_usage`` is the upstream's own statement of its windows, for the caller
to name the one being counted down: ``usage.resetTime`` and, per ``limits``
entry, ``window`` (``duration``, ``timeUnit``) and ``detail.resetTime``. No
other upstream field is passed on, and it is left out when the upstream lists
no well-formed limits.

``route_id`` is the LiteLLM deployment id (``model_info.id``) or, when no id
is set, the deployment's model name. The allowlist is derived from the
proxy's own deployment registry — unknown routes, non-GET methods, arbitrary
paths and request-steered upstream URLs are all denied. Callers authenticate
with a LiteLLM admin/master key; the token is compared in memory and never
logged. Upstream secrets never leave this module: they authorize the provider
request in-memory and are never logged, returned, or persisted.

The module is self-contained and imports safely without ``litellm`` or
``fastapi`` installed: the core (:func:`handle_quota_request`) takes injected
routes/tokens/HTTP client, and the FastAPI wiring is lazy. The Kimi quota
request deliberately mirrors the quota_channels core reader
(``plugins/quota_channels/core.py::_kimi_quota_metrics``); a contract test
keeps the two parsers in agreement.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

ROUTE_PREFIX = "/quota/routes/"

_PROVIDER_KIMI = "kimi"

# Upstream quota hosts are a fixed allowlist: the request path is constant
# and only the host is taken from the route's own api_base, so a request can
# never steer the fetch at an arbitrary URL. Mirrors the hosts the Go
# registry treats as the Kimi family.
_KIMI_USAGE_HOSTS = frozenset({"api.kimi.com", "api.moonshot.cn", "api.moonshot.ai"})
_KIMI_USAGE_PATH = "/coding/v1/usages"
_KIMI_DEFAULT_HOST = "api.kimi.com"

HttpGet = Callable[[urllib.request.Request, float], Tuple[int, bytes]]
NowFn = Callable[[], float]


class QuotaProxyError(Exception):
    """Internal failure; the handler maps it to a sanitized 5xx."""


# ---------------------------------------------------------------------------
# Route allowlist (built from the proxy's own deployment registry)
# ---------------------------------------------------------------------------


def routes_from_deployments(
    deployments: List[Mapping[str, Any]],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, str]]:
    """Build the route allowlist from LiteLLM deployment dicts.

    ``deployments`` are /model/info-shaped rows as held by the proxy itself
    (real ``litellm_params.api_key`` values or ``os.environ/VAR`` references,
    not the masked Admin view). Rows without a usable upstream key are not
    routable; masked markers are never mistaken for keys.
    """
    if environ is None:
        environ = os.environ
    routes: Dict[str, Dict[str, str]] = {}
    for row in deployments:
        if not isinstance(row, Mapping):
            continue
        params = row.get("litellm_params")
        if not isinstance(params, Mapping):
            continue
        api_key = str(params.get("api_key") or "").strip()
        if api_key.startswith("os.environ/"):
            api_key = str(environ.get(api_key.split("/", 1)[1].strip()) or "").strip()
        if not api_key or "*" in api_key:
            continue
        route_id = ""
        info = row.get("model_info")
        if isinstance(info, Mapping):
            route_id = str(info.get("id") or "").strip()
        if not route_id:
            route_id = str(row.get("model_name") or "").strip()
        if not route_id:
            continue
        model = str(params.get("model") or "")
        api_base = str(params.get("api_base") or "").strip()
        # The model prefix is the wire protocol (openai/k3, anthropic/k3
        # both talk to Kimi); the account provider comes from the api_base
        # host, mirroring the Go registry's host-based classification.
        # Fall back to the prefix when the host is unknown.
        family = _PROVIDER_KIMI if _api_base_host(api_base) in _KIMI_USAGE_HOSTS else ""
        if not family:
            family = model.split("/", 1)[0].strip().lower()
        routes[route_id] = {
            "provider": family,
            "api_key": api_key,
            "api_base": api_base,
        }
    return routes


# ---------------------------------------------------------------------------
# Provider quota readers (fixed upstream paths, allowlisted hosts)
# ---------------------------------------------------------------------------


def _api_base_host(api_base: str) -> str:
    raw = api_base.strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    return (urllib.request.urlparse(raw).hostname or "").lower()  # type: ignore[attr-defined]


def _kimi_usage_url(api_base: str) -> str:
    host = _api_base_host(api_base) or _KIMI_DEFAULT_HOST
    if host not in _KIMI_USAGE_HOSTS:
        raise QuotaProxyError("route host is not a Kimi quota host")
    return f"https://{host}{_KIMI_USAGE_PATH}"


def _parse_kimi_usage(text: str, now_fn: NowFn) -> Tuple[int, float]:
    """Mirror of quota_channels.core.parse_kimi_usage — kept self-contained
    so the bind-mounted module needs nothing from the Hermes tree."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise QuotaProxyError("kimi: invalid usage payload JSON") from exc
    if not isinstance(payload, dict):
        raise QuotaProxyError("kimi: invalid usage payload JSON")
    usage = payload.get("usage")
    if not usage:
        raise QuotaProxyError("kimi: no usage object in payload")
    if not isinstance(usage, dict):
        raise QuotaProxyError("kimi: invalid usage object in payload")
    if "remaining" in usage:
        try:
            remaining = int(usage["remaining"])
        except (TypeError, ValueError) as exc:
            raise QuotaProxyError("kimi: invalid remaining in usage payload") from exc
    else:
        try:
            limit = float(usage["limit"])
            used = float(usage["used"])
        except (KeyError, TypeError, ValueError) as exc:
            raise QuotaProxyError("kimi: invalid limit/used in usage payload") from exc
        if not (math.isfinite(limit) and math.isfinite(used)) or limit <= 0:
            raise QuotaProxyError("kimi: invalid limit/used in usage payload")
        remaining = min(100, max(0, round((limit - used) / limit * 100)))
    reset_raw = usage.get("resetTime")
    if not isinstance(reset_raw, str):
        raise QuotaProxyError("kimi: invalid resetTime in usage payload")
    try:
        if reset_raw.endswith("Z"):
            reset_raw = reset_raw[:-1] + "+00:00"
        reset_at = datetime.fromisoformat(reset_raw)
    except ValueError as exc:
        raise QuotaProxyError("kimi: invalid resetTime in usage payload") from exc
    if reset_at.tzinfo is None or reset_at.utcoffset() is None:
        raise QuotaProxyError("kimi: invalid resetTime in usage payload")
    now = datetime.fromtimestamp(now_fn(), tz=timezone.utc)
    reset_secs = max(0.0, (reset_at - now).total_seconds())
    return remaining, reset_secs


def _only(source: Any, *keys: str) -> Dict[str, Any]:
    """The named plain values of one upstream object, and nothing else."""
    picked = {key: value for key, value in source.items() if key in keys}
    if any(isinstance(value, (dict, list)) for value in picked.values()):
        raise TypeError("expected plain values")
    return picked


def _kimi_usage_statement(text: str) -> Optional[Dict[str, Any]]:
    """What the Go label reader (``kimiUsage`` in
    ``internal/modelaccounts/quota_window.go``) needs to find the displayed
    window's length. All or nothing: dropping only a malformed entry could make
    an ambiguous list look certain."""
    payload = json.loads(text)
    try:
        statement = {
            "usage": _only(payload["usage"], "resetTime"),
            "limits": [
                {"window": _only(limit["window"], "duration", "timeUnit"), "detail": _only(limit["detail"], "resetTime")}
                for limit in payload["limits"]
            ],
        }
        # The strict encoding JSONResponse applies, where a failure is a 500.
        json.dumps(statement, ensure_ascii=False, allow_nan=False).encode()
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return statement if statement["limits"] else None


def _kimi_quota(route: Mapping[str, str], http_get: HttpGet, now_fn: NowFn) -> Dict[str, Any]:
    req = urllib.request.Request(
        _kimi_usage_url(str(route.get("api_base") or "")),
        headers={
            "Authorization": f"Bearer {route['api_key']}",
            "User-Agent": "hermes-quota-proxy",
        },
    )
    status, raw = http_get(req, 25.0)
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if status != 200:
        # Sanitized: upstream bodies can echo request material.
        raise QuotaProxyError(f"upstream quota read returned HTTP {status}")
    remaining, reset_secs = _parse_kimi_usage(text, now_fn)
    body: Dict[str, Any] = {"remaining": int(remaining), "reset_seconds": float(reset_secs)}
    statement = _kimi_usage_statement(text)
    if statement is not None:
        body["kimi_usage"] = statement
    return body


_QUOTA_READERS = {
    _PROVIDER_KIMI: _kimi_quota,
}


# ---------------------------------------------------------------------------
# Auth (admin/master key only; compared in memory, never logged)
# ---------------------------------------------------------------------------


def _token_allowed(authorization: str, allowed_tokens: Sequence[str]) -> bool:
    token = authorization.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return False
    digest = hashlib.sha256(token.encode()).digest()
    for allowed in allowed_tokens:
        candidate = str(allowed).strip()
        if candidate and hmac.compare_digest(digest, hashlib.sha256(candidate.encode()).digest()):
            return True
    return False


# ---------------------------------------------------------------------------
# Request core
# ---------------------------------------------------------------------------


def handle_quota_request(
    method: str,
    path: str,
    *,
    routes: Mapping[str, Mapping[str, str]],
    allowed_tokens: Sequence[str],
    authorization: str = "",
    http_get: HttpGet,
    now_fn: NowFn = time.time,
) -> Tuple[int, Dict[str, Any]]:
    """Pure request core: (status, body) for one endpoint call.

    Denies everything outside authenticated ``GET /quota/routes/<known
    route>``. Error bodies never contain route configuration, upstream URLs,
    or secrets.
    """
    if not _token_allowed(authorization, allowed_tokens):
        return 401, {"error": "unauthorized"}
    if method.upper() != "GET":
        return 405, {"error": "method not allowed"}
    if not path.startswith(ROUTE_PREFIX):
        return 404, {"error": "unknown endpoint"}
    route_id = path[len(ROUTE_PREFIX):].strip("/")
    if not route_id or "/" in route_id:
        return 404, {"error": "unknown route"}
    route = routes.get(route_id)
    if route is None:
        return 404, {"error": "unknown route"}
    reader = _QUOTA_READERS.get(str(route.get("provider") or ""))
    if reader is None:
        return 501, {"error": f"provider {route.get('provider')!r} has no quota reader"}
    try:
        body = reader(route, http_get, now_fn)
    except QuotaProxyError as exc:
        return 502, {"error": str(exc)}
    except Exception:
        return 502, {"error": "upstream quota read failed"}
    body["route_id"] = route_id
    return 200, body


# ---------------------------------------------------------------------------
# FastAPI wiring (lazy; the core above never needs fastapi installed)
# ---------------------------------------------------------------------------


def _default_http_get(req: urllib.request.Request, timeout: float) -> Tuple[int, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def get_router(
    routes: Mapping[str, Mapping[str, str]],
    *,
    allowed_tokens: Sequence[str],
    http_get: Optional[HttpGet] = None,
):
    """FastAPI wiring for the bind-mounted deployment. ``allowed_tokens``
    are the LiteLLM admin/master keys permitted to read quota (fail closed
    when empty). Lazy import: the rest of this module and its unit tests
    never need fastapi installed."""
    tokens = [str(t) for t in allowed_tokens if str(t).strip()]
    if not tokens:
        raise ValueError("get_router requires at least one allowed token")
    from fastapi import APIRouter, Request  # noqa: PLC0415 — lazy by contract
    from fastapi.responses import JSONResponse  # noqa: PLC0415

    if http_get is None:
        http_get = _default_http_get

    router = APIRouter()

    async def quota_route(route_id: str, request: Request):
        status, body = handle_quota_request(
            "GET",
            f"{ROUTE_PREFIX}{route_id}",
            routes=routes,
            allowed_tokens=tokens,
            authorization=request.headers.get("authorization", ""),
            http_get=http_get,
        )
        return JSONResponse(body, status_code=status)

    # ``from __future__ import annotations`` stores the annotations above as
    # strings, and FastAPI resolves string annotations against the module
    # globals — where the lazy ``Request`` import is absent — so it treats
    # ``request`` as a required query parameter and every call answers 422.
    # Bind the real classes before the route is registered.
    quota_route.__annotations__ = {"route_id": str, "request": Request}
    router.get("/quota/routes/{route_id}")(quota_route)

    return router


# LiteLLM custom-callback integration (litellm_settings.callbacks)

_MASTER_KEY_ENV = "LITELLM_MASTER_KEY"
_ROUTE_CACHE_TTL_SECONDS = 30.0


def _proxy_server_attr(name: str) -> Any:
    """Attribute of the live ``proxy_server`` module; None when unavailable."""
    try:
        from litellm.proxy import proxy_server
        return getattr(proxy_server, name, None)
    except Exception:
        return None


class RefreshingRoutes(Mapping):
    """Route allowlist rebuilt from the live LiteLLM router behind a bounded
    cache, so deployments added after boot become routable."""

    def __init__(self, *, environ=None, ttl_seconds=_ROUTE_CACHE_TTL_SECONDS, now_fn=time.time):
        self._environ = environ
        self._ttl = float(ttl_seconds)
        self._now_fn = now_fn
        self._cache: Optional[Dict[str, Dict[str, str]]] = None
        self._expires_at = 0.0

    def _current(self) -> Dict[str, Dict[str, str]]:
        now = self._now_fn()
        if self._cache is None or now >= self._expires_at:
            model_list = getattr(_proxy_server_attr("llm_router"), "model_list", None)
            self._cache = routes_from_deployments(
                model_list if isinstance(model_list, list) else [], environ=self._environ
            )
            self._expires_at = now + self._ttl
        return self._cache

    def __getitem__(self, key: str) -> Dict[str, str]:
        return self._current()[key]

    def __iter__(self):
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())


try:
    from litellm.integrations.custom_logger import CustomLogger as _CustomLogger
except Exception:  # unit tests run without litellm installed
    _CustomLogger = object


class QuotaChannelsQuotaHook(_CustomLogger):
    """LiteLLM custom callback mounting the read-only quota endpoint.

    Imported before ``proxy_server.llm_router`` is populated, so nothing
    upstream resolves at import: the route allowlist rebuilds per request
    from the live router, and the admin token is the container's
    ``LITELLM_MASTER_KEY`` (no key, no mount — fail closed).
    """

    def __init__(self, *, app=None, environ=None, ttl_seconds=_ROUTE_CACHE_TTL_SECONDS,
                 now_fn: NowFn = time.time, http_get: Optional[HttpGet] = None, router_factory=None):
        self._app = app
        self._environ = environ
        self._ttl = ttl_seconds
        self._now_fn = now_fn
        self._http_get = http_get
        self._router_factory = router_factory or get_router
        self.mounted = False
        self._key_warned = False
        self._ensure_mounted()

    def _ensure_mounted(self) -> None:
        if self.mounted:
            return
        app = self._app if self._app is not None else _proxy_server_attr("app")
        if app is None:
            return
        env = self._environ if self._environ is not None else os.environ
        master_key = str(env.get(_MASTER_KEY_ENV) or "").strip()
        if not master_key:
            if not self._key_warned:  # fail closed, warn once
                self._key_warned = True
                logging.getLogger(__name__).warning(
                    "quota_channels: %s unset; quota endpoint not mounted", _MASTER_KEY_ENV
                )
            return
        routes = RefreshingRoutes(environ=self._environ, ttl_seconds=self._ttl, now_fn=self._now_fn)
        try:
            router = self._router_factory(routes, allowed_tokens=[master_key], http_get=self._http_get)
            app.include_router(router)
        except Exception:  # never break proxy startup; retried on next event
            return
        self._app = app
        self.mounted = True

    # CustomLogger events: retry mounting if the app was unreachable at import.
    def log_success_event(self, *args: Any, **kwargs: Any) -> None:
        self._ensure_mounted()

    async def async_log_success_event(self, *args: Any, **kwargs: Any) -> None:
        self._ensure_mounted()


# Entry point named by ``litellm_settings.callbacks`` in the LiteLLM config.
quota_channels_quota_hook = QuotaChannelsQuotaHook()
