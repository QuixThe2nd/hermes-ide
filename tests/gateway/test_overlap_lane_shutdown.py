"""A closing gateway leaves a coding lane it resumed, or is about to resume, to the gateway after it.

Gateways, lane runs and chats are those of ``test_overlap_lane_result``.
"""

from __future__ import annotations

import time

import pytest

from tests.gateway.test_overlap_lane_result import lane  # noqa: F401 (fixture)
from tests.gateway.test_overlap_lane_resume import _DROP, _hand_over
from tests.gateway.test_overlap_process_handover import _wait_until, host  # noqa: F401 (host is a fixture)

pytestmark = pytest.mark.platforms("linux")


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_gateway_stopped_while_it_waits_for_the_router_leaves_the_resume_to_the_next_one(lane, taken_over):
    old = lane.gateway(router_return_seconds=600)
    delegation = lane.dispatch(old, "Build the widget")
    if taken_over:
        old = _hand_over(lane, old, delegation, router_return_seconds=600)
    lane.end("Build the widget", **_DROP)
    time.sleep(1)
    old.call("stop")
    time.sleep(1)  # a cancelled wait reports the drop within half a second
    old.die()
    new = lane.gateway()
    lane.resumed_at("widget", 1)
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == new.pid
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False), ("provider/model", True)]


def test_run_outlives_every_gateway_that_closes_before_its_successor_starts(lane):
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    _wait_until(lane.host.entries)
    for _restart in range(2):
        gateway.call("stop")
        gateway.die()
        gateway = lane.gateway()
        _wait_until(lambda: lane.owner(delegation) == gateway.pid)
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == gateway.pid
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False)]
    assert lane.host.entries() == []


def test_run_resumed_by_a_closing_gateway_is_reported_by_its_successor(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    new = lane.gateway()
    lane.host.record_successor(new, attached=True)  # it will not read the checkpoint again
    lane.end("Build the widget", **_DROP)
    lane.resumed_at("widget", 1)
    _wait_until(lane.host.entries)
    old.call("stop")
    old.die()
    _wait_until(lambda: lane.owner(delegation) == new.pid)
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == new.pid
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False), ("provider/model", True)]
