"""Tests for the built-in /reframe, /sharpen and /s prompt-rewrite commands.

Covers the shared builders (agent.reframe_sharpen_prompt, the Python twin of the
Go canonical internal/promptrefine) and the registry wiring that makes all three
first-class commands on every surface — CLI, gateway messengers, and TUI.
"""

from agent.reframe_sharpen_prompt import (
    build_reframe_prompt,
    build_s_prompt,
    build_sharpen_prompt,
)


def _flat(text: str) -> str:
    """Collapse line wrapping so these assertions test the rules, not layout."""
    return " ".join(text.split())


class TestBuildReframePrompt:
    def test_description_is_included_verbatim(self):
        description = "a retry layer that hides flaky vendor imports behind a queue"
        assert description in build_reframe_prompt(description)

    def test_empty_description_infers_from_conversation(self):
        prompt = build_reframe_prompt("")
        assert "infer it from the current conversation context" in prompt
        # Whitespace-only behaves the same.
        assert "infer it from the current conversation context" in build_reframe_prompt("   ")

    def test_transform_only_never_executes(self):
        prompt = _flat(build_reframe_prompt("build an audit log"))
        assert "Transform only" in prompt
        assert "Do not execute the task" in prompt
        assert "Do not edit files" in prompt
        assert "ONE fenced block" in prompt

    def test_terms_are_ranked_with_citable_sources(self):
        prompt = _flat(build_reframe_prompt("a knowledge base for support replies"))
        assert "8 to 12 terms" in prompt
        assert "ranked by how much each would change what gets built" in prompt
        assert "Open every link and confirm" in prompt
        assert "Cut any citation you cannot confirm" in prompt

    def test_neighboring_fields_and_rewrite_close_the_notes(self):
        prompt = _flat(build_reframe_prompt("a knowledge base for support replies"))
        assert "neighboring fields" in prompt
        assert "where the analogy breaks" in prompt
        assert "should care about" in prompt
        # The rewritten description is the last step, after the borrowed terms.
        assert prompt.index("Rewrite their description") > prompt.index("neighboring fields")


class TestBuildSharpenPrompt:
    def test_prompt_is_included_verbatim(self):
        prompt = "review the migration plan for the billing database"
        assert prompt in build_sharpen_prompt(prompt)

    def test_empty_prompt_infers_from_conversation(self):
        assert "infer it from the current conversation context" in build_sharpen_prompt("")
        assert "infer it from the current conversation context" in build_sharpen_prompt("\t\n")

    def test_transform_only_never_executes(self):
        prompt = _flat(build_sharpen_prompt("x"))
        assert "Transform only" in prompt
        assert "Do not execute the task" in prompt
        assert "ONE fenced block" in prompt

    def test_four_questions_are_all_asked(self):
        prompt = _flat(build_sharpen_prompt("x"))
        assert "what a top professional" in prompt
        assert "rawest material" in prompt
        assert "specific methods and tools" in prompt
        assert "would show the result is right" in prompt

    def test_rewrite_prototypes_settled_choices(self):
        prompt = _flat(build_sharpen_prompt("x"))
        assert "deeper version of this task, not a bigger one" in prompt
        assert "prototype any choice an experiment can settle" in prompt
        assert "recommend" in prompt
        assert "preference choices" in prompt


class TestBuildSPrompt:
    def test_combined_runs_reframe_then_sharpen_in_order(self):
        prompt = _flat(build_s_prompt("a queue that deduplicates inbound webhooks"))
        assert prompt.index("REFRAME") < prompt.index("SHARPEN")
        assert "REFRAMED description" in prompt
        assert prompt.index("a queue that deduplicates inbound webhooks") < prompt.index("PHASE 1")

    def test_combined_ends_with_the_sharpened_prompt(self):
        prompt = _flat(build_s_prompt("x"))
        assert "final sharpened prompt" in prompt
        assert "ready to paste" in prompt

    def test_combined_is_transform_only_and_infers(self):
        prompt = _flat(build_s_prompt(""))
        assert "Transform only" in prompt
        assert "infer it from the current conversation context" in prompt


class TestReframeSharpenRegistryWiring:
    def test_all_three_commands_and_the_alias_resolve(self):
        from hermes_cli.commands import resolve_command

        for name in ("reframe", "sharpen", "s"):
            cmd = resolve_command(name)
            assert cmd is not None and cmd.name == name
        assert resolve_command("reframe-sharpen").name == "s"

    def test_commands_reach_gateway_dispatch(self):
        from hermes_cli.commands import GATEWAY_KNOWN_COMMANDS, resolve_command

        for name in ("reframe", "sharpen", "s"):
            assert not resolve_command(name).cli_only
            assert name in GATEWAY_KNOWN_COMMANDS
