"""Cron FAILURE-lane notices ping the job's origin user so the platform notifies
them: the failure-summary, crash, interrupted-run and blocked-config lane
(``for_failure=True``) carries ``mention_user_id`` when the target sits on the
origin's own platform. Success deliveries, cross-platform targets and jobs with
no origin user id deliver unchanged with no mention.
"""

from __future__ import annotations

from cron import scheduler_delivery as delivery

_ORIGIN = {
    "platform": "discord", "chat_id": "555444333", "thread_id": "555444333",
    "user_id": "111222333444555666",
}


def _target_delivery(*, for_failure, origin=None, platform_name="discord", notify=True):
    return delivery._TargetDelivery(
        job={"id": "ab12cd34", "name": "belt reminder"},
        platform=None, platform_name=platform_name, chat_id="555444333",
        thread_id=None, transport=None, pconfig=None, runtime_adapter=None,
        target_adapters=None, config=None, loop=None, notify_delivery=notify,
        origin=origin or {}, origin_target=False, origin_user_id=None,
        is_dm_target=False, mirror_text="", mirror_this_target=False,
        in_channel_surface=False, inchannel_continuable=False, opened_thread_id=None,
        for_failure=for_failure)


def test_failure_notice_route_metadata_pings_origin_user():
    t = _target_delivery(for_failure=True, origin=dict(_ORIGIN))
    _, route_metadata, media_metadata = delivery._live_route_metadata(t)
    assert route_metadata["mention_user_id"] == "111222333444555666"
    # The ping belongs to the text notice; media attachments never re-ping.
    assert "mention_user_id" not in media_metadata


def test_success_delivery_route_metadata_never_pings():
    t = _target_delivery(for_failure=False, origin=dict(_ORIGIN))
    _, route_metadata, _ = delivery._live_route_metadata(t)
    assert "mention_user_id" not in route_metadata


def test_cross_platform_origin_never_pings():
    origin = {**_ORIGIN, "platform": "whatsapp"}
    t = _target_delivery(for_failure=True, origin=origin)
    _, route_metadata, _ = delivery._live_route_metadata(t)
    assert "mention_user_id" not in route_metadata


def test_origin_without_user_id_never_pings():
    origin = {k: v for k, v in _ORIGIN.items() if k != "user_id"}
    t = _target_delivery(for_failure=True, origin=origin)
    _, route_metadata, _ = delivery._live_route_metadata(t)
    assert "mention_user_id" not in route_metadata


def _capture_standalone(monkeypatch):
    captured = {}

    async def fake_send_to_platform(platform, pconfig, chat_id, content, **kwargs):
        captured.update(kwargs)
        return {"success": True}

    monkeypatch.setattr("tools.send_message_tool._send_to_platform", fake_send_to_platform)
    return captured


def test_standalone_failure_notice_passes_the_mention_through(monkeypatch):
    captured = _capture_standalone(monkeypatch)
    t = _target_delivery(for_failure=True, origin=dict(_ORIGIN))
    result, err = delivery._standalone_send(t, "⚠️ Cron 'belt reminder' failed", [])
    assert err is None and result == {"success": True}
    assert captured["mention_user_id"] == "111222333444555666"


def test_standalone_success_delivery_sends_no_mention(monkeypatch):
    captured = _capture_standalone(monkeypatch)
    t = _target_delivery(for_failure=False, origin=dict(_ORIGIN))
    result, err = delivery._standalone_send(t, "job output", [])
    assert err is None and result == {"success": True}
    assert captured["mention_user_id"] is None
