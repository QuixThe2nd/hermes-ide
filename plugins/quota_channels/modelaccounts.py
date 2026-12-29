"""Discovery-driven Providers wall — Python adapter over the Go modelaccounts
bridge (``internal/modelaccounts``).

The Go module owns discovery: it unions native Hermes linking (auth.json
credential_pool, legacy providers.<slug>.tokens, .env keys) with LiteLLM
linking (Admin /model/info) into one stable, de-duplicated account list and
emits reference-style credentials — never secrets. This adapter owns the
side effects: it gathers the bridge inputs (auth.json document, .env values,
/model/info payload, persisted identities/ordinals), resolves each account
to a usable credential AT REQUEST TIME (env references re-validated against
their stored fingerprint), fetches Anthropic profile identities the bridge
asked for, reconciles Discord voice rows (create missing only — rows are
never deleted), refreshes each row's quota name, and persists bindings.

Quota-read liveness feeds back through the bridge in the same tick (the
probe-rerun pattern): a native credential whose read was rejected
(401/403) is reported ``auth_dead``, stops covering its provider (a masked
LiteLLM route may appear), and is superseded once a LiteLLM-served row for
the provider reads ok — it keeps its channel binding and last-good reading
in state but stops rendering, and returns if the replacement ever fails.
Statuses persist as ``modelaccount_status`` so later ticks converge in one
pass.

Bridge unavailable (no Go toolchain, no module, bad verdict) → ``None``
propagates and ``run_tick`` keeps the legacy 4-provider behavior for the
tick. A degraded LiteLLM source (admin /model/info 403/timeout) never
blocks native accounts and never widens the chat key's scope: the admin
credential is a named env reference (``quota_channels.litellm.key_env``),
resolved from HERMES_HOME env files, never a literal secret in config.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

HttpFn = Callable[[urllib.request.Request, float], Tuple[int, bytes]]
NowFn = Callable[[], float]

_BUILD_TIMEOUT_SECONDS = 180
_BRIDGE_TIMEOUT_SECONDS = 30
_MAX_PROBES_PER_TICK = 8
# Bridge re-runs per tick for liveness convergence: auth-dead native → its
# masked LiteLLM route appears → route reads ok → native superseded.
_MAX_LIVENESS_PASSES = 4
_DISCORD_NAME_LIMIT = 100

_binary_lock = threading.Lock()
_binary_cache: Optional[str] = None


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


# ---------------------------------------------------------------------------
# Bridge binary (content-hashed cache, mirroring plugins/hermes_starts/sparks_cron.py)
# ---------------------------------------------------------------------------


def _repo_module_dir() -> Optional[Path]:
    """The ``internal/modelaccounts`` checkout this tree ships, when present."""
    candidate = Path(__file__).resolve().parents[2] / "internal" / "modelaccounts"
    if (candidate / "go.mod").is_file():
        return candidate
    return None


def _cached_binary_path() -> Path:
    """Cache location keyed by a hash of the Go sources (staleness-proof)."""
    module_dir = _repo_module_dir()
    digest = "unavailable"
    if module_dir is not None:
        hasher = hashlib.sha256()
        sources = [p for p in module_dir.rglob("*.go") if not p.name.endswith("_test.go")]
        for path in sorted([*sources, module_dir / "go.mod"]):
            hasher.update(path.relative_to(module_dir).as_posix().encode())
            hasher.update(path.read_bytes())
        digest = hasher.hexdigest()[:16]
    return _hermes_home() / "cache" / "modelaccounts" / f"modelaccounts-{digest}"


def _go_binary() -> Optional[str]:
    """A usable ``cmd/modelaccounts`` binary: cached, or built from the checkout."""
    global _binary_cache
    with _binary_lock:
        if _binary_cache is not None:
            return _binary_cache
        module_dir = _repo_module_dir()
        if module_dir is None:
            return None
        import shutil

        go = shutil.which("go")
        if go is None:
            return None
        dest = _cached_binary_path()
        if dest.is_file() and os.access(dest, os.X_OK):
            _binary_cache = str(dest)
            return _binary_cache
        dest.parent.mkdir(parents=True, exist_ok=True)
        build = subprocess.run(
            [go, "build", "-o", str(dest), "./cmd/modelaccounts"],
            cwd=str(module_dir),
            capture_output=True,
            text=True,
            timeout=_BUILD_TIMEOUT_SECONDS,
        )
        if build.returncode != 0:
            logger.warning("modelaccounts: go build failed: %s", build.stderr.strip()[:300])
            return None
        _binary_cache = str(dest)
        return _binary_cache


def _run_binary(binary: str, inputs: Mapping[str, Any], *args: str) -> Any:
    """One JSON reply from the Go owner, or None when it failed."""
    try:
        proc = subprocess.run(
            [binary, *args],
            input=json.dumps(inputs),
            capture_output=True,
            text=True,
            timeout=_BRIDGE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("modelaccounts: bridge run failed: %s", exc)
        return None
    if proc.returncode != 0:
        logger.warning("modelaccounts: bridge exit %d: %s", proc.returncode, proc.stderr.strip()[:300])
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("modelaccounts: bridge reply is not JSON")
        return None


def _run_bridge(binary: str, inputs: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """One discovery verdict from the Go owner, or None when it failed."""
    verdict = _run_binary(binary, inputs)
    if not isinstance(verdict, dict) or not isinstance(verdict.get("accounts"), list):
        return None
    return verdict


# ---------------------------------------------------------------------------
# Input gathering (auth.json, .env files, LiteLLM /model/info)
# ---------------------------------------------------------------------------


def _load_auth_store(hermes_home: Path) -> Dict[str, Any]:
    path = hermes_home / "auth.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            values[key] = value.strip().strip('"').strip("'")
    return values


def _collect_env(hermes_home: Path) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, List[str]]]:
    """All HERMES_HOME env values, which relative file each came from, and
    any name collisions with DIFFERENT values across files.

    The merge is first-wins (``.env``, then ``secrets/*.env`` sorted), but a
    var name holding different values in different files is recorded in the
    conflicts map (var → files in collection order): silently picking one
    file's secret by sort order resolved the LiteLLM admin key to the wrong
    server once — credentials must resolve unambiguously or not at all.

    The bridge only reads the registry's model-credential variables; the
    full map crosses because Go filters by name and nothing is persisted.
    """
    env: Dict[str, str] = {}
    files: Dict[str, str] = {}
    conflicts: Dict[str, List[str]] = {}
    candidates = [hermes_home / ".env"]
    secrets_dir = hermes_home / "secrets"
    if secrets_dir.is_dir():
        candidates.extend(sorted(secrets_dir.glob("*.env")))
    for path in candidates:
        rel = path.name if path.parent == hermes_home else f"secrets/{path.name}"
        for key, value in _parse_env_file(path).items():
            if key not in env:
                env[key] = value
                files[key] = rel
            elif env[key] != value:
                seen = conflicts.setdefault(key, [files[key]])
                if rel not in seen:
                    seen.append(rel)
    return env, files, conflicts


def _load_raw_config() -> Mapping[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly

        raw = load_config_readonly()
    except Exception:
        return {}
    return raw if isinstance(raw, Mapping) else {}


def _litellm_settings(raw_config: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    """Admin endpoint + env var NAME for the LiteLLM source, or None.

    ``quota_channels.litellm`` wins (``api`` + ``key_env``/``master_key_env``,
    optional ``key_file`` pinning the HERMES_HOME-relative env file read
    with ``key_env``); ``providers.litellm`` (the chat wiring) is the
    fallback. Only env var names cross this boundary — the secret itself
    stays in the env files.
    """
    for section_path in (("quota_channels", "litellm"), ("providers", "litellm")):
        section = raw_config.get(section_path[0])
        if not isinstance(section, Mapping):
            continue
        entry = section.get(section_path[1])
        if not isinstance(entry, Mapping):
            continue
        api = str(entry.get("api") or "").strip()
        key_env = str(entry.get("key_env") or entry.get("master_key_env") or "").strip()
        key_file = str(entry.get("key_file") or "").strip()
        if api:
            return {"api": api.rstrip("/"), "key_env": key_env, "key_file": key_file}
    return None


def _resolve_litellm_key(
    settings: Mapping[str, str],
    hermes_home: Path,
    env: Mapping[str, str],
    conflicts: Mapping[str, Sequence[str]],
) -> Tuple[str, str]:
    """The LiteLLM admin key, or an explicit error — never a guess.

    With ``key_file`` the key comes from exactly that HERMES_HOME-relative
    env file. Without it the merged env is consulted, but a var name that
    holds DIFFERENT values in different files is ambiguous: silently
    picking the sort-first file resolved the admin key to the wrong server
    in production, so the source degrades instead.
    """
    key_env = str(settings.get("key_env") or "").strip()
    key_file = str(settings.get("key_file") or "").strip()
    if key_file:
        if not key_env:
            return "", f"litellm key_file {key_file!r} requires key_env"
        normalized = os.path.normpath(key_file)
        if os.path.isabs(key_file) or normalized == ".." or normalized.startswith(f"..{os.sep}"):
            return "", f"litellm key_file {key_file!r} must stay inside HERMES_HOME"
        key = _parse_env_file(hermes_home / normalized).get(key_env, "").strip()
        if not key:
            return "", f"litellm key_file {key_file!r} does not define {key_env}"
        return key, ""
    if not key_env:
        return "", "litellm admin key env <unset> unreadable"
    if key_env in conflicts:
        files = ", ".join(conflicts[key_env])
        return "", f"ambiguous {key_env} in {files}; set quota_channels.litellm.key_file"
    key = env.get(key_env, "").strip()
    if not key:
        return "", f"litellm admin key env {key_env} unreadable"
    return key, ""


def _fingerprint(secret: str) -> str:
    return "sha256:" + hashlib.sha256(secret.encode()).hexdigest()[:16]


def _fetch_litellm_inputs(
    raw_config: Mapping[str, Any],
    hermes_home: Path,
    env: Mapping[str, str],
    conflicts: Mapping[str, Sequence[str]],
    http_fn: HttpFn,
) -> Dict[str, Any]:
    """The LiteLLM source half of the bridge inputs.

    401/403 from Admin /model-info means the configured key is not allowed
    there — the source is recorded degraded and native accounts still show;
    the key's scope is never widened silently. An ambiguous admin key (the
    same env var name holding different values across env files) degrades
    the source with an explicit error rather than picking one silently.
    """
    settings = _litellm_settings(raw_config)
    if settings is None:
        return {"configured": False}
    caller_fps: List[str] = []
    admin_key, key_error = _resolve_litellm_key(settings, hermes_home, env, conflicts)
    if admin_key:
        caller_fps.append(_fingerprint(admin_key))
    else:
        return {
            "configured": True,
            "status": "degraded",
            "error": key_error,
            "caller_fingerprints": caller_fps,
        }
    req = urllib.request.Request(
        f"{settings['api']}/model/info",
        headers={"Authorization": f"Bearer {admin_key}", "Accept": "application/json"},
    )
    try:
        status, body = http_fn(req, 25.0)
    except Exception as exc:
        return {
            "configured": True,
            "status": "degraded",
            "error": f"model/info: {type(exc).__name__}",
            "caller_fingerprints": caller_fps,
        }
    text = body.decode(errors="replace") if isinstance(body, bytes) else str(body)
    if status != 200:
        return {
            "configured": True,
            "status": "degraded",
            "error": f"model/info: HTTP {status}",
            "caller_fingerprints": caller_fps,
        }
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {
            "configured": True,
            "status": "degraded",
            "error": "model/info: invalid JSON",
            "caller_fingerprints": caller_fps,
        }
    return {
        "configured": True,
        "status": "ok",
        "model_info": payload,
        "caller_fingerprints": caller_fps,
    }


# Env var names the Go registry can consume (mirror of registry.go EnvVars).
# The bridge receives only these — never unrelated secrets or admin keys.
_REGISTRY_ENV_VARS = frozenset({
    "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "KIMI_API_KEY", "MOONSHOT_API_KEY", "ZAI_API_KEY", "OPENAI_API_KEY",
    "XAI_API_KEY", "OPENROUTER_API_KEY", "MINIMAX_API_KEY", "MINIMAX_CN_API_KEY",
    "ALIBABA_CODING_PLAN_API_KEY", "DASHSCOPE_API_KEY", "ACTUAL_API_KEY",
})


def _litellm_admin(
    raw_config: Mapping[str, Any],
    hermes_home: Path,
    env: Mapping[str, str],
    conflicts: Mapping[str, Sequence[str]],
) -> Optional[Tuple[str, str]]:
    """(api, admin key) for request-time LiteLLM calls, or None.

    The key stays adapter-local: it is never forwarded to the Go bridge,
    never persisted, never logged. Ambiguity and key_file follow the same
    resolution as the discovery fetch — an unreadable key is a degraded
    route, never a guessed one.
    """
    settings = _litellm_settings(raw_config)
    if settings is None:
        return None
    key, _ = _resolve_litellm_key(settings, hermes_home, env, conflicts)
    if not key:
        return None
    return settings["api"], key

# ---------------------------------------------------------------------------
# Credential resolution (request-time, reference in -> secret out)
# ---------------------------------------------------------------------------


def _litellm_rows(payload: Any) -> List[Mapping[str, Any]]:
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _litellm_row_secret(params: Mapping[str, Any]) -> str:
    key = str(params.get("api_key") or "").strip()
    if key:
        return key
    headers = params.get("extra_headers")
    if isinstance(headers, Mapping):
        for name, value in headers.items():
            if str(name).lower() != "authorization":
                continue
            token = str(value).strip()
            if token.lower().startswith("bearer "):
                token = token[7:].strip()
            if token:
                return token
    return ""


def _find_litellm_secret(payload: Any, fingerprint: str) -> Optional[str]:
    for row in _litellm_rows(payload):
        params = row.get("litellm_params")
        if not isinstance(params, Mapping):
            continue
        secret = _litellm_row_secret(params)
        if secret and _fingerprint(secret) == fingerprint:
            return secret
    return None


def _find_pool_entry(auth_store: Mapping[str, Any], slug: str, entry_id: str) -> Optional[Mapping[str, Any]]:
    pool = auth_store.get("credential_pool")
    if not isinstance(pool, Mapping):
        return None
    entries = pool.get(slug)
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, Mapping) and str(entry.get("id") or "") == entry_id:
            return entry
    return None


def resolve_credential(
    credential: Mapping[str, Any],
    auth_store: Mapping[str, Any],
    env: Mapping[str, str],
    litellm_payload: Any,
) -> Optional[str]:
    """Reference-style credential -> the usable secret, or None.

    Env references are trusted only when the live value's digest matches the
    fingerprint the bridge recorded (mismatch = unreadable, non-destructive).
    """
    kind = str(credential.get("kind") or "")
    if kind == "inline":
        entry = _find_pool_entry(
            auth_store,
            str(credential.get("provider_slug") or ""),
            str(credential.get("entry_id") or ""),
        )
        if entry is None:
            return None
        for field in ("access_token", "agent_key"):
            token = str(entry.get(field) or "").strip()
            if token:
                return token
        return None
    if kind == "env":
        var = str(credential.get("var") or "")
        value = env.get(var, "").strip()
        if not value:
            return None
        expected = str(credential.get("fingerprint") or "")
        if expected and _fingerprint(value) != expected:
            return None
        return value
    if kind == "store":
        providers = auth_store.get("providers")
        if not isinstance(providers, Mapping):
            return None
        block = providers.get(str(credential.get("store_slug") or ""))
        if not isinstance(block, Mapping):
            return None
        tokens = block.get("tokens")
        if not isinstance(tokens, Mapping):
            return None
        token = str(tokens.get("access_token") or "").strip()
        return token or None
    if kind == "litellm":
        return _find_litellm_secret(
            litellm_payload, str(credential.get("fingerprint") or "")
        )
    return None


# ---------------------------------------------------------------------------
# Anthropic identity probes
# ---------------------------------------------------------------------------


def _run_probes(
    probe_requests: Sequence[Mapping[str, Any]],
    auth_store: Mapping[str, Any],
    env: Mapping[str, str],
    litellm_payload: Any,
    known: Mapping[str, Any],
    http_fn: HttpFn,
) -> Dict[str, Dict[str, str]]:
    """Fetch /api/oauth/profile for every fingerprint the bridge lacks.

    Failures are silent (retried next tick); a profile is never persisted
    beyond the two UUIDs, and neither crosses into logs.
    """
    from plugins.quota_channels.core import ANTHROPIC_PROFILE_URL, http_text

    fetched: Dict[str, Dict[str, str]] = {}
    attempts = 0
    for request in probe_requests:
        if attempts >= _MAX_PROBES_PER_TICK:
            break
        fingerprint = str(request.get("fingerprint") or "")
        if not fingerprint or fingerprint in known or fingerprint in fetched:
            continue
        attempts += 1
        secret = resolve_credential(
            request.get("credential") or {}, auth_store, env, litellm_payload
        )
        if not secret:
            continue
        req = urllib.request.Request(
            ANTHROPIC_PROFILE_URL,
            headers={
                "Authorization": f"Bearer {secret}",
                "anthropic-beta": "oauth-2025-04-20",
                "anthropic-version": "2023-06-01",
                "User-Agent": "claude-cli/2.0.0 (external, cli)",
            },
        )
        try:
            status, text = http_text(req, http_fn=http_fn)
        except Exception:
            continue
        if status != 200:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        account = payload.get("account") if isinstance(payload, Mapping) else None
        uuid = str((account or {}).get("uuid") or "").strip()
        if not uuid:
            continue
        org = payload.get("organization") if isinstance(payload, Mapping) else None
        fetched[fingerprint] = {
            "account_uuid": uuid,
            "organization_uuid": str((org or {}).get("uuid") or "").strip(),
        }
    return fetched


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


def _state_path() -> Path:
    from plugins.quota_channels.core import state_path

    return state_path()


def save_modelaccount_state(
    channels: Mapping[str, str],
    ordinals: Mapping[str, int],
    high_water: Mapping[str, int],
    identities: Mapping[str, Any],
    statuses: Any = None,
) -> None:
    """Persist account bindings without advancing quota success or readings."""
    from plugins.quota_channels.core import QuotaChannelsError, load_state

    state = dict(load_state())
    state["modelaccount_channels"] = dict(channels)
    state["modelaccount_ordinals"] = dict(ordinals)
    state["modelaccount_ordinal_high_water"] = dict(high_water)
    state["modelaccount_identities"] = dict(identities)
    if statuses is not None:
        state["modelaccount_status"] = dict(statuses)
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".quota-state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        raise QuotaChannelsError(f"cannot write {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Quota fetch per account
# ---------------------------------------------------------------------------


def _account_metrics(
    account: Mapping[str, Any],
    secret: Optional[str],
    *,
    http_fn: HttpFn,
    now_fn: NowFn,
    admin: Optional[Tuple[str, str]] = None,
) -> Tuple[int, float, Any, Optional[str]]:
    """(remaining, reset_secs, resets, reset_error) for one account.

    Store-slot accounts (Codex/Grok) drive the existing store readers so
    OAuth refresh-on-401 keeps working; keyed accounts use their resolved
    secret. ``litellm_route`` accounts read through the proxy's read-only
    quota endpoint (the upstream key never leaves LiteLLM). Providers
    without a quota reader raise KeyError — the account is skipped, never
    rendered as a phantom row.
    """
    from plugins.quota_channels import core as core

    cred = account.get("credential") or {}
    if str(cred.get("kind") or "") == "litellm_route":
        return _route_quota_metrics(
            str(cred.get("route_id") or ""), admin, http_fn=http_fn, now_fn=now_fn
        )

    provider = str(account.get("provider") or "")
    if provider == "anthropic":
        remaining, reset_secs = core._anthropic_quota_metrics(secret or "", http_fn=http_fn, now_fn=now_fn)
        return remaining, reset_secs, None, None
    if provider == "kimi":
        remaining, reset_secs = core._kimi_quota_metrics(http_fn=http_fn, now_fn=now_fn, api_key=secret)
        return remaining, reset_secs, None, None
    if provider == "zai":
        return core._zai_quota_metrics(http_fn=http_fn, now_fn=now_fn, api_key=secret)
    if provider == "codex":
        return core._codex_quota_metrics(http_fn=http_fn, now_fn=now_fn)
    if provider == "grok":
        remaining, reset_secs = core._grok_quota_metrics(http_fn=http_fn, now_fn=now_fn)
        resets, reset_error = core.grok_reset_credits(http_fn=http_fn, now_fn=now_fn)
        return remaining, reset_secs, resets, reset_error
    raise KeyError(f"no quota reader for provider {provider!r}")


def read_kimi_quota(text: str, now_fn: NowFn) -> Tuple[int, float]:
    """(remaining, reset_secs) of the limit Kimi's usage reply has the least
    left of. The Go helper is the only reader: without it there is no reading,
    because a guess can show quota that Kimi already refuses to serve."""
    request = {"body": text, "now": now_fn()}
    reply = _ask("-kimi-quota", request, "remaining", "kimi: quota helper unavailable")
    return reply["remaining"], float(reply["reset_seconds"])


def _ask(mode: str, request: Mapping[str, Any], field: str, unavailable: str) -> Dict[str, Any]:
    """The Go helper's reply in one of its modes, or the error it stands for."""
    from plugins.quota_channels.core import QuotaChannelsError

    binary = _go_binary()
    reply = binary and _run_binary(binary, request, mode)
    if reply and "error" in reply:
        raise QuotaChannelsError(reply["error"])
    if not reply or field not in reply:  # a helper without the mode sends accounts
        raise QuotaChannelsError(unavailable)
    return reply


def plan_row_moves(
    category_id: str,
    entries: Sequence[Tuple[str, str, float]],
    guild_channels: Sequence[Mapping[str, Any]],
) -> List[dict]:
    """The position PATCH that shows the rows by rank, from the Go helper."""
    request = {
        "category_id": category_id,
        "rows": [{"id": cid, "rank": rank} for _, cid, rank in entries],
        "channels": guild_channels,
    }
    return _ask("-wall-moves", request, "moves", "row order helper unavailable")["moves"]


def _route_quota_metrics(
    route_id: str,
    admin: Optional[Tuple[str, str]],
    *,
    http_fn: HttpFn,
    now_fn: NowFn,
) -> Tuple[int, float, Any, Optional[str]]:
    """Quota for a masked LiteLLM deployment via the proxy's read-only
    route endpoint; the upstream key never leaves the LiteLLM process."""
    from plugins.quota_channels.core import QuotaChannelsError

    if admin is None:
        raise QuotaChannelsError("litellm admin credential unreadable")
    if not route_id:
        raise QuotaChannelsError("litellm route credential carries no route id")
    api, key = admin
    req = urllib.request.Request(
        f"{api}/quota/routes/{route_id}",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    status, body = http_fn(req, 25.0)
    if status != 200:
        raise QuotaChannelsError(f"litellm route quota: HTTP {status}")
    text = body.decode(errors="replace") if isinstance(body, (bytes, bytearray)) else str(body)
    try:
        payload = json.loads(text)
        if "usage" in payload:
            return *read_kimi_quota(text, now_fn), None, None
        # A proxy module deployed before it relayed `usage` sends its own reading.
        remaining = int(payload["remaining"])
        reset_secs = float(payload["reset_seconds"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise QuotaChannelsError("litellm route quota: invalid payload") from exc
    return remaining, reset_secs, None, None


_AUTH_DEAD_STATUSES = frozenset({401, 403})


class _StatusRecorder:
    """http_fn wrapper capturing the response statuses of one account's
    quota read, so a failure can be classified as auth-dead (the credential
    itself was rejected) vs transient — without parsing error strings."""

    def __init__(self, http_fn: HttpFn):
        self._http_fn = http_fn
        self.statuses: List[int] = []

    def __call__(self, req, timeout=25.0):
        status, body = self._http_fn(req, timeout)
        self.statuses.append(status)
        return status, body


def _read_account_quota(
    account: Mapping[str, Any],
    auth_store: Mapping[str, Any],
    env: Mapping[str, str],
    litellm_payload: Any,
    admin: Optional[Tuple[str, str]],
    *,
    http_fn: HttpFn,
    now_fn: NowFn,
) -> Tuple[str, Any, bool]:
    """One account's quota read: (kind, payload, auth_dead).

    kind is "ok" (payload=(remaining, reset_secs, resets, reset_error)),
    "error" (payload=redacted error text), "unreadable" (credential did not
    resolve) or "noreader" (provider has no quota reader). auth_dead is True
    only when the read failed AND a 401/403 was seen during it — OAuth
    refresh-on-401 that recovered is a success, never auth-dead.
    """
    from plugins.quota_channels import core as core

    provider = str(account.get("provider") or "")
    if provider not in _QUOTA_READERS:
        return "noreader", None, False
    cred = account.get("credential") or {}
    cred_kind = str(cred.get("kind") or "")
    if cred_kind in ("store", "litellm_route"):
        # Store slots resolve through the store readers themselves; route
        # accounts read through the LiteLLM quota endpoint.
        secret = None
    else:
        secret = resolve_credential(cred, auth_store, env, litellm_payload)
    if not secret and cred_kind not in ("store", "litellm_route"):
        return "unreadable", None, False
    recorder = _StatusRecorder(http_fn)
    try:
        result = _account_metrics(
            account, secret, http_fn=recorder, now_fn=now_fn, admin=admin
        )
    except KeyError:
        return "noreader", None, False
    except Exception as exc:
        text = core.redact_secrets(core._error_text(exc), (secret,))
        return "error", text, any(s in _AUTH_DEAD_STATUSES for s in recorder.statuses)
    return "ok", result, False


_QUOTA_READERS = frozenset({"anthropic", "kimi", "zai", "codex", "grok"})


def _reset_label(binary: str, reset_secs: float) -> str:
    """The countdown with its window's length, or alone without the Go owner."""
    from plugins.quota_channels.core import WindowedReset, format_reset_left

    if isinstance(reset_secs, WindowedReset):
        request = {
            "reset_seconds": float(reset_secs),
            "source": reset_secs.source,
            "window": reset_secs.window,
        }
        reply = _run_binary(binary, request, "-quota-label")
        if isinstance(reply, dict) and reply.get("label"):
            return str(reply["label"])
    return format_reset_left(reset_secs)


def _format_account_name(
    label: str,
    remaining: int,
    reset_secs: float,
    *,
    binary: str,
    resets: Any = None,
) -> str:
    from plugins.quota_channels.core import format_resets_segment

    name = f"{label}: {remaining}% \u2022 {_reset_label(binary, reset_secs)}"
    if resets is not None and getattr(resets, "count", 0):
        name += f" \u2022 {format_resets_segment(resets)}"
    return name[:_DISCORD_NAME_LIMIT]


# ---------------------------------------------------------------------------
# The tick
# ---------------------------------------------------------------------------


def _header_secrets(headers: Mapping[str, Any]) -> Tuple[str, ...]:
    """Header values worth scrubbing from logs, plus the bare bot token."""
    secrets: List[str] = []
    for value in headers.values():
        text = str(value).strip()
        if not text:
            continue
        secrets.append(text)
        if text.lower().startswith("bot "):
            secrets.append(text[4:].strip())
    return tuple(secrets)


def reorder_rows(
    config: dict, entries: Sequence[Tuple[str, str, float]], headers: dict, http_fn: HttpFn
) -> bool:
    """Sort the wall. A failed reorder must not fail the tick, which has
    readings to save."""
    from plugins.quota_channels import core

    try:
        return core.sort_voice_channels(config, entries, headers, http_fn=http_fn)
    except Exception as exc:
        logger.warning(
            "quota_channels: row reorder skipped: %s",
            core.redact_secrets(core._error_text(exc), _header_secrets(headers)),
        )
        return False


def _bridge_inputs(
    auth_store: Mapping[str, Any],
    env: Mapping[str, str],
    env_files: Mapping[str, str],
    litellm: Mapping[str, Any],
    identities: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    channel_ids: Any = None,
    legacy_zai_env_fingerprint: str = "",
    enabled_providers: Any = None,
    account_status: Any = None,
    verified_claude_emails: Any = None,
) -> Dict[str, Any]:
    identity_list = [
        {
            "fingerprint": fp,
            "account_uuid": str(entry.get("account_uuid") or ""),
            "organization_uuid": str(entry.get("organization_uuid") or ""),
        }
        for fp, entry in identities.items()
        if isinstance(entry, Mapping) and entry.get("account_uuid")
    ]
    legacy_ids = (
        {str(k): str(v) for k, v in channel_ids.items()}
        if isinstance(channel_ids, Mapping)
        else {}
    )
    legacy_wallets = state.get("zai_wallet_channels")
    return {
        "auth_store": dict(auth_store),
        "env": {k: v for k, v in env.items() if k in _REGISTRY_ENV_VARS},
        "env_files": {k: v for k, v in env_files.items() if k in _REGISTRY_ENV_VARS},
        "litellm": dict(litellm),
        "identities": identity_list,
        "verified_claude_emails": verified_claude_emails,
        "prior_ordinals": dict(state.get("modelaccount_ordinals") or {}),
        # legacy z.ai wallet ordinals were keyed by pool entry id
        "prior_ordinals_by_entry": dict(state.get("zai_wallet_ordinals") or {}),
        "prior_high_water": dict(state.get("modelaccount_ordinal_high_water") or {}),
        # channel binding plan inputs: persisted bindings, config seeds,
        # legacy z.ai wallet adoptions (entry-id keyed; "legacy-env" binds
        # via fingerprint only — the secret never crosses the bridge)
        "prior_channels": dict(state.get("modelaccount_channels") or {}),
        "legacy_channel_ids": legacy_ids,
        "legacy_zai_wallets": (
            {str(k): str(v) for k, v in legacy_wallets.items()}
            if isinstance(legacy_wallets, Mapping)
            else {}
        ),
        "legacy_zai_env_fingerprint": legacy_zai_env_fingerprint,
        # raw operator HIDE list; the bridge flags accounts, never adds them
        "enabled_providers": enabled_providers,
        # per-account-key quota liveness ("ok" / "auth_dead"); the bridge
        # owns the coverage + supersede decisions that consume it
        "account_status": dict(account_status or {}),
    }


def run_accounts_quota(
    config: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    headers: dict,
    http_fn: HttpFn,
    now_fn: NowFn = time.time,
) -> Optional[Dict[str, Any]]:
    """Discovery-driven quota tick. None = bridge unavailable (legacy path)."""
    binary = _go_binary()
    if binary is None:
        return None

    from plugins.quota_channels import core as core
    from plugins.quota_channels.reliability import rates_for_providers
    from plugins.quota_channels.zai_wallets import create_voice_channel, pick_best_zai_reading

    raw_config = _load_raw_config()
    hermes_home = _hermes_home()
    auth_store = _load_auth_store(hermes_home)
    env, env_files, env_conflicts = _collect_env(hermes_home)
    litellm = _fetch_litellm_inputs(raw_config, hermes_home, env, env_conflicts, http_fn)
    admin = _litellm_admin(raw_config, hermes_home, env, env_conflicts)
    identities: Dict[str, Any] = dict(state.get("modelaccount_identities") or {})
    legacy_wallets = state.get("zai_wallet_channels")
    legacy_env_fp = ""
    if isinstance(legacy_wallets, Mapping) and "legacy-env" in legacy_wallets:
        secret = _parse_env_file(hermes_home / "secrets" / "zai.env").get("ZAI_API_KEY", "")
        if secret:
            legacy_env_fp = _fingerprint(secret)
    channel_ids = config.get("channel_ids")
    raw_section = raw_config.get("quota_channels")
    enabled_providers = (
        raw_section.get("enabled_providers") if isinstance(raw_section, Mapping) else None
    )
    verified_claude_emails = (
        raw_section.get("verified_claude_emails") if isinstance(raw_section, Mapping) else None
    )
    # Per-account-key quota liveness persisted from prior ticks ("ok" /
    # "auth_dead"); refreshed within this tick by the liveness loop below.
    statuses: Dict[str, str] = {
        str(k): str(v)
        for k, v in (state.get("modelaccount_status") or {}).items()
        if str(v) in ("ok", "auth_dead")
    }
    inputs = _bridge_inputs(
        auth_store, env, env_files, litellm, identities, state,
        channel_ids=channel_ids, legacy_zai_env_fingerprint=legacy_env_fp,
        enabled_providers=enabled_providers, account_status=statuses,
        verified_claude_emails=verified_claude_emails,
    )
    verdict = _run_bridge(binary, inputs)
    if verdict is None:
        return None

    # Identity probes the bridge asked for, then one re-run so the merges
    # see them this tick.
    fetched = _run_probes(
        verdict.get("probe_requests") or [],
        auth_store,
        env,
        litellm.get("model_info"),
        identities,
        http_fn,
    )
    if fetched:
        identities.update(fetched)
        inputs = _bridge_inputs(
            auth_store, env, env_files, litellm, identities, state,
            channel_ids=channel_ids, legacy_zai_env_fingerprint=legacy_env_fp,
            enabled_providers=enabled_providers, account_status=statuses,
            verified_claude_emails=verified_claude_emails,
        )
        verdict = _run_bridge(binary, inputs)
        if verdict is None:
            return None

    litellm_payload = litellm.get("model_info")

    def _visible_rows(
        current: Mapping[str, Any],
    ) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
        rows = [
            account
            for account in current.get("accounts") or []
            if isinstance(account, Mapping)
        ]
        # hidden: operator hide-list; superseded: auth-dead native row a
        # working LiteLLM row replaced — both keep state, neither renders.
        return rows, [
            account
            for account in rows
            if not account.get("hidden") and not account.get("superseded")
        ]

    # Liveness feedback (the probe-rerun pattern): read quotas, feed
    # auth-dead/ok outcomes back through the bridge until the row set is
    # stable. An auth-dead native credential stops covering its provider (a
    # masked LiteLLM route may appear) and is superseded once a
    # LiteLLM-served row for the provider reads ok.
    outcomes: Dict[str, Tuple[str, Any]] = {}
    for _ in range(_MAX_LIVENESS_PASSES):
        fed = dict(statuses)
        _, visible_now = _visible_rows(verdict)
        for account in visible_now:
            account_key = str(account.get("key") or "")
            if not account_key or account_key in outcomes:
                continue
            kind, payload, auth_dead = _read_account_quota(
                account,
                auth_store,
                env,
                litellm_payload,
                admin,
                http_fn=http_fn,
                now_fn=now_fn,
            )
            outcomes[account_key] = (kind, payload)
            if kind == "ok":
                statuses[account_key] = "ok"
            elif kind == "error" and auth_dead:
                statuses[account_key] = "auth_dead"
        if statuses == fed:
            break
        inputs = _bridge_inputs(
            auth_store, env, env_files, litellm, identities, state,
            channel_ids=channel_ids, legacy_zai_env_fingerprint=legacy_env_fp,
            enabled_providers=enabled_providers, account_status=statuses,
            verified_claude_emails=verified_claude_emails,
        )
        verdict = _run_bridge(binary, inputs)
        if verdict is None:
            return None

    accounts, visible = _visible_rows(verdict)
    ordinals = {str(k): int(v) for k, v in (verdict.get("ordinals") or {}).items()}
    high_water = {str(k): int(v) for k, v in (verdict.get("high_water") or {}).items()}

    # The bridge's channel plan: prior bindings + legacy z.ai wallet
    # adoptions + config channel_ids seeds. The adapter only adds Discord
    # creates for rendered accounts missing from it.
    channels: Dict[str, str] = {
        str(k): str(v) for k, v in (verdict.get("channels") or {}).items()
    }

    prior_readings = state.get("readings") if isinstance(state.get("readings"), Mapping) else {}
    readings: Dict[str, Dict[str, Any]] = {}
    provider_results: Dict[str, Any] = {}
    participants: List[Tuple[str, str, str]] = []
    channels_changed = False

    def _ensure_channel(account: Mapping[str, Any]) -> Optional[str]:
        nonlocal channels_changed
        key = str(account.get("key") or "")
        channel_id = channels.get(key)
        if channel_id:
            return channel_id
        channel_id = create_voice_channel(
            str(config["guild_id"]),
            str(config["category_id"]),
            headers,
            http_fn,
            placeholder_name=str(account.get("base_label") or account.get("label") or "account"),
        )
        channels[key] = channel_id
        channels_changed = True
        return channel_id

    def _carry_prior_reading(label: str, key: str) -> None:
        """A failed read keeps the last-good reading and the bound channel's
        place in the sort, exactly like the legacy per-provider isolation."""
        if key in prior_readings and isinstance(prior_readings.get(key), Mapping):
            readings[key] = dict(prior_readings[key])
            if channels.get(key):
                participants.append((label, channels[key], key))

    for account in visible:
        label = str(account.get("label") or account.get("base_label") or "account")
        key = str(account.get("key") or "")
        kind, payload = outcomes.get(key, ("noreader", None))
        if kind == "noreader":
            continue
        if kind == "unreadable":
            provider_results[label] = {"error": "credential unreadable"}
            _carry_prior_reading(label, key)
            continue
        if kind == "error":
            provider_results[label] = {"error": payload}
            _carry_prior_reading(label, key)
            continue

        remaining, reset_secs, resets, reset_error = payload
        channel_id = _ensure_channel(account)
        if channel_id is None:
            continue
        name = _format_account_name(label, int(remaining), reset_secs, binary=binary, resets=resets)
        try:
            rename = core.rename_channel(channel_id, name, headers, http_fn=http_fn)
        except Exception as exc:
            rename = f"rename failed: {core.redact_secrets(core._error_text(exc), ())}"

        provider_info: Dict[str, Any] = {"rename": rename, "account_key": key}
        if reset_error:
            provider_info["reset_error"] = reset_error
        if resets is not None:
            provider_info["reset_count"] = resets.count
            if getattr(resets, "expiry_secs", None) is not None:
                provider_info["reset_expiry_seconds"] = resets.expiry_secs
            if getattr(resets, "expiry_horizons", None):
                provider_info["reset_expiry_horizons"] = list(resets.expiry_horizons)
        provider_results[label] = {
            "remaining": int(remaining),
            "reset_seconds": float(reset_secs),
            **provider_info,
        }
        reading: Dict[str, Any] = {
            "pct": int(remaining),
            "reset_seconds": float(reset_secs),
            "label": label,
        }
        for field in ("reset_count", "reset_expiry_seconds", "reset_expiry_horizons"):
            if field in provider_info:
                reading[field] = provider_info[field]
        readings[key] = reading
        participants.append((label, channel_id, key))

    # A superseded row keeps its last-good reading in state so it returns
    # intact if the LiteLLM row that replaced it ever stops working; it is
    # never renamed, resorted or deleted.
    for account in accounts:
        if not account.get("superseded"):
            continue
        key = str(account.get("key") or "")
        if key in prior_readings and isinstance(prior_readings.get(key), Mapping):
            readings.setdefault(key, dict(prior_readings[key]))

    # Provider aliases keep the legacy readings keys ("zai", "kimi", ...)
    # pointing at the best current reading of that provider.
    reliability = rates_for_providers(
        {str(account.get("provider") or "") for account in visible}, now_fn=now_fn
    )
    zai_alias = pick_best_zai_reading(
        {k: entry for k, entry in readings.items() if k.startswith("zai:")},
        reliability,
    )
    if zai_alias is not None:
        readings["zai"] = {**zai_alias, "label": "z.ai"}

    sorted_channels = False
    if participants:
        ranks = core.quota_display_ranks(readings, reliability)
        rows = {key: (label, channel_id) for label, channel_id, key in participants}
        # display_order settles equal ranks.
        entries = [
            (*rows[key], ranks[key]) for key in verdict.get("display_order") or [] if key in rows
        ]
        sorted_channels = reorder_rows(config, entries, headers, http_fn)

    last = float(state.get("last_quota_success") or 0)
    if readings:
        last = core.save_state(readings, now_fn=now_fn)
    save_modelaccount_state(channels, ordinals, high_water, identities, statuses)

    return {
        "providers": provider_results,
        "sorted": sorted_channels,
        "last": last,
        "litellm": {
            "configured": bool(litellm.get("configured")),
            "status": litellm.get("status") or "",
            "error": litellm.get("error") or "",
        },
        "accounts": len(visible),
        "warnings": [str(w) for w in verdict.get("warnings") or []],
    }
