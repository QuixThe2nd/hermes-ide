"""A coding lane whose model connection drops is resumed, whichever gateway waits for it by then.

Gateways, lane runs and chats are those of ``test_overlap_lane_result``.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from gateway.status import get_process_start_time
from tests.gateway.overlap_gateway_process import GatewayProcess
from tests.gateway.test_overlap_lane_result import lane  # noqa: F401 (fixture)
from tests.gateway.test_overlap_process_handover import _wait_until, host  # noqa: F401 (host is a fixture)
from tests.tools.test_delegate_lanes import _COOLDOWN, _DROPPED, _REFUSED, _failed, _retried

pytestmark = pytest.mark.platforms("linux")


def _printed(events: list[dict]) -> dict:
    return {"stdout": "\n".join(json.dumps(event) for event in events), "code": 1}


# What the model router does to a run while it restarts.
_DROP = _printed(_failed(_DROPPED))
_REFUSAL = _printed(_failed(_REFUSED))
_DROP_THEN_REFUSAL = _printed(_retried(_DROPPED) + _failed(_REFUSED))


def _hand_over(lane, old: GatewayProcess, delegation: str, **serve) -> GatewayProcess:
    """The successor of *old*, once it waits for the run of *delegation*."""
    new = lane.gateway(**serve)
    old.die()
    _wait_until(lambda: delegation in new.call("delegations"))  # the row names its new owner a moment earlier
    assert lane.owner(delegation) == new.pid
    return new


def test_successor_resumes_a_run_whose_connection_dropped(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    new = _hand_over(lane, old, delegation, router_return_seconds=3)
    before = time.time()
    lane.end("Build the widget", **_DROP)
    assert lane.resumed_at("widget", 1) - before >= 3, "the router is not back that soon"
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert (delivered["gateway"], delivered["chat"]) == (new.pid, "123")
    assert "Built the widget." in delivered["text"] and "verdict: completed" in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False), ("provider/model", True)]


@pytest.mark.parametrize("dropped", ["under-the-previous-gateway", "in-the-same-run"])
def test_successor_resumes_after_a_refused_connection_when_one_was_dropped_before(lane, dropped):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    if dropped == "under-the-previous-gateway":
        lane.end("Build the widget", **_DROP)
        lane.resumed_at("widget", 1)
    _hand_over(lane, old, delegation)
    resumes = len(lane.launches("widget"))
    lane.end("Build the widget", **(_REFUSAL if resumes == 2 else _DROP_THEN_REFUSAL))
    lane.resumed_at("widget", resumes)
    lane.end("Build the widget", "Built the widget.")

    assert "Built the widget." in lane.only_delivery()["text"]
    assert lane.launches("widget") == [("provider/model", False)] + [("provider/model", True)] * resumes


@pytest.mark.parametrize("events", [
    _failed(_REFUSED),
    _retried(_DROPPED) + _failed("401 invalid api key", errorStatus=401),
    _retried(_DROPPED) + _failed(_COOLDOWN, errorStatus=429),
], ids=["refused", "auth-after-a-drop", "quota-after-a-drop"])
def test_successor_reports_failures_a_resume_cannot_fix(lane, events):
    old = lane.gateway()
    _hand_over(lane, old, lane.dispatch(old, "Build the widget"))
    lane.end("Build the widget", **_printed(events))

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text
    assert events[-1]["messages"][0]["errorMessage"][:60] in text
    assert lane.launches("widget") == [("provider/model", False)]


def test_resumes_under_earlier_gateways_count(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    lane.end("Build the widget", **_DROP)
    lane.resumed_at("widget", 1)
    _hand_over(lane, old, delegation)
    lane.end("Build the widget", **_DROP)
    lane.resumed_at("widget", 2)
    lane.end("Build the widget", **_DROP)

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text and "ECONNRESET" in text
    assert len(lane.launches("widget")) == 3


def test_run_recorded_without_its_drops_is_taken_over(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    lane.forget_drop(delegation)
    _hand_over(lane, old, delegation)
    lane.end("Build the widget", **_DROP)
    lane.resumed_at("widget", 1)
    lane.end("Build the widget", "Built the widget.")

    assert "Built the widget." in lane.only_delivery()["text"]


@pytest.mark.parametrize("dropped", ["under-the-previous-gateway", "under-the-successor"])
def test_timeout_covers_all_gateways_and_resumes(lane, dropped):
    """The resumed run never ends by itself. It gets what is left of the time, not all of it again."""
    limit = 20
    old = lane.gateway()
    began = time.time()
    delegation = lane.dispatch(old, "Build the widget", timeout_seconds=limit)
    if dropped == "under-the-successor":
        _hand_over(lane, old, delegation)
    time.sleep(max(began + 10 - time.time(), 0))
    lane.end("Build the widget", **_DROP)
    lane.resumed_at("widget", 1)
    if dropped == "under-the-previous-gateway":
        _hand_over(lane, old, delegation)

    _wait_until(lane.chats, timeout=2 * limit)
    assert limit - 2 <= time.time() - began < limit + 7
    assert "timed out" in lane.only_delivery()["text"]
    assert len(lane.launches("widget")) == 2


def test_gateway_that_dies_while_it_waits_for_the_router_leaves_the_rest_to_its_successor(lane):
    old = lane.gateway(router_return_seconds=15)
    lane.dispatch(old, "Build the widget")
    lane.end("Build the widget", **_DROP)
    ended = time.time()
    time.sleep(6)
    new = lane.gateway(router_return_seconds=15)
    old.die()
    # A wait of the successor's own would start with its look for abandoned runs, some 10s after the end.
    assert 14 <= lane.resumed_at("widget", 1) - ended < 20
    lane.end("Build the widget", "Built the widget.")

    delivered = lane.only_delivery()
    assert delivered["gateway"] == new.pid
    assert "Built the widget." in delivered["text"]
    assert lane.launches("widget") == [("provider/model", False), ("provider/model", True)]


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_stop_command_ends_the_run(lane, taken_over):
    lane.configure(models=["provider/first", "provider/second"])
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    if taken_over:
        gateway = _hand_over(lane, gateway, delegation)
    stdout, = lane.workdir.glob(".hermes-lane/*/.hermes-harness.stdout")
    stdout.write_text(_printed(_failed(_COOLDOWN, errorStatus=429))["stdout"])  # alone, this starts the next model
    pid = lane._launched("widget")[0][0]
    assert gateway.call("interrupt_chat", chat="123") == 1

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text and "interrupted" in text
    assert get_process_start_time(pid) is None
    assert lane.launches("widget") == [("provider/first", False)]


def test_stop_command_ends_the_wait_of_a_run_that_was_taken_over(lane):
    old = lane.gateway()
    delegation = lane.dispatch(old, "Build the widget")
    new = _hand_over(lane, old, delegation, router_return_seconds=600)
    lane.end("Build the widget", **_DROP)
    assert new.call("interrupt_chat", chat="123") == 1

    text = lane.only_delivery()["text"]
    assert "verdict: failed" in text and "ECONNRESET" in text
    assert lane.launches("widget") == [("provider/model", False)]


@pytest.mark.parametrize("taken_over", [False, True], ids=["first-gateway", "successor"])
def test_run_somebody_stopped_is_not_resumed_even_if_it_lost_a_connection(lane, taken_over):
    gateway = lane.gateway()
    delegation = lane.dispatch(gateway, "Build the widget")
    if taken_over:
        gateway = _hand_over(lane, gateway, delegation)
    stdout, = lane.workdir.glob(".hermes-lane/*/.hermes-harness.stdout")
    stdout.write_text(_printed(_retried(_DROPPED))["stdout"])
    _wait_until(lane.host.entries)
    entry, = lane.host.entries()
    systemctl = lane.host.home.parent / "bin" / "systemctl"  # the stand-in, by its full path
    subprocess.run([systemctl, "stop", entry["systemd_unit"]], check=True)

    assert "verdict: failed" in lane.only_delivery()["text"]
    assert lane.launches("widget") == [("provider/model", False)]
