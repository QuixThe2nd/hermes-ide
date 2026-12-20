"""Failure notices must tell the truth about 429s that wrap a missing-model error
and about proxy-side fallback chains that failed, and must not promise a
finished one-shot a "next scheduled time" it does not have.

Regression tests for the 2026-12-19 'belt reminder' incident (job 5439eadb5ef9):
the job's LiteLLM proxy returned HTTP 429 wrapping
``litellm.NotFoundError ... model_not_found``; the notice called it a rate limit
and prescribed the wrong fix.
"""
import cron.scheduler as scheduler
from cron.scheduler import _summarize_cron_failure_for_delivery

JOB = {"name": "belt reminder", "id": "5439eadb5ef9"}

# Verbatim from the incident's jobs.json last_error.
_INCIDENT_TEXT = (
    "HTTP 429: litellm.NotFoundError: OpenAIException - {\"error\":{\"message\":\"The "
    "'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account.\","
    "\"type\":\"invalid_request_error\",\"param\":\"model\",\"code\":\"model_not_found\"}}"
)


def _no_chain(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {})
    monkeypatch.setattr(scheduler, "get_fallback_chain", lambda cfg: [])


def test_429_wrapping_model_not_found_reports_the_inner_cause(monkeypatch):
    """A proxy 429 around litellm.NotFoundError is a missing model wearing a
    throttle's status code — the notice must name the inner cause, never claim a
    rate limit or an absent backup provider."""
    _no_chain(monkeypatch)
    msg = _summarize_cron_failure_for_delivery(JOB, _INCIDENT_TEXT)
    assert "was not found" in msg, msg
    assert "rate-limited" not in msg.lower(), msg
    assert "No backup provider is configured" not in msg, msg


def test_bare_429_still_reports_a_throttle(monkeypatch):
    """Guard the guard: a plain 429 with no not-found marker remains rate_limit."""
    _no_chain(monkeypatch)
    msg = _summarize_cron_failure_for_delivery(JOB, "HTTP 429: Too Many Requests")
    assert "rate-limited" in msg.lower(), msg


def test_proxy_fallback_chain_exhausted_says_so(monkeypatch):
    """A genuine 429 whose body reports the proxy-side fallback chain failed
    ("Fallback to X, Y also failed. All deployments ... in cooldown") must say the
    route AND its fallbacks were all unavailable — never "no backup provider is
    configured" (the user HAS a fallback chain — it failed too)."""
    _no_chain(monkeypatch)
    text = (
        "HTTP 429: Too Many Requests. Fallback to hermes-fable, hermes-opus also "
        "failed. All deployments for selected model are in cooldown"
    )
    msg = _summarize_cron_failure_for_delivery(JOB, text)
    assert "rate-limited" in msg.lower(), msg
    assert "No backup provider is configured" not in msg, msg
    assert "fallback" in msg.lower(), msg


def test_model_not_found_with_exhausted_chain_on_finished_one_shot(monkeypatch):
    """Regression for the PR #965 gap: a missing-model verdict (NON-transient
    inner cause) whose body also reports the proxy fallback chain failing must
    still (a) name the exhausted chain and (b) say the spent one-shot will not
    run again — PR #965 applied both only inside the transient branch, so this
    combined text bypassed both. The inner model-not-found cause and its
    remediation must survive unchanged."""
    _no_chain(monkeypatch)
    job = {
        **JOB,
        "schedule": {"kind": "once"},
        "repeat": {"times": 1, "completed": 1},
    }
    text = (
        "HTTP 429: litellm.NotFoundError: OpenAIException - {\"error\":{\"message\":"
        "\"The 'gpt-6.3-astra' model is not supported when using Codex with a "
        "ChatGPT account.\",\"type\":\"invalid_request_error\",\"param\":\"model\","
        "\"code\":\"model_not_found\"}}. Fallback to hermes-fable, hermes-opus, "
        "hermes-glm, hermes-kimi also failed. All deployments for selected model "
        "are in cooldown"
    )
    msg = _summarize_cron_failure_for_delivery(job, text)
    assert "the model this job uses was not found" in msg, msg
    assert "rate-limited" not in msg.lower(), msg
    assert "The model route and its fallbacks were all unavailable." in msg, msg
    assert "Pick another model" in msg, msg
    assert "will not run again" in msg.lower(), msg
    assert "will run again at its next scheduled time" not in msg.lower(), msg


def test_finished_one_shot_is_not_promised_a_next_run(monkeypatch):
    """The incident job: schedule kind 'once', repeat 1/1 consumed by
    claim_dispatch — the notice must say it will NOT run again."""
    _no_chain(monkeypatch)
    job = {
        **JOB,
        "schedule": {"kind": "once"},
        "repeat": {"times": 1, "completed": 1},
    }
    msg = _summarize_cron_failure_for_delivery(job, "HTTP 429: Too Many Requests")
    assert "will run again at its next scheduled time" not in msg.lower(), msg
    assert "will not run again" in msg.lower(), msg
    assert "`hermes cron run 5439eadb5ef9`" in msg, msg


def test_recurring_job_still_promised_its_next_run(monkeypatch):
    """No repeat budget or budget left: the rerun promise stands."""
    _no_chain(monkeypatch)
    job = {**JOB, "schedule": {"kind": "interval"}}
    msg = _summarize_cron_failure_for_delivery(job, "HTTP 429: Too Many Requests")
    assert "will run again at its next scheduled time" in msg.lower(), msg


def test_recurring_job_with_exhausted_repeat_budget_is_not_promised_a_rerun(monkeypatch):
    """A cron job whose repeat budget is consumed by THIS run is terminal too."""
    _no_chain(monkeypatch)
    job = {
        **JOB,
        "schedule": {"kind": "cron"},
        "repeat": {"times": 3, "completed": 2},
    }
    msg = _summarize_cron_failure_for_delivery(job, "HTTP 429: Too Many Requests")
    assert "will run again at its next scheduled time" not in msg.lower(), msg
    assert "will not run again" in msg.lower(), msg


def test_recurring_job_with_repeat_budget_left_is_promised_a_rerun(monkeypatch):
    _no_chain(monkeypatch)
    job = {
        **JOB,
        "schedule": {"kind": "interval"},
        "repeat": {"times": 3, "completed": 1},
    }
    msg = _summarize_cron_failure_for_delivery(job, "HTTP 429: Too Many Requests")
    assert "will run again at its next scheduled time" in msg.lower(), msg
