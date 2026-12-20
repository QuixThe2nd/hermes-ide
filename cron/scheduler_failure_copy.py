"""Plain-language copy for the one-line cron failure notice delivered to a job's chat.

The scheduler classifies the failure text through ``agent.error_classifier.classify_api_error``
(one classifier for the whole app, no cron-local regex ladder) and looks the verdict up here.
Every notice says WHAT happened and WHAT TO DO, and names the exact ``hermes cron`` command plus
the real output directory — "cron output" alone sent operators hunting.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from hermes_constants import display_hermes_home


def cron_output_dir_display(job_id: str) -> str:
    """User-facing path of a job's saved run output (profile-aware)."""
    return f"{display_hermes_home()}/cron/output/{job_id}/"


_HTTP_STATUS_IN_TEXT = re.compile(r"(?:\bHTTP\b|\bError code\b|\bstatus(?: code)?\b)\W{0,3}(\b[45]\d\d\b)", re.I)
_LEADING_EXC_TYPE = re.compile(r"^(?:[\w.]+\.)?([A-Z]\w*(?:Error|Timeout|Exception))\s*:")


# --- notice-decision predicates -------------------------------------------------
# The pure decisions behind the failure notice (inner-error precedence, fallback
# exhaustion, rerun promise, owner mention) are stated here once and mirrored by
# the Go contract twin in internal/cronfailnotice; both sides replay
# internal/cronfailnotice/testdata/notice_cases.json.

# Provider-side missing-model verdicts only: the litellm/provider wrapper type or
# the JSON error code. A bare ``notfounderror`` substring would false-positive on
# Python's own ModuleNotFoundError / FileNotFoundError (import skew, missing files),
# which are NOT missing models and have their own notices.
_INNER_MODEL_NOT_FOUND = re.compile(
    r"(?:litellm|openai|anthropic)\.notfounderror|\bmodel_not_found\b", re.I)


def inner_model_not_found(text: str) -> bool:
    """True when the failure text wraps a missing-model verdict.

    A proxy status code is the OUTER envelope: a 429 whose body carries
    ``litellm.NotFoundError`` / ``model_not_found`` is a missing model wearing a
    throttle's status code (the 2026-12-19 'belt reminder' incident). Status-first
    classification would call it a rate limit and prescribe the wrong fix."""
    return bool(_INNER_MODEL_NOT_FOUND.search(text or ""))


_FALLBACK_ALSO_FAILED = re.compile(r"fallback(?:\s+to)?\b[^.\n]{0,300}\balso failed", re.I)
_DEPLOYMENTS_IN_COOLDOWN = re.compile(r"deployments?\b[^.\n]{0,200}\bcooldown", re.I)


def proxy_fallback_chain_exhausted(text: str) -> bool:
    """True when the body itself reports a proxy-side fallback chain that also
    failed ("Fallback to X, Y also failed") or every deployment sitting in
    cooldown. Then "no backup provider is configured" is a lie: the model route
    AND its fallbacks were all unavailable."""
    text = text or ""
    return bool(_FALLBACK_ALSO_FAILED.search(text) or _DEPLOYMENTS_IN_COOLDOWN.search(text))


def will_run_again(schedule_kind: Any, repeat_times: Any, completed: Any) -> bool:
    """Whether another scheduled firing follows THIS run.

    A one-shot is terminal after this run unless a finite repeat budget still has
    firings left — ``claim_dispatch()`` pre-consumes the current slot, so
    ``completed`` already counts it. A recurring job's budget is incremented by
    ``mark_job_run`` AFTER the notice is composed, so this run is the last when the
    budget is exhausted by it (``jobs.py::_advance_after_run`` retires the job).
    Unknown schedule shapes fail open to the recurring wording."""
    kind = str(schedule_kind or "").lower()
    try:
        times = int(repeat_times) if repeat_times is not None else None
    except (TypeError, ValueError):
        times = None
    try:
        done = int(completed or 0)
    except (TypeError, ValueError):
        done = 0
    finite = times is not None and times > 0
    if kind == "once":
        return finite and done < (times or 0)
    if kind in ("cron", "interval"):
        return not finite or done + 1 < (times or 0)
    return True


# Platforms whose user-mention markup is ``<@user_id>`` — the same prefix the
# gateway's clarify/starts paths use, so failure notices reuse one convention.
_MENTION_PLATFORMS = frozenset({"discord", "slack"})
_MENTION_SAFE_ID = re.compile(r"[A-Za-z0-9]+")


def owner_mention_prefix(platform: Any, user_id: Any) -> str:
    """``"<@user_id> "`` ping prefix for the job's owner, or ``""``.

    Only for origins on mention-capable platforms with a plausible id — a bare
    alphanumeric token, so a hand-edited jobs.json user_id cannot break out of the
    mention markup into notice text."""
    plat = str(platform or "").strip().lower()
    uid = str(user_id or "").strip()
    if plat in _MENTION_PLATFORMS and _MENTION_SAFE_ID.fullmatch(uid or ""):
        return f"<@{uid}> "
    return ""


def classify_cron_failure_reason(text: str) -> str:
    """``FailoverReason`` value for a cron failure string (``"unknown"`` when unclassifiable).

    The scheduler only has ``str(exc)``, so the status code and exception type the classifier
    keys on are rebuilt from the text: a whole-token HTTP code after ``HTTP`` / ``Error code`` /
    ``status`` (a bare ``429`` inside a job id or hash never counts, #83188) and a leading
    ``ReadTimeout:``-style type prefix. A status that WRAPS a missing-model verdict
    (``inner_model_not_found``) classifies as the inner error, not the envelope's."""
    from agent.error_classifier import classify_api_error

    if inner_model_not_found(text):
        return "model_not_found"
    status = _HTTP_STATUS_IN_TEXT.search(text)
    type_name = _LEADING_EXC_TYPE.match(text)
    exc_cls = type(type_name.group(1), (Exception,), {}) if type_name else Exception
    exc = exc_cls(text)
    if status:
        exc.status_code = int(status.group(1))
    return classify_api_error(exc).reason.value


# What happened, per reason: the one gloss table shared with subagent notices lives in
# agent/turn_failure_copy.py so the two never drift; the job is the subject here.
def _provider_failure_cause(reason: str) -> Optional[str]:
    from agent.turn_failure_copy import failure_cause_gloss

    return failure_cause_gloss(reason, subject="this job", possessive="the job's")


_TRANSIENT_REASONS = frozenset({"timeout", "rate_limit", "upstream_rate_limit", "overloaded", "server_error"})

# Reason -> what to do. Transient reasons get the backup-provider clause from the scheduler
# (it knows whether a fallback chain is configured) instead of a fixed sentence.
_PROVIDER_FAILURE_ACTION: dict[str, str] = {
    "billing": (
        "Top up or wait for the limit to reset, or switch the fleet provider with "
        "`cron.model_provider` in config.yaml."
    ),
    "auth": (
        "Sign in again with /login (or `{relogin}` in a terminal), or switch the fleet provider "
        "with `cron.model_provider` in config.yaml, then "
        "`hermes cron run {job_id}` to retry."
    ),
    "model_not_found": "Pick another model with `hermes model <name>` or `cron.model` in config.yaml.",
    "upstream_blocked": (
        "A firewall in front of the provider blocked the request (not your key): set a User-Agent "
        "via `extra_headers` on the provider's custom_providers entry, or switch the fleet "
        "provider with `cron.model_provider` in config.yaml."
    ),
    "context_overflow": "Shorten the job's prompt with `hermes cron edit {job_id} --prompt <text>`.",
}
_PROVIDER_FAILURE_ACTION["auth_permanent"] = _PROVIDER_FAILURE_ACTION["auth"]
_PROVIDER_FAILURE_ACTION["billing_unverified"] = _PROVIDER_FAILURE_ACTION["billing"]
_PROVIDER_FAILURE_ACTION["payload_too_large"] = _PROVIDER_FAILURE_ACTION["context_overflow"]
_PROVIDER_FAILURE_ACTION["content_policy_blocked"] = (
    "Reword the job's prompt with `hermes cron edit {job_id} --prompt <text>`, or pick another "
    "model with `hermes model <name>` or `cron.model` in config.yaml."
)
_DEFAULT_FAILURE_ACTION = "Run it again with `hermes cron run {job_id}`, or edit it with `hermes cron edit {job_id}`."


def backup_phrase(chain_exhausted: bool, chain_configured: bool) -> str:
    """The backup-provider clause of a provider-failure notice.

    Three truths only: the error body reporting a proxy-side fallback chain that
    also failed means the route AND its fallbacks were all unavailable (saying
    "no backup is configured" would be a lie, the 2026-12-19 'belt reminder'
    incident); a configured chain that lost says so; otherwise the notice names
    how to add one. Config-read failures fail open to ``chain_configured``."""
    if chain_exhausted:
        return "The model route and its fallbacks were all unavailable."
    if chain_configured:
        return "No backup provider succeeded either."
    return (
        "No backup provider is configured — add one with `hermes fallback add`, "
        "or set a cron-wide default via `cron.model` + `cron.model_provider` in config.yaml."
    )


def rerun_line(job_id: str, will_run_again_: bool) -> str:
    """The rerun sentence of a transient-failure notice. A one-shot whose schedule
    is finished must not be promised a "next scheduled time" it does not have."""
    if will_run_again_:
        return (
            f"It will run again at its next scheduled time; "
            f"`hermes cron run {job_id}` tries now."
        )
    return (
        f"It will not run again — its schedule is finished. "
        f"Retry it manually with `hermes cron run {job_id}`."
    )


def provider_failure_action(reason: str, job_id: str, provider: Any = None) -> str:
    """The what-to-do sentence for a NON-transient provider ``reason`` (the table
    above, formatted with the run's own ids and sign-in command)."""
    from agent.turn_failure_copy import relogin_command_hint

    return _PROVIDER_FAILURE_ACTION.get(reason, _DEFAULT_FAILURE_ACTION).format(
        job_id=job_id, relogin=relogin_command_hint(provider))


def provider_failure_notice(
    job_name: str, job_id: str, reason: str, *, backup_provider_phrase: str, provider: Any = None,
    will_run_again: bool = True, chain_exhausted: bool = False,
) -> Optional[str]:
    """The notice for a provider-shaped ``reason``, or None when the reason is not one.
    ``provider`` is the provider slug the run actually used (if known) so the auth action names its
    exact sign-in; per-job provider pins no longer exist, so callers pass the fleet-resolved one.
    ``will_run_again`` is whether another scheduled firing follows THIS run — a one-shot whose
    schedule is finished must not be promised a "next scheduled time". ``chain_exhausted`` is
    whether the error body itself reports the proxy-side fallback chain failing — the exhausted
    phrase then belongs in EVERY provider notice (a missing-model verdict that also exhausted the
    chain is both facts at once), not only in the transient branch (PR #965's gap)."""
    cause = _provider_failure_cause(reason)
    if cause is None:
        return None
    if reason in _TRANSIENT_REASONS:
        action = f"{backup_provider_phrase} {rerun_line(job_id, will_run_again)}"
    else:
        action = provider_failure_action(reason, job_id, provider)
        if chain_exhausted:
            action = f"{backup_provider_phrase} {action}"
        if not will_run_again:
            action = f"{action} {rerun_line(job_id, will_run_again)}"
    return (
        f"⚠️ Cron '{job_name}' failed: {cause}. {action} "
        f"Run log: `hermes cron runs {job_id}`."
    )


def generic_failure_notice(job_name: str, job_id: str, cleaned_error: str) -> str:
    """Unclassified failure: the cleaned error text plus where to look and what to do."""
    return (
        f"⚠️ Cron '{job_name}' failed: {cleaned_error}. "
        f"See the full run with `hermes cron runs {job_id}` (output saved under "
        f"{cron_output_dir_display(job_id)}); run it again with `hermes cron run {job_id}`, "
        f"edit it with `hermes cron edit {job_id}`, or pause it with `hermes cron pause {job_id}`."
    )


def script_timeout_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: its script timed out. No model was invoked. "
        f"Check the script's output under {cron_output_dir_display(job_id)} or `hermes cron runs {job_id}`, "
        f"then run it again with `hermes cron run {job_id}`."
    )


def inactivity_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: the job stalled — it stopped doing anything for too long "
        f"and was cut off. Check what it was doing in the saved output under "
        f"{cron_output_dir_display(job_id)} (`hermes cron runs {job_id}`), then run it again with "
        f"`hermes cron run {job_id}`."
    )


def blocked_config_notice(job_name: str, reason: str) -> str:
    """One-time notice when the pre-run configuration check refused to start the job."""
    reason = reason.rstrip()
    if reason and reason[-1] not in ".!?":
        reason += "."
    return (
        f"⛔ Cron '{job_name}' did not run: {reason} Nothing was charged. Hermes will try again at "
        "the next scheduled time and will not repeat this alert; check with "
        "`hermes cron doctor`."
    )
