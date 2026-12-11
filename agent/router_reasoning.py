"""Router-owned reasoning resolution for custom-provider routes.

A LiteLLM-style model group (e.g. the ``hermes`` alias) owns both routing and
reasoning effort: the proxy decides the effort per served model, and a
client-supplied ``reasoning`` directive would at best be ignored and at worst
fight the router's routing decision. A route opts in via
``router_reasoning: true`` on a per-model entry or on the whole provider
entry; on an opted-in route the client sends only the routing alias (no
``reasoning`` key at all) and the UI shows the effort the router reports back
on the response, not the configured client-side value.

Scope is Responses-only: chat-completions providers keep the existing
client-effort contract.
"""

from __future__ import annotations

from typing import Any, List, Optional

from agent.claude_code_plan_identity import _coerce_plan_identity_flag, _entry_matches_provider


def resolve_router_reasoning(
    *,
    provider: str,
    model: str,
    base_url: str,
    api_mode: str,
    custom_providers: Optional[List[Any]],
) -> bool:
    """True when config marks this route's reasoning effort as router-owned."""
    if (api_mode or "") != "codex_responses" or not (model or "").strip() or not (base_url or "").strip():
        return False
    from hermes_cli.config_providers import _entries_for_route, _route_model_cfg

    for entry in _entries_for_route(base_url, custom_providers, None):
        if not isinstance(entry, dict) or not _entry_matches_provider(entry, provider):
            continue
        # Per-model flag wins over the entry-level flag so one model can opt
        # out of an entry-wide router route (or vice versa).
        model_cfg = _route_model_cfg(entry, model)
        if model_cfg is not None and "router_reasoning" in model_cfg:
            return _coerce_plan_identity_flag(model_cfg.get("router_reasoning"))
        if "router_reasoning" in entry:
            return _coerce_plan_identity_flag(entry.get("router_reasoning"))
    return False


def apply_router_reasoning_flag(agent: Any, custom_providers: Optional[List[Any]] = None) -> None:
    """Resolve and stamp ``agent._router_reasoning`` for the agent's current route."""
    agent._router_reasoning = resolve_router_reasoning(
        provider=str(getattr(agent, "provider", "") or ""),
        model=str(getattr(agent, "model", "") or ""),
        base_url=str(getattr(agent, "base_url", "") or ""),
        api_mode=str(getattr(agent, "api_mode", "") or ""),
        custom_providers=custom_providers,
    )
