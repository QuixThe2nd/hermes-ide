"""Compaction never presents a goal's model-drafted contract as the user's words.

Goal continuations are ``role=user`` rows that mix the user's goal and extra criteria with contract
fields an auxiliary model drafted. Once compacted, a drafted "stop and ask" field was recorded as a
binding user constraint, even after the user said to stop asking.
"""

from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import ContextCompressor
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


def _continuation() -> str:
    goals._DB_CACHE.clear()
    manager = goals.GoalManager("goal-contract-compaction")
    manager.set("move the app to the server", contract=_DRAFTED)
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


@pytest.mark.parametrize("llm", [_SUMMARY_OK, _SUMMARY_DOWN], ids=["summarized", "fallback"])
@pytest.mark.parametrize("lead", ["", "[Quix] ", "one more thing\n\n"], ids=["bare", "sender", "merged"])
def test_drafted_contract_is_not_attributed_to_the_user(lead, llm):
    prompt, summary = _compact(
        ["move the app to the server, never delete /srv/backups", lead + _continuation(), "yes stop asking"], **llm,
    )

    for text in (prompt, summary):
        assert "DRAFTED-" not in text
        for words in _USER_WORDS:
            assert words in text


def test_contract_wording_typed_by_the_user_is_kept():
    typed = "Completion contract:\n- Stop when blocked: anything needs root\n\nContinue working toward the outcome above."
    prompt, summary = _compact(["deploy it", typed, "go"], **_SUMMARY_OK)

    assert "anything needs root" in prompt
    assert "anything needs root" in summary
