"""Reasoning floor for auxiliary requests: when a route refuses to switch reasoning OFF, step it UP.

Aux lanes that want speed over thought (title generation: ``max_tokens=64``, JSON body) send the
provider's thinking-off encoding — top-level ``reasoning_effort: "none"`` on the custom profile,
``extra_body.reasoning: {"enabled": false}`` on OpenRouter-shaped relays, ``_reasoning_config`` on the
Anthropic Messages adapters. Some endpoints understand the field but refuse the disable ("Reasoning is
mandatory for this endpoint and cannot be disabled" — the Nous Portal on gpt-6-astra); before this
module every title call there 400'd and the session stayed untitled.

The recovery is a *step up*, not a strip: the same request goes out again at the lowest effort every
reasoning wire accepts (``low``; ``minimal`` is rejected by o-series and Claude), and the (route, model)
pair is memoised so the next disabled-reasoning aux call on it starts at the floor instead of burning
the guaranteed 400 first. Dropping the field would also succeed once, but it says nothing about the
next call and hands the effort choice back to the provider default (often ``medium`` or higher, the
opposite of what a thinking-off caller asked for).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

REASONING_FLOOR_EFFORT = "low"

# (route key, model) pairs that refused a reasoning disable in this process.
_FLOORED_ROUTES: set[tuple[str, str]] = set()

# (route key, model) pairs whose Responses wire cannot encode the nested ``reasoning`` object.
_TOP_LEVEL_ROUTES: set[tuple[str, str]] = set()

_DISABLED_EFFORTS = {"none", "off", "disabled", "false", "0"}


def _route_key(provider: Optional[str], base_url: Optional[str]) -> str:
    """Endpoint host:port when known (a base_url override turns a named provider into ``custom``), else
    the provider name — the same key shape ``auxiliary_structured_output`` uses."""
    return (urlparse(base_url or "").netloc or "").lower() or str(provider or "").strip().lower()


def _is_disabled(reasoning_config: Any) -> bool:
    return isinstance(reasoning_config, dict) and reasoning_config.get("enabled") is False


def floor_reasoning_config(reasoning_config: Any) -> Dict[str, Any]:
    """The caller's disabled ``reasoning_config`` lifted to the floor; anything else returned as-is."""
    if _is_disabled(reasoning_config):
        return {"enabled": True, "effort": REASONING_FLOOR_EFFORT}
    return reasoning_config


def with_reasoning_floor(kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Copy of *kwargs* with every thinking-OFF encoding lifted to ``REASONING_FLOOR_EFFORT``:
    top-level ``reasoning_effort``, ``extra_body.reasoning`` (OpenRouter shape) and the adapter's private
    ``_reasoning_config``. ``None`` when nothing was disabled, so the ladder never re-sends an unchanged
    request."""
    changed = False
    retry = dict(kwargs)
    if str(retry.get("reasoning_effort", "")).strip().lower() in _DISABLED_EFFORTS:
        retry["reasoning_effort"] = REASONING_FLOOR_EFFORT
        changed = True
    if _is_disabled(retry.get("_reasoning_config")):
        retry["_reasoning_config"] = floor_reasoning_config(retry["_reasoning_config"])
        changed = True
    extra_body = retry.get("extra_body")
    if isinstance(extra_body, dict):
        reasoning = extra_body.get("reasoning")
        if _is_disabled(reasoning) or (
            isinstance(reasoning, dict) and str(reasoning.get("effort", "")).strip().lower() in _DISABLED_EFFORTS
        ):
            retry["extra_body"] = {**extra_body, "reasoning": {"enabled": True, "effort": REASONING_FLOOR_EFFORT}}
            changed = True
    return retry if changed else None


def top_level_reasoning_effort(reasoning_config: Any) -> str:
    """The top-level ``reasoning_effort`` that re-encodes *reasoning_config* on a Responses wire: the
    floor when it asks for a disable or carries no usable effort, else its own effort."""
    if _is_disabled(reasoning_config):
        return REASONING_FLOOR_EFFORT
    effort = reasoning_config.get("effort") if isinstance(reasoning_config, dict) else None
    return str(effort or "").strip() or REASONING_FLOOR_EFFORT


def with_top_level_reasoning_floor(kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Copy of *kwargs* whose thinking-off encoding is re-expressed as a top-level
    ``reasoning_effort``: a nested ``extra_body.reasoning`` object (the OpenRouter shape) moves to
    top-level (the floor when it asked for a disable or carried no usable effort), and an
    already-top-level disabled ``reasoning_effort`` is lifted to the floor. ``None`` when nothing is
    disabled, so the ladder never re-sends an unchanged request."""
    extra_body = kwargs.get("extra_body")
    if isinstance(extra_body, dict) and isinstance(extra_body.get("reasoning"), dict):
        reasoning = extra_body["reasoning"]
        retry = dict(kwargs)
        remaining = {k: v for k, v in extra_body.items() if k != "reasoning"}
        if remaining:
            retry["extra_body"] = remaining
        else:
            retry.pop("extra_body", None)
        retry["reasoning_effort"] = top_level_reasoning_effort({
            "enabled": reasoning.get("enabled"),
            "effort": reasoning.get("effort"),
        })
        return retry
    if str(kwargs.get("reasoning_effort", "")).strip().lower() in _DISABLED_EFFORTS:
        retry = dict(kwargs)
        retry["reasoning_effort"] = REASONING_FLOOR_EFFORT
        return retry
    return None


def remember_reasoning_floor(
    provider: Optional[str], base_url: Optional[str], rejected_kwargs: Dict[str, Any], error: BaseException,
) -> None:
    """Record that this route's ``rejected_kwargs["model"]`` refuses to disable reasoning (the ladder
    calls this after the stepped-up retry succeeded)."""
    _FLOORED_ROUTES.add((_route_key(provider, base_url), str(rejected_kwargs.get("model") or "")))


def remember_top_level_reasoning(
    provider: Optional[str], base_url: Optional[str], rejected_kwargs: Dict[str, Any], error: BaseException,
) -> None:
    """Record that this route's Responses wire cannot encode the nested ``reasoning`` object (the ladder
    calls this after the top-level retry succeeded), so later calls go out top-level up front. When the
    rejected request's top-level ``reasoning_effort`` asked for a disable, also record the floor: a
    profile that handles reasoning top-level ignores the ``_TOP_LEVEL_ROUTES`` memo (the projection
    consults it only when the profile does not handle reasoning), while ``_FLOORED_ROUTES`` lifts the
    disabled config before projection, so the next call starts at the floor up front."""
    route = (_route_key(provider, base_url), str(rejected_kwargs.get("model") or ""))
    _TOP_LEVEL_ROUTES.add(route)
    if str(rejected_kwargs.get("reasoning_effort", "")).strip().lower() in _DISABLED_EFFORTS:
        _FLOORED_ROUTES.add(route)


def known_top_level_reasoning(provider: Optional[str], base_url: Optional[str], model: Optional[str]) -> bool:
    """True when this route+model already rejected the nested object and must start top-level."""
    return (_route_key(provider, base_url), str(model or "")) in _TOP_LEVEL_ROUTES


def known_reasoning_floor(
    reasoning_config: Any, provider: Optional[str], base_url: Optional[str], model: Optional[str],
    task: Optional[str] = None,
) -> Any:
    """*reasoning_config* lifted to the floor when this route+model is known to refuse a disable; unchanged
    otherwise. Runs before the profile projection so every wire shape starts at the floor."""
    if not _is_disabled(reasoning_config):
        return reasoning_config
    if (_route_key(provider, base_url), str(model or "")) not in _FLOORED_ROUTES:
        return reasoning_config
    logger.info(
        "Auxiliary %s: %s (%s) cannot disable reasoning; sending effort=%s up front",
        task or "call", _route_key(provider, base_url) or "provider", model or "model", REASONING_FLOOR_EFFORT,
    )
    return floor_reasoning_config(reasoning_config)
