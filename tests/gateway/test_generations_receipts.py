"""Contract: the Python receipt-ledger twin replays the shared table.

``internal/generations/receipts.go`` (Go) is the canonical delivery-receipt
ledger; ``gateway/generations_receipts.py`` is the twin the hub runtime
executes. This test replays every scenario of the shared table
(``internal/generations/testdata/receipt-cases.json``) against the Python
twin — the same replay ``receipts_test.go`` runs against the Go core, so
a table edit can never silently diverge between the twins.
"""

import json
from pathlib import Path

import pytest

from gateway.generations_receipts import (
    DeliveryLedger, OfferLedger, completion_offer, event_identity,
)

_TABLES = Path(__file__).resolve().parents[2] / "internal" / "generations" / "testdata"


def _load_cases(name):
    doc = json.loads((_TABLES / name).read_text())
    cases = doc.get("cases") or []
    assert cases, "shared receipt table is empty"
    return cases


def _replay(case):
    ledger = DeliveryLedger(max_per_session=int(case["capacity"]))
    for index, op in enumerate(case["ops"]):
        kind = op.get("op")
        if kind == "record":
            identity = (op["kind"], op["value"])
            if op["expect"] == "ok":
                ledger.record(op["session"], op["version"], op["recipient"], identity)
            elif op["expect"] == "conflict":
                with pytest.raises(ValueError):
                    ledger.record(op["session"], op["version"], op["recipient"], identity)
            else:
                raise AssertionError(f"op {index}: unknown record expectation {op['expect']!r}")
        elif kind == "confirm":
            entry, is_new = ledger.confirm(op["session"], op["version"], op["recipient"])
            assert is_new == op["new"], f"op {index} confirm: new={is_new}, want {op['new']}"
            assert (entry is not None) == op["new"], f"op {index} confirm: entry/new mismatch"
        elif kind == "consume":
            entry = ledger.consume(op["session"], op["version"])
            assert (entry is not None) == op["found"], f"op {index} consume: found mismatch"
        elif kind == "matches":
            got = ledger.matches(
                op["session"], op["version"], op["recipient"], (op["kind"], op["value"]))
            assert got == op["expect"], f"op {index} matches: got {got}, want {op['expect']}"
        elif kind == "find_identity":
            got = ledger.find_identity(op["session"], (op["kind"], op["value"]))
            want = [tuple(pair) for pair in op["expect"]]
            assert got == want, f"op {index} find_identity: got {got}, want {want}"
        elif kind == "len":
            got = ledger.session_len(op["session"])
            assert got == op["expect"], f"op {index} len: got {got}, want {op['expect']}"
        else:
            raise AssertionError(f"op {index}: unknown op {kind!r}")


@pytest.mark.parametrize("case", _load_cases("receipt-cases.json"), ids=lambda case: case["name"])
def test_twin_replays_shared_table(case):
    _replay(case)


@pytest.mark.parametrize("case", _load_cases("offer-cases.json"), ids=lambda case: case["name"])
def test_offer_twin_replays_shared_table(case):
    ledger = OfferLedger(case["capacity"])
    for index, op in enumerate(case["ops"]):
        if op["op"] == "take":
            ledger.take(op["offer"], op["holder"])
        else:
            want = op.get("holder", "") if op["stands"] else None
            assert ledger.holder(op["offer"], op["attached"]) == want, f"op {index}"


@pytest.mark.parametrize("case", _load_cases("identity-cases.json"), ids=lambda case: case["name"])
def test_identity_twin_replays_shared_table(case):
    event, later = ({"event": case[key]} for key in ("event", "later"))
    assert event_identity(event) == (case["kind"], case["value"])
    offer = completion_offer("s", event)
    assert (offer is not None and offer == completion_offer("s", later)) == case["repeats"]


def test_ledger_rejects_non_positive_capacity():
    with pytest.raises(ValueError):
        DeliveryLedger(max_per_session=0)


def test_eviction_keeps_stamp_order_and_confirmation():
    ledger = DeliveryLedger(max_per_session=3)
    for version in range(1, 6):
        ledger.record("s", version, "A", ("message_id", "m"))
    entry, is_new = ledger.confirm("s", 4, "A")
    assert is_new and entry is not None
    found = ledger.find_identity("s", ("message_id", "m"))
    assert [version for version, _recipient in found] == [3, 4, 5]
    survivors = {version: confirmed for version, confirmed in
                 ((e.version, e.confirmed) for e in ledger._sessions["s"].values())}
    assert survivors == {3: False, 4: True, 5: False}
