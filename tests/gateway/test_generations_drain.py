"""Contract: the Python drain decisions replay the table the Go twin replays.

``internal/generations/drain.go`` is the canonical statement, ``drain_test.go``
runs the same ``testdata/drain-cases.json`` against it.
"""

import json
from pathlib import Path

import pytest

from gateway.generations import (
    AttachedGeneration, Generation, GenerationArray, RoutingState,
    drain_placement, handoff_barred, handoff_holder, route_choice, taker_expected,
)

_TABLE = json.loads((
    Path(__file__).resolve().parents[2]
    / "internal" / "generations" / "testdata" / "drain-cases.json"
).read_text())


@pytest.mark.parametrize("case", _TABLE["arrays"], ids=lambda case: case["name"])
def test_newer_generation(case):
    array = GenerationArray(Generation(**row) for row in case["generations"])
    newer = array.newer_than(case["me"])
    assert (newer.pid if newer else 0) == case["newer"]
    state = case.get("state", {})
    assert taker_expected(
        array, case["me"], restarting=not state.get("plain_shutdown", False),
        successor_started=state.get("successor_started", False),
        successor_spawning=state.get("successor_spawning", False),
    ) is case["taker"]


def _routing_state(case):
    return RoutingState(
        attached=tuple(
            AttachedGeneration(row["id"], row.get("pid", 0), row.get("start_time", 0),
                               row.get("home", ""))
            for row in case["attached"]),
        owners=case.get("owners", {}))


@pytest.mark.parametrize("case", _TABLE["handoffs"], ids=lambda case: case["name"])
def test_handed_over_work_never_moves_back(case):
    state = _routing_state(case)
    barred = handoff_barred(
        state, "s", case.get("trail", ()), case["start_time"], case["home"])
    assert barred == case["barred"]
    assert (route_choice(state, "s", excluded=barred) or "") == case["receiver"]


@pytest.mark.parametrize("case", _TABLE["holders"], ids=lambda case: case["name"])
def test_a_handed_over_event_has_one_holder(case):
    holder = handoff_holder(_routing_state(case), case["sender"], case["target_pid"])
    assert (holder.generation_id if holder else "") == case["holder"]


def test_placement():
    for case in _TABLE["placements"]:
        facts = {key: case[key] for key in ("stored", "internal", "queued")}
        assert drain_placement(**facts) == case["placement"], facts
