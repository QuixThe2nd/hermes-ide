"""MemoryManager strips slash-skill scaffolding for every provider.

When a user invokes a /skill or /bundle, Hermes expands the turn into a
model-facing message that embeds the full skill body. Feeding that verbatim to
memory providers pollutes their stores/embeddings with prompt scaffolding
instead of what the user actually asked. The strip lives once in MemoryManager
so it covers the whole provider fan-out — not per backend.

See: agent.skill_commands.extract_user_instruction_from_skill_message and
MemoryManager._strip_skill_scaffolding.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.memory_manager import (
    GOAL_CONTINUATION_MEMORY_MARKER,
    MemoryManager,
    goal_continuation_memory_user_content,
)
from agent.memory_provider import MemoryProvider
from agent.skill_commands import extract_user_instruction_from_skill_message
from gateway.context_injection_labels import classify_user_message_injection
from hermes_cli.goals import (
    CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE,
    CONTINUATION_PROMPT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
)


_SINGLE_SKILL_TURN = (
    '[IMPORTANT: The user has invoked the "skill-creator" skill, indicating they want '
    "you to follow its instructions. The full skill content is loaded below.]\n\n"
    "# Skill Creator\n\n"
    "Large skill body that must not be searched or embedded.\n\n"
    "The user has provided the following instruction alongside the skill invocation: "
    "make a skill for release triage"
)

_BUNDLE_TURN = (
    '[IMPORTANT: The user has invoked the "backend-dev" skill bundle, '
    "loading 2 skills together. Treat every skill below as active guidance for this turn.]\n\n"
    "Bundle: backend-dev\n"
    "Skills loaded: test-driven-development, code-review\n\n"
    "User instruction: fix the failing retrieval test\n\n"
    '[Loaded as part of the "backend-dev" skill bundle.]\n\n'
    "Large bundled skill body that must not be searched or embedded."
)

_BARE_SKILL_TURN = (
    '[IMPORTANT: The user has invoked the "skill-creator" skill, indicating they want '
    "you to follow its instructions. The full skill content is loaded below.]\n\n"
    "# Skill Creator\n\n"
    "Large skill body, no user instruction."
)

_BARE_GOAL_TURN = CONTINUATION_PROMPT_TEMPLATE.format(goal="ship it")

_CONTRACT_GOAL_TURN = CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(
    goal="ship it", contract_block="- Outcome: done"
)

_GATE_FAILED_GOAL_TURN = CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE.format(
    goal="ship it", command="make test", exit_code=1,
    attempt=1, max_retries=3, output="boom",
)


class _RecordingProvider(MemoryProvider):
    """Captures exactly what user text each fan-out method received."""

    _name = "recording"

    def __init__(self):
        self.prefetched = []
        self.queued = []
        self.synced = []

    @property
    def name(self) -> str:
        return self._name

    def initialize(self, session_id: str = "", **kwargs) -> None:
        pass

    def is_available(self) -> bool:
        return True

    def system_prompt_block(self) -> str:
        return ""

    def prefetch(self, query, *, session_id: str = "") -> str:
        self.prefetched.append(query)
        return ""

    def queue_prefetch(self, query, *, session_id: str = "") -> None:
        self.queued.append(query)

    def sync_turn(self, user_content, assistant_content, *, session_id: str = "", messages=None) -> None:
        self.synced.append((user_content, assistant_content))

    def get_tool_schemas(self):
        return []


def _manager_with_recorder():
    mgr = MemoryManager()
    provider = _RecordingProvider()
    mgr.add_provider(provider)
    return mgr, provider


class TestExtractUserInstruction:
    def test_non_string_returns_none(self):
        assert extract_user_instruction_from_skill_message(None) is None
        assert extract_user_instruction_from_skill_message(123) is None
        assert extract_user_instruction_from_skill_message([{"text": "hi"}]) is None



    def test_bundle_with_instruction(self):
        assert (
            extract_user_instruction_from_skill_message(_BUNDLE_TURN)
            == "fix the failing retrieval test"
        )




class TestMemoryManagerStripsScaffolding:

    def test_prefetch_all_skips_bare_skill(self):
        mgr, provider = _manager_with_recorder()
        result = mgr.prefetch_all(_BARE_SKILL_TURN)
        assert result == ""
        assert provider.prefetched == []

    def test_queue_prefetch_all_strips_bundle(self):
        mgr, provider = _manager_with_recorder()
        mgr.queue_prefetch_all(_BUNDLE_TURN)
        mgr.flush_pending(timeout=5.0)
        assert provider.queued == ["fix the failing retrieval test"]



    def test_sync_all_skips_bare_skill(self):
        mgr, provider = _manager_with_recorder()
        mgr.sync_all(_BARE_SKILL_TURN, "Done.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == []


_DISCORD_BLOCK = (
    "[Triggering message id: `{msg_id}` — use as "
    "`message_id` for reply/react/pin via the discord tools.]\n\n"
)


def _discord_sender_wrap(body: str, msg_id: str = "123456", name: str = "bob") -> str:
    return _DISCORD_BLOCK.format(msg_id=msg_id) + f"[{name}] {body}"


class TestMemoryManagerGatewayThenSkillComposition:
    """Gateway scaffolding is stripped before skill extraction; the two
    normalizations compose at the shared MemoryManager boundary."""

    def test_prefetch_all_strips_gateway_then_extracts_skill(self):
        mgr, provider = _manager_with_recorder()
        wrapped = _discord_sender_wrap(_SINGLE_SKILL_TURN)
        mgr.prefetch_all(wrapped)
        assert provider.prefetched == ["make a skill for release triage"]

    def test_queue_prefetch_all_strips_gateway_before_provider(self):
        mgr, provider = _manager_with_recorder()
        query = "what did we decide about the postgres migration?"
        mgr.queue_prefetch_all(_discord_sender_wrap(query))
        mgr.flush_pending(timeout=5.0)
        assert provider.queued == [query]

    def test_sync_all_strips_gateway_before_provider(self):
        mgr, provider = _manager_with_recorder()
        query = "what did we decide about the postgres migration?"
        mgr.sync_all(_discord_sender_wrap(query), "We decided to defer.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(query, "We decided to defer.")]

    def test_standalone_bare_label_skill_turn_preserves_label(self):
        # No trusted anchor: the bare label is preserved byte-for-byte, and
        # because it now leads the text, the skill extractor's startswith
        # match no longer fires — the turn passes through verbatim. That is
        # the accepted preserve-direction trade-off; every real gateway
        # flow (Discord block anchor, Slack envelope form) still strips
        # first, so extraction works where the scaffolding is provenance-
        # trusted.
        mgr, provider = _manager_with_recorder()
        text = "[bob] " + _SINGLE_SKILL_TURN
        mgr.sync_all(text, "Done.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(text, "Done.")]

class TestMemoryManagerGoalContinuationMarker:
    """Goal-loop continuation prompts must not reach memory providers as the
    user's words: sync_all substitutes a fixed neutral marker for the whole
    template, leaves the assistant content alone, and never rewrites typed
    messages — including ones that merely mention the goal phrase mid-text."""

    def test_sync_all_marks_bare_continuation_template(self):
        mgr, provider = _manager_with_recorder()
        mgr.sync_all(_BARE_GOAL_TURN, "Done.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(GOAL_CONTINUATION_MEMORY_MARKER, "Done.")]

    def test_sync_all_marks_sender_wrapped_contract_template(self):
        # Shared multi-user session without the Discord triggering block: the
        # sender wrapper survives strip_gateway_scaffolding, and the goal
        # anchor tolerates exactly one leading "[label] " wrapper.
        mgr, provider = _manager_with_recorder()
        mgr.sync_all(f"[bob] {_CONTRACT_GOAL_TURN}", "Done.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(GOAL_CONTINUATION_MEMORY_MARKER, "Done.")]

    def test_sync_all_marks_gate_failed_template(self):
        mgr, provider = _manager_with_recorder()
        mgr.sync_all(_GATE_FAILED_GOAL_TURN, "Retrying.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(GOAL_CONTINUATION_MEMORY_MARKER, "Retrying.")]

    def test_sync_all_keeps_mid_text_goal_mention_verbatim(self):
        mgr, provider = _manager_with_recorder()
        text = "todos: pick up [Continuing toward your standing goal] items tomorrow"
        mgr.sync_all(text, "Sure.")
        mgr.flush_pending(timeout=5.0)
        assert provider.synced == [(text, "Sure.")]


_SYNC_TABLE = Path(__file__).resolve().parents[2] / "internal" / "memorysync" / "testdata" / "sync_cases.json"


def _sync_table():
    return json.loads(_SYNC_TABLE.read_text(encoding="utf-8"))


class TestGoalContinuationMarkerGoContract:
    """The memory-boundary substitution is pinned against the shared table
    (internal/memorysync/testdata/sync_cases.json) from BOTH sides: the
    Python decision and — when a Go toolchain exists — the built
    cmd/memorysync binary. Production Python never shells out to the binary."""

    def test_marker_matches_shared_table(self):
        assert GOAL_CONTINUATION_MEMORY_MARKER == _sync_table()["marker"]

    @pytest.mark.parametrize("case", _sync_table()["cases"], ids=lambda c: c["name"])
    def test_python_decision_matches_shared_table(self, case):
        kind, _ = classify_user_message_injection(case["text"])
        assert kind == (case["kind"] or None)
        assert goal_continuation_memory_user_content(case["text"]) == case["expect"]

    def test_go_binary_replays_shared_table(self, tmp_path):
        if shutil.which("go") is None:
            pytest.skip("no Go toolchain")
        binary = tmp_path / "memorysync"
        build = subprocess.run(
            ["go", "build", "-o", str(binary), "./cmd/memorysync"],
            cwd=_SYNC_TABLE.parent.parent, capture_output=True, text=True, timeout=300,
        )
        assert build.returncode == 0, build.stderr
        for case in _sync_table()["cases"]:
            run = subprocess.run(
                [str(binary)],
                input=json.dumps({"op": "sync_user_content", "text": case["text"], "kind": case["kind"]}),
                capture_output=True, text=True, timeout=60,
            )
            assert run.returncode == 0, run.stderr
            assert json.loads(run.stdout) == {"user_content": case["expect"]}, case["name"]

