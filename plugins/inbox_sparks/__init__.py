"""Inbox Sparks — end-of-turn prompt to consider starting conversations.

Subscribes to the ``pre_turn_end`` gate (fired by ``agent/conversation_loop.py``
right before a turn finalizes) and, at most once per cooldown window, returns
one continuation directive asking the agent to decide whether anything in the
conversation or its wider context is worth starting a new conversation with
the user about via the ``start_conversation`` tool shipped by the
``hermes_starts`` plugin.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

# Rate limit: the directive fires at most once per window, persisted in a
# 0600 state file so every Hermes process on the host shares one budget.
DEFAULT_COOLDOWN_MINUTES = 240
_STATE_FILENAME = "state.json"

DIRECTIVE = (
    "Before finishing, decide whether anything in this conversation or your "
    "wider context is worth starting a new conversation with the user about "
    "using the start_conversation tool. You may call it zero or more times. "
    "If nothing clears the bar of 'mildly interesting', do nothing."
)


def _state_path() -> Path:
    return get_hermes_home() / "inbox_sparks" / _STATE_FILENAME


def _read_last_directive_at() -> float:
    try:
        with _state_path().open("r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return 0.0
        value = data.get("last_directive_at")
        return float(value) if isinstance(value, (int, float)) else 0.0
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0.0


def _write_last_directive_at(timestamp: float) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump({"last_directive_at": timestamp}, fh, indent=2, sort_keys=True)
        fh.write("\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _cooldown_active(cooldown_minutes: int, now: Optional[float] = None) -> bool:
    if cooldown_minutes <= 0:
        return False
    last = _read_last_directive_at()
    if last <= 0.0:
        return False
    return (now if now is not None else time.time()) - last < cooldown_minutes * 60


def _handle_pre_turn_end(cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Return the one-per-window continuation directive, or ``None``.

    Never raises: the end-of-turn gate must not be able to break the loop.
    The directive is stamped BEFORE it is returned, so a state-write failure
    means no directive this turn (retry next turn) rather than an
    unpersisted directive that could fire every turn.
    """
    try:
        if _cooldown_active(cooldown_minutes):
            return None
        _write_last_directive_at(time.time())
        logger.debug(
            "inbox_sparks directive issued (session=%s)",
            kwargs.get("session_id") or "",
        )
        return {"action": "continue", "message": DIRECTIVE}
    except Exception:
        logger.debug("inbox_sparks pre_turn_end handler failed", exc_info=True)
        return None


def _resolve_cooldown_minutes(ctx: Any = None) -> int:
    """Plugin settings win (``cooldown_minutes``), else the default."""
    get_config = getattr(ctx, "get_config", None) if ctx is not None else None
    raw = ""
    if callable(get_config):
        try:
            raw = str(get_config("cooldown_minutes", "") or "").strip()
        except Exception:
            raw = ""
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_MINUTES


def register(ctx) -> None:
    cooldown_minutes = _resolve_cooldown_minutes(ctx)

    def _on_pre_turn_end(**kwargs: Any) -> Optional[Dict[str, Any]]:
        return _handle_pre_turn_end(cooldown_minutes=cooldown_minutes, **kwargs)

    ctx.register_hook("pre_turn_end", _on_pre_turn_end)

    def _on_gateway_failure(**kwargs: Any) -> None:
        _handle_gateway_failure(**kwargs)

    ctx.register_hook("gateway_failure", _on_gateway_failure)

    ctx.register_hook("gateway_failure_consume", handle_gateway_failure_event)


# ---------------------------------------------------------------------------
# Gateway-failure incident consumer
#
# Subscribes to the core ``gateway_failure`` hook (fired at the adapter fatal
# boundary, ``gateway/run_adapters.py``) and turns a fatal into AT MOST one
# wake prompt in the provisioned inbox. The hook callback is enqueue-only —
# it must never touch the helper, the disk or the network on the fatal path;
# the decision runs later, off the failure path, through the cached
# ``internal/incidentwake`` Go helper which owns normalization, redaction,
# incident identity and the dedup/cooldown verdict.
# ---------------------------------------------------------------------------

from agent.secret_scope import UnscopedSecretError, get_secret  # noqa: E402
from gateway import gobuild  # noqa: E402

MAX_WAKE_ATTEMPTS = 3

_INCIDENT_COOLDOWN_SECONDS = 3600
_JOURNAL_FILENAME = "incidents.jsonl"
_INCIDENT_HELPER_TIMEOUT_SECONDS = 10

_INCIDENT_HELPER = gobuild.HelperBinary(
    module="incidentwake",
    sources=("incidentwake.go", "cmd/incidentwake/main.go"),
    build_target="./cmd/incidentwake",
    cache_dir="incidentwake",
    binary_stem="incidentwake",
    label="incident wake decision helper",
    failure_hint="gateway-failure wakes are skipped until it resolves",
)


def _active_profile_name() -> str:
    try:
        from hermes_cli.profiles import get_active_profile_name
        return str(get_active_profile_name() or "")
    except Exception:
        return ""


def _bounded_text(value: Any, limit: int) -> str:
    """Coerce a hook payload field to a bounded plain string; garbage degrades to ""."""
    if value is None:
        return ""
    try:
        text = str(value)
    except Exception:
        return ""
    return text[:limit]


def _handle_gateway_failure(**kwargs: Any) -> None:
    """``gateway_failure`` hook callback: enqueue the observation and return.

    This runs synchronously inside the adapter fatal handler, so it must be
    total (never raise) and free of any slow work — no helper resolution, no
    route lookup, no I/O. ``queue.put`` on the unbounded completion queue is
    the whole contract; processing happens later in the supervised watcher.
    """
    try:
        if str(kwargs.get("incident_origin") or "") == "inbox_sparks":
            # An incident born from the wake consumption itself never re-enters.
            return
        from tools.process_registry import process_registry
        process_registry.completion_queue.put({
            "type": "gateway_failure",
            "platform": _bounded_text(kwargs.get("platform"), 64),
            "error_code": _bounded_text(kwargs.get("error_code"), 128),
            "error_message": _bounded_text(kwargs.get("error_message"), 500),
            "retryable": bool(kwargs.get("retryable")),
            "enqueued_at": time.time(),
            "attempts": 0,
            "profile": _active_profile_name(),
        })
    except Exception:
        logger.debug("inbox_sparks gateway_failure enqueue failed", exc_info=True)


def _incidents_journal_path() -> Path:
    return get_hermes_home() / "inbox_sparks" / _JOURNAL_FILENAME


def _load_incident_journal() -> List[Dict[str, Any]]:
    """Parse the incident journal; a missing/corrupt file degrades to no history."""
    try:
        raw = _incidents_journal_path().read_text(encoding="utf-8-sig")
    except OSError:
        return []
    entries: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("identity"):
            entries.append({"identity": str(entry["identity"]),
                            "woke_at": int(entry.get("woke_at") or 0)})
    return entries


def _journal_incident_wake(identity: str, woke_at: int) -> bool:
    """Persist one wake. False means the journal is unwritable — the caller
    downgrades the wake to suppress so a broken journal never becomes an
    every-failure wake loop."""
    try:
        path = _incidents_journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"identity": identity, "woke_at": woke_at},
                                sort_keys=True) + "\n")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return True
    except OSError:
        logger.debug("inbox_sparks incident journal write failed", exc_info=True)
        return False


def _vault_extra_secrets() -> List[str]:
    """Exact secret values registered for this profile, handed to the helper so
    credential shapes no regex names are still scrubbed from the wake prompt.

    The live registry is a private agent.redact structure; read it
    defensively so an internal refactor degrades to "no extras", never a crash.
    """
    try:
        from agent import redact as _redact
        from hermes_constants import get_hermes_home
        with _redact._VAULT_REDACTION_LOCK:
            bucket = _redact._VAULT_REDACTION_VALUES.get(str(get_hermes_home()))
            return [str(v) for v in (bucket or ()) if str(v)]
    except Exception:
        return []


def _platform_credential_env_names(platform: str) -> List[str]:
    """Well-known credential env var names for a failing platform: prefixed
    platform secrets plus the provider keys an adapter error might echo."""
    names = [
        "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
        "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY",
    ]
    prefix = "".join(ch if ch.isalnum() else "_" for ch in platform.upper())
    if prefix:
        names.append(f"{prefix}_BOT_TOKEN")
        names.append(f"{prefix}_TOKEN")
        names.append(f"{prefix}_APP_SECRET")
    return names


def _collect_extra_secrets(platform: str) -> List[str]:
    """Scoped, fail-closed credential literals for the helper's exact-match scrub.

    Reads go through the installed secret scope (never bare os.environ): an
    unscoped caller gets nothing rather than borrowing the launch profile's
    values."""
    secrets = list(_vault_extra_secrets())
    for name in _platform_credential_env_names(platform):
        try:
            value = get_secret(name)
        except UnscopedSecretError:
            continue
        except Exception:
            continue
        if value and len(str(value).strip()) >= 4:
            secrets.append(str(value).strip())
    return secrets


def _decide_incident(payload: Dict[str, Any], state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Run one DecideRequest through the cached incidentwake helper binary.

    Returns the raw stdout JSON with an ``ok`` flag: ``ok: True`` plus the
    helper's verdict fields on success; ``ok: False`` plus ``error`` on a
    transient failure (timeout, nonzero exit, unparseable output) so the
    caller can retry; ``None`` when no binary and no toolchain exist at all —
    permanently unevaluable, which the caller treats as consumed.
    """
    binary = _INCIDENT_HELPER.resolve()
    if not binary:
        return None
    request = {
        "platform": _bounded_text(payload.get("platform"), 64),
        "error_code": _bounded_text(payload.get("error_code"), 128),
        "error_message": _bounded_text(payload.get("error_message"), 500),
        "retryable": bool(payload.get("retryable")),
        "cooldown_seconds": int(state.get("cooldown_seconds") or 0),
        "now": int(state.get("now") or 0),
        "journal": state.get("journal") or [],
        "extra_secrets": _collect_extra_secrets(str(payload.get("platform") or "")),
    }
    import subprocess
    try:
        run = subprocess.run(
            [binary], input=json.dumps(request), capture_output=True, text=True,
            timeout=_INCIDENT_HELPER_TIMEOUT_SECONDS,
        )
        if run.returncode != 0:
            return {"ok": False, "error": f"helper exited {run.returncode}"}
        result = json.loads(run.stdout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "helper timed out"}
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": "helper output unreadable"}
    if not isinstance(result, dict):
        return {"ok": False, "error": "helper output not an object"}
    result["ok"] = True
    result.setdefault("error", "")
    return result


def _incident_wake_prompt(
    *, platform: str, error_code: str, redacted_message: str, retryable: bool,
) -> str:
    """The one wake prompt: investigate, and stay silent unless a user-facing
    action is genuinely needed. Carries only bounded, redacted context."""
    recovery = (
        "The gateway marked it retryable and is attempting reconnection in the background."
        if retryable else
        "The gateway marked it non-retryable; automatic reconnection is not expected."
    )
    return (
        f"[System incident notice — not a user message]\n"
        f"The {platform} messaging adapter failed fatally (error code: {error_code}).\n"
        f"Redacted adapter error: {redacted_message}\n"
        f"{recovery}\n"
        f"Investigate the cause using your tools (logs, configuration, recent changes) and, "
        f"when the platform is one you operate, verify whether the adapter has recovered.\n"
        f"Stay silent — do not message the user — unless a user-facing action is genuinely "
        f"needed (for example a credential or configuration fix only the user can make)."
    )


def _plan_gateway_failure_wake(
    event: Dict[str, Any], state: Dict[str, Any],
) -> Dict[str, Any]:
    """Adapt one queued event + journal state into a wake plan via the helper.

    The helper's verdict is authoritative — this function never re-implements
    normalization, redaction, identity or the cooldown math. Outcomes:
    ``wake`` (journal write confirmed), ``suppress``/``drop`` (helper verdict,
    or a wake whose journal write failed — a broken journal never loops),
    ``retry`` (helper errored: transient), ``consumed`` (no helper at all).
    """
    decide = _decide_incident
    if not callable(decide):
        logger.debug("inbox_sparks: incident decision path unavailable; consuming event")
        return {"action": "consumed", "identity": ""}
    decision = decide(event, state)
    if decision is None:
        logger.debug("inbox_sparks: incident helper unavailable; consuming event")
        return {"action": "consumed", "identity": ""}
    if decision.get("ok") is not True:
        return {"action": "retry", "identity": "", "error": str(decision.get("error") or "")}
    action = str(decision.get("action") or "")
    plan: Dict[str, Any] = {
        "action": action,
        "identity": str(decision.get("identity") or ""),
        "reason": str(decision.get("reason") or ""),
        "redacted_message": str(decision.get("redacted_message") or ""),
        "platform": _bounded_text(event.get("platform"), 64),
        "error_code": _bounded_text(event.get("error_code"), 128),
        "retryable": bool(event.get("retryable")),
    }
    if action == "wake":
        plan["prompt"] = _incident_wake_prompt(
            platform=plan["platform"], error_code=plan["error_code"],
            redacted_message=plan["redacted_message"], retryable=plan["retryable"],
        )
        if not state.get("skip_journal_persist"):
            woke_at = int(state.get("now") or 0) or int(time.time())
            if not _journal_incident_wake(plan["identity"], woke_at):
                plan["action"] = "suppress"
                plan["reason"] = "journal unpersistable"
    return plan


def _resolve_inbox_route() -> Optional[Dict[str, str]]:
    """The provisioned inbox for the active profile's scope, or None.

    Read-only and total: a missing plugin, missing state or corrupt state
    collapses to None (the wake has nowhere to go), never an exception."""
    try:
        from plugins import hermes_starts
        inbox = hermes_starts.provisioned_inbox()
    except Exception:
        return None
    if not isinstance(inbox, dict):
        return None
    channel_id = str(inbox.get("channel_id") or "")
    if not channel_id:
        return None
    return {
        "platform": str(inbox.get("platform") or "discord"),
        "guild_id": str(inbox.get("guild_id") or ""),
        "channel_id": channel_id,
    }


def _inbox_session_source(route: Dict[str, str]):
    """The canonical SessionSource for the provisioned inbox — never a
    hand-assembled key; ``build_session_key`` derives it from this."""
    from gateway.session import Platform, SessionSource
    try:
        platform = Platform(str(route.get("platform") or "discord"))
    except ValueError:
        platform = Platform.DISCORD
    scope_id = str(route.get("guild_id") or "") or None
    return SessionSource(
        platform=platform,
        chat_id=str(route.get("channel_id") or ""),
        chat_type="channel",
        scope_id=scope_id,
    )


def _is_self_incident(event: Dict[str, Any], route: Dict[str, str]) -> bool:
    """Whether the incident's session is the very inbox the wake would land in —
    the wake consumer's own failed turn must never mint another wake."""
    try:
        from gateway.session import build_session_key
        return str(event.get("session_key") or "") == build_session_key(
            _inbox_session_source(route)
        )
    except Exception:
        return False


async def _deliver_gateway_failure_wake(
    runner, decision: Dict[str, Any], event: Optional[Dict[str, Any]] = None,
) -> str:
    """Deliver a decided wake through the existing watch-notification injection.

    Returns ``delivered`` / ``retry`` / ``consumed``. Never raises: a missing
    inbox or a self-incident consumes the event; only adapter rejection
    (busy/absent) is retryable. The requeue attempt cap lives in the drain
    (``_drain_gateway_failure_events``) — by the time delivery runs, an
    over-cap event has already gone terminal.
    """
    try:
        route = _resolve_inbox_route()
        if not route:
            logger.debug("inbox_sparks: no provisioned inbox; consuming wake")
            return "consumed"
        if event and _is_self_incident(event, route):
            return "consumed"
        from gateway.session import build_session_key
        source = _inbox_session_source(route)
        evt = {
            "type": "gateway_failure",
            "platform": route["platform"],
            "chat_id": route["channel_id"],
            "chat_type": "channel",
            "scope_id": route.get("guild_id") or None,
            "session_key": build_session_key(source),
            "incident_identity": str(decision.get("identity") or ""),
            "incident_origin": "inbox_sparks",
        }
        prompt = str(decision.get("prompt") or "")
        if not prompt:
            return "consumed"
        # Resolve through the mixin class, never a bound attribute: class-level
        # patches stay authoritative and a fake runner without the method is a
        # clean consume, not an AttributeError.
        from gateway.run_notifications import GatewayNotificationsMixin
        delivered = await GatewayNotificationsMixin._inject_watch_notification(
            runner, prompt, evt,
        )
        return "delivered" if delivered is True else "retry"
    except Exception:
        logger.debug("inbox_sparks wake delivery failed", exc_info=True)
        return "consumed"


async def handle_gateway_failure_event(runner, event: Dict[str, Any]) -> str:
    """Watcher-side handler for one queued ``gateway_failure`` event.

    Plan via the Go helper, deliver through ``_inject_watch_notification``
    (admit_internal_event — queues behind a busy session, never interrupts).
    Returns ``consumed`` / ``delivered`` / ``retry`` for the drain.
    """
    try:
        journal = _load_incident_journal()
    except Exception:
        journal = []
    state = {"journal": journal, "cooldown_seconds": _INCIDENT_COOLDOWN_SECONDS}
    decision = _plan_gateway_failure_wake(event, state)
    action = decision.get("action")
    if action == "wake":
        return await _deliver_gateway_failure_wake(runner, decision, event=event)
    return action if action in ("retry", "delivered", "consumed", "suppress", "drop") else "consumed"
