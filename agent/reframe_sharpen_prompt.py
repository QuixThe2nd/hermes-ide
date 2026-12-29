"""``/reframe``, ``/sharpen`` and ``/s`` — build the prompt-rewrite turns.

Python twin of the Go canonical ``internal/promptrefine``, the same arrangement
as ``hermes_cli/modelcmd.py``: repo deployments (pip, docker) carry no Go
toolchain, so the runtime calls the twin. Go holds the full crafted prose; the
twin carries the same rules compactly. Adapted from the pstack skills
``reframe`` and ``sharpen`` (poteto):
https://github.com/cursor/plugins/tree/main/pstack/skills

Every surface feeds these builders to the agent as a normal turn (the ``/plan``
and ``/learn`` pattern), so the system prompt and history stay untouched
(prompt-cache safe). All three transform only: notes plus a rewritten prompt,
never execution of the task itself.
"""

from __future__ import annotations

_TRANSFORM_ONLY = """\
Transform only — this turn rewrites words; it does not do the work.
- Do not execute the task described. Do not edit files, run mutating commands, commit, push, or start any external action.
- Inspect the operator's description and, when the conversation carries it, their code and files with read-only tools only.
- The deliverable is notes plus a rewritten prompt or description: text in this reply.
- End with the rewritten text in ONE fenced block, clearly labelled and ready to paste.
"""

_REFRAME = """\
If their description could name more than one problem, first list the two or
three problems it could be, each with the one term that names it and the sign
that would tell it apart from the others. Then teach the words for the most
likely one and say why you picked it.

1. Give 8 to 12 terms, ranked by how much each would change what gets built.
   For each: the word; its meaning in one plain sentence; the part of their
   description it names; one real project, paper, or system that uses it that
   way, with a link; what it lets them ask an agent for. Open every link and
   confirm it uses the term that way. Cut any citation you cannot confirm.
2. Pick 2 or 3 neighboring fields that solved the same shape of problem under
   other names: what carries over, where the analogy breaks, which terms come
   back.
3. Name what they did not mention but should care about.
4. Rewrite their description with the new words, keeping their intent and
   constraints. Change the vocabulary, not the goal.

No padding. No table of contents, no closing summary.
"""

_SHARPEN = """\
I want a deeper version of this task, not a bigger one. Depth is the work a top
professional would recognize as the real work; bigger is more scope.

Before rewriting the prompt, do four things:
1. Say what a top professional in this field would do here that I am not asking for.
2. Name the rawest material they would start from instead of what has already been digested for me.
3. Name the specific methods and tools they would use.
4. Say what, other than you or me, would show the result is right: the observation, measurement, test, or artifact that would prove it.

Then rewrite my prompt to ask for exactly that: that professional work, the
rawest material, those methods and tools, and that independent proof. Ask the
agent to prototype any choice an experiment can settle and recommend an option
based on what it observed. Leave product or preference choices that no
experiment can settle for me to make. Deeper, not bigger: add no scope the
original task did not need.
"""

_S = """\
Run two phases in one turn, on the same input, in this order.

PHASE 1 — REFRAME the description: teach the expert words for what they are
building.
{reframe}
PHASE 2 — SHARPEN the REFRAMED description, not the original: deeper, not
bigger.
{sharpen}
OUTPUT — keep the reply tight and free of padding or duplicate sections. Merge
overlapping points. The final block is the final sharpened prompt in ONE fenced
block, ready to paste.
"""


def _subject(command: str, noun: str, text: str) -> str:
    text = (text or "").strip()
    if text:
        return f"The operator's {noun}, verbatim:\n\n{text}\n\n"
    return (
        f"No {noun} was given with /{command} — infer it from the current "
        "conversation context (the work we have been discussing or working "
        "toward). If the conversation does not imply one, ask exactly one clarifying question and stop.\n\n"
    )


def build_reframe_prompt(description: str = "") -> str:
    """Teach the expert words for what the operator is building, then rewrite it."""
    return (
        "[/reframe — teach the expert words, then rewrite]\n\n"
        + _TRANSFORM_ONLY + "\n" + _subject("reframe", "description", description)
        + _REFRAME
    )


def build_sharpen_prompt(prompt: str = "") -> str:
    """Make a task deeper, not bigger, then rewrite the prompt."""
    return (
        "[/sharpen — deeper, not bigger]\n\n"
        + _TRANSFORM_ONLY + "\n" + _subject("sharpen", "prompt", prompt)
        + _SHARPEN
    )


def build_s_prompt(prompt: str = "") -> str:
    """Reframe the input first, then sharpen the reframed description, in one turn."""
    return (
        "[/s — reframe first, then sharpen]\n\n"
        + _TRANSFORM_ONLY + "\n" + _subject("s", "prompt or description", prompt)
        + _S.format(reframe=_REFRAME, sharpen=_SHARPEN)
    )
