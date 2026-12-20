"""Cron failure notices must ping the job's owner when the origin platform
supports user mentions.

Regression for the 2026-12-19 'belt reminder' incident (job 5439eadb5ef9): the
failure notice landed in the origin Discord thread but never mentioned the
job's owner (origin user_id 366829983294816258), so the user never saw it.
Normal deliveries have no mention mechanism of their own — the codebase's
convention is the ``<@user_id>`` text prefix the clarify/starts paths use
(discord and slack share the format), so failure delivery reuses that.
"""

import pytest

import cron.scheduler as _sched
import cron.scheduler_delivery as delivery

_ORIGIN = {
    "platform": "discord",
    "chat_id": "123456789012345678",
    "thread_id": "998877665544332211",
    "user_id": "366829983294816258",
    "chat_type": "group",
}

_JOB = {
    "id": "5439eadb5ef9",
    "name": "belt reminder",
    "deliver": "origin",
    "origin": dict(_ORIGIN),
}


@pytest.fixture
def discord_send_env(monkeypatch, tmp_path):
    """Drive _deliver_result down the REAL standalone lane into a fake sender,
    captured at the same platform-registry seam test_cron_failure_deliver uses."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "platforms:\n  discord:\n    enabled: true\n    token: test-token\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))

    send_calls = []

    async def fake_sender(pconfig, chat_id, message, *, thread_id=None,
                          media_files=None, force_document=False, caption=None):
        send_calls.append({"chat_id": chat_id, "thread_id": thread_id, "message": message})
        return {"success": True, "chat_id": chat_id, "message_id": "m-1"}

    import gateway.platform_registry as reg
    import hermes_cli.plugins as hp

    entry = reg.platform_registry.get("discord")
    if entry is None:
        hp.discover_plugins()
        entry = reg.platform_registry.get("discord")
    if entry is None:
        pytest.skip("discord platform entry not registered")
    monkeypatch.setattr(entry, "standalone_sender_fn", fake_sender)
    monkeypatch.setattr(hp, "discover_plugins", lambda *a, **k: None)
    monkeypatch.setattr(_sched, "load_config", lambda: {})
    return send_calls


def test_failure_notice_mentions_the_origin_owner(discord_send_env):
    error = delivery._deliver_result(
        dict(_JOB), "⚠️ Cron 'belt reminder' failed: provider exploded.", for_failure=True)
    assert error is None
    assert len(discord_send_env) == 1
    message = discord_send_env[0]["message"]
    assert message.startswith("<@366829983294816258>"), message


def test_success_delivery_is_not_mentioned(discord_send_env):
    error = delivery._deliver_result(
        dict(_JOB), "Cronjob result: the belt is fine.", for_failure=False)
    assert error is None
    assert len(discord_send_env) == 1
    assert "<@" not in discord_send_env[0]["message"]


def test_failure_notice_without_origin_user_id_is_not_mentioned(discord_send_env):
    job = dict(_JOB)
    job["origin"] = {k: v for k, v in _ORIGIN.items() if k != "user_id"}
    error = delivery._deliver_result(
        job, "⚠️ Cron 'belt reminder' failed: provider exploded.", for_failure=True)
    assert error is None
    assert len(discord_send_env) == 1
    assert "<@" not in discord_send_env[0]["message"]


def test_failure_notice_mentions_slack_origin_owner(monkeypatch, tmp_path):
    """Slack shares the ``<@user_id>`` mention format, so a slack-origin failure
    notice pings the owner the same way."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n    token: xoxb-test\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    send_calls = []

    async def fake_sender(pconfig, chat_id, message, *, thread_id=None,
                          media_files=None, force_document=False, caption=None):
        send_calls.append(message)
        return {"success": True, "chat_id": chat_id, "message_id": "1.2"}

    import gateway.platform_registry as reg
    import hermes_cli.plugins as hp

    entry = reg.platform_registry.get("slack")
    if entry is None:
        hp.discover_plugins()
        entry = reg.platform_registry.get("slack")
    if entry is None:
        pytest.skip("slack platform entry not registered")
    monkeypatch.setattr(entry, "standalone_sender_fn", fake_sender)
    monkeypatch.setattr(hp, "discover_plugins", lambda *a, **k: None)
    monkeypatch.setattr(_sched, "load_config", lambda: {})

    job = dict(_JOB)
    job["origin"] = {
        "platform": "slack", "chat_id": "C0123456789", "user_id": "U0123ABCD",
        "chat_type": "group",
    }
    error = delivery._deliver_result(
        job, "⚠️ Cron 'belt reminder' failed: provider exploded.", for_failure=True)
    assert error is None
    assert len(send_calls) == 1
    assert send_calls[0].startswith("<@U0123ABCD>"), send_calls[0]
