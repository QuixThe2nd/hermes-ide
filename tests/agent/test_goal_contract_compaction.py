"""Compaction keeps the goal-contract limits a user typed and never passes off a model's as theirs.

Goal continuations are ``role=user`` rows that mix the user's goal and extra criteria with contract
fields. An auxiliary model may have drafted those: once compacted, a drafted "stop and ask" field was
recorded as a binding user constraint, even after the user said to stop asking. With ``/goal`` a field
is the user's own, and the continuation can be the only row that carries it.
"""

import json
import shutil
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import ContextCompressor
from gateway.run_goal_auto import GatewayGoalAutoMixin
from hermes_cli import goals

_DRAFTED = goals.GoalContract(
    outcome="DRAFTED-OUTCOME", verification="DRAFTED-CHECK", constraints="DRAFTED-CONSTRAINT",
    boundaries="DRAFTED-BOUNDARY", stop_when="DRAFTED-STOP: request approval before provisioning",
)
_USER_WORDS = (
    "never delete /srv/backups",  # typed in the task
    "leave the billing database alone",  # typed through /subgoal, so it exists only inside continuations
    "yes stop asking",
)
_helper_required = pytest.mark.skipif(shutil.which("go") is None, reason="internal/goalcontract cannot be built")


@pytest.fixture(params=[pytest.param(True, marks=_helper_required), False], ids=["helper", "no-helper"])
def helper(request, monkeypatch) -> bool:
    """Whether internal/goalcontract can run; without it drafted fields stay, but only marked as drafted."""
    if not request.param:
        monkeypatch.setattr("gateway.gobuild.HelperBinary.get", lambda self: None)
    return request.param


def _continuation(goal: str = "move the app to the server", contract: goals.GoalContract = _DRAFTED) -> str:
    goals._DB_CACHE.clear()
    manager = goals.GoalManager("goal-contract-compaction")
    manager.set(goal, contract=contract)
    manager.add_subgoal("leave the billing database alone")
    return manager.next_continuation_prompt() or ""


def _compact(rows: list[str], **llm) -> tuple[str, str]:
    """Compact user ``rows``; returns (prompt sent to the summarizer, summary left in the transcript)."""
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "hi"}]
    for row in rows:
        messages += [{"role": "assistant", "content": "working"}, {"role": "user", "content": row}]
    messages += [{"role": "assistant", "content": "log line\n" * 12_000}, {"role": "user", "content": "status?"}]
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        compressor = ContextCompressor(model="test/model", protect_first_n=1, protect_last_n=1, quiet_mode=True)
    with patch("agent.context_compressor.call_llm", **llm) as call:
        result = compressor.compress(messages, force=True)
    assert len(result) < len(messages)
    return call.call_args.kwargs["messages"][0]["content"], "\n".join(str(m["content"]) for m in result)


_SUMMARY_OK = {"return_value": MagicMock(choices=[MagicMock(message=MagicMock(content="## Goal\nmove the app"))])}
_SUMMARY_DOWN = {"side_effect": RuntimeError("no provider")}


_both_paths = pytest.mark.parametrize("llm", [_SUMMARY_OK, _SUMMARY_DOWN], ids=["summarized", "fallback"])


@_helper_required
@_both_paths
@pytest.mark.parametrize("lead", ["", "[Quix] ", "one more thing\n\n"], ids=["bare", "sender", "merged"])
def test_drafted_contract_is_not_attributed_to_the_user(lead, llm):
    prompt, summary = _compact(
        ["move the app to the server, never delete /srv/backups", lead + _continuation(), "yes stop asking"], **llm,
    )

    for text in (prompt, summary):
        assert "DRAFTED-" not in text
        for words in _USER_WORDS:
            assert words in text


@_both_paths
@pytest.mark.parametrize("padding", ["", " step" * 1_500], ids=["short-goal", "goal-over-message-cap"])
def test_typed_contract_fields_survive(padding, llm, helper):
    goal, contract = goals.parse_contract(
        f"move the app to the server{padding}\nconstraints: never delete /srv/backups\nstop when: a dump fails"
    )
    prompt, summary = _compact([goal, _continuation(goal, contract), "go"], **llm)

    for text in (prompt, summary):
        for limit in ("never delete /srv/backups", "a dump fails"):
            assert limit in text
            assert f"({goals.ORIGIN_TYPED}): {limit}" in text


@_both_paths
def test_mixed_contract_keeps_only_the_typed_field_as_the_users(llm, helper):
    goal, contract = GatewayGoalAutoMixin()._auto_goal_contract(
        "move the app to the server\nstop when: a dump fails", {"contract_draft": _DRAFTED.to_dict()},
    )
    for text in _compact([goal, _continuation(goal, contract), "go"], **llm):
        assert "a dump fails" in text
        assert f"({goals.ORIGIN_TYPED}): a dump fails" in text
        marked = text.count(f"({goals.ORIGIN_DRAFTED}): DRAFTED-")
        assert text.count("DRAFTED-") == (0 if helper else marked)


def _stored_before_origins() -> str:
    """Continuation of a goal whose stored row says nothing about who wrote its contract."""
    stored = json.loads(goals.GoalState("move the app", contract=goals.GoalContract(stop_when="a dump fails")).to_json())
    stored["contract"].pop("user_fields", None)
    goals._DB_CACHE.clear()
    goals.save_goal("stored-before-origins", goals.GoalState.from_json(json.dumps(stored)))
    return goals.GoalManager("stored-before-origins").next_continuation_prompt() or ""


def _sent_before_origins() -> str:
    """Continuation row already in the transcript when origins were introduced."""
    return goals.CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(
        goal="move the app", contract_block="- Stop when blocked: a dump fails",
    )


@_both_paths
@pytest.mark.parametrize("continuation", [_stored_before_origins, _sent_before_origins])
def test_contract_of_unknown_origin_is_kept_and_marked(continuation, llm, helper):
    row = continuation()
    prompt, summary = _compact(["move the app", row, "go"], **llm)

    for text in (prompt, summary):
        assert "a dump fails" in text
        assert f"({goals.ORIGIN_TYPED}): a dump fails" not in text
        # The whole line: the instructions around it name the mark too.
        assert next(line for line in goals.drop_drafted_contract(row).splitlines() if goals.ORIGIN_UNKNOWN in line) in text


def test_broken_helper_loses_nothing(monkeypatch):
    monkeypatch.setattr("gateway.gobuild.HelperBinary.get", lambda self: shutil.which("false"))
    _, contract = goals.parse_contract("move the app\nstop when: a dump fails")

    assert f"({goals.ORIGIN_TYPED}): a dump fails" in goals.drop_drafted_contract(_continuation(contract=contract))


def test_contract_wording_typed_by_the_user_is_kept():
    typed = "Completion contract:\n- Stop when blocked: anything needs root\n\nContinue working toward the outcome above."
    prompt, summary = _compact(["deploy it", typed, "go"], **_SUMMARY_OK)

    assert "anything needs root" in prompt
    assert "anything needs root" in summary
