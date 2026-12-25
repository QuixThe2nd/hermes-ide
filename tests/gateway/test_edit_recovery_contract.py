"""Shared-contract parity for the progress-bubble edit-recovery rule.

``internal/editrecovery`` is the canonical Go statement of the rule that
``TurnRunner._edit_failure_outcome`` executes. Both sides assert the same bytes
of internal/editrecovery/testdata/outcomes.json, so the twins cannot drift;
production Python never runs the Go binary, like every other internal/* twin.
"""

import json
from pathlib import Path

import pytest

from gateway.run_turn_runner import TurnRunner

_SCENARIO_PATH = Path(__file__).resolve().parents[2] / "internal" / "editrecovery" / "testdata" / "outcomes.json"


def _load_table():
    return json.loads(_SCENARIO_PATH.read_text())


@pytest.mark.parametrize("case", _load_table()["cases"], ids=lambda c: c["name"])
def test_edit_failure_outcome_matches_shared_table(case):
    assert TurnRunner._edit_failure_outcome(
        success=case["success"],
        error_kind=case["error_kind"],
        retryable=case["retryable"],
        chat_level_not_found=case["chat_level_not_found"],
        repost_attempted=case["repost_attempted"],
    ) == case["outcome"]


def test_every_case_outcome_is_allowed():
    table = _load_table()
    allowed = {"none", "retry", "repost", "give_up"}
    for case in table["cases"]:
        assert case["outcome"] in allowed
    assert table["contract"]["not_found_kind"] == "not_found"
