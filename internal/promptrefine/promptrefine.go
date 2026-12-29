// Package promptrefine is the canonical pure-logic core of the /reframe,
// /sharpen and /s slash commands: the three prompt builders every surface
// feeds to the agent as a normal turn (the /plan and /learn pattern), so the
// system prompt and conversation history stay untouched (prompt-cache safe).
//
// No engine, no tool schema, no config key: like /plan, a command only enriches
// the next user turn. That keeps the model-tool schema unchanged (the narrow
// waist of the footprint ladder) and works identically on local, Docker, and
// remote backends.
//
// Adapted from the pstack skills
// https://github.com/cursor/plugins/tree/main/pstack/skills/reframe and
// https://github.com/cursor/plugins/tree/main/pstack/skills/sharpen (poteto):
// the reframe walk (name the competing problems, rank 8-12 expert terms with
// citable prior art, borrow from neighboring fields, rewrite the description)
// and the sharpen walk (what a professional would do, the rawest material, the
// methods, the independent proof).
//
// agent/reframe_sharpen_prompt.py is the Python twin the runtime calls — repo
// deployments (pip, docker) carry no Go toolchain, the same arrangement as
// internal/modelcmd and internal/servingidentity. This package holds the full
// crafted prose; the twin carries the same rules in compact form.
package promptrefine

import (
	"fmt"
	"strings"
)

// Transform-only contract shared by all three commands: the reply rewrites
// words, it never performs the work it is rewriting.
const transformOnly = `Transform only — this turn rewrites words; it does not do the work.

- Do not execute the task described. Do not edit files, run mutating commands,
  commit, push, or start any external action.
- Inspect the operator's description and, when the conversation carries it,
  their code and files with read-only tools only.
- The deliverable is notes plus a rewritten prompt or description: text in this
  reply.
- End with the rewritten text in ONE fenced block, clearly labelled and ready
  to paste.
`

// The reframe walk, in the source skill's order: disambiguate the problem,
// teach ranked terms with confirmed prior art, borrow from neighboring fields,
// name the blind spots, then rewrite.
const reframeNotes = `If their description could name more than one problem, first list the two or
three problems it could be, each with the one term that names it and the sign
that would tell it apart from the others. Then teach the words for the most
likely one and say why you picked it.

Work from their own description, code, and files, not from a summary of them.
A term earns its place only if renaming the problem with it would change what
someone builds; drop vocabulary that only sounds impressive.

1. Give 8 to 12 terms, ranked by how much each would change what gets built.
   Rank for impact on the build, not for how common the word is. For each term
   give:
   - the word,
   - its meaning in one plain sentence,
   - the part of their description it names,
   - one real project, paper, or system that uses it that way, with a link,
   - what it lets them ask an agent for.
   Open every link and confirm it uses the term that way. Cut any citation you
   cannot confirm — never invent one.

2. Pick 2 or 3 neighboring fields that solved the same shape of problem under
   other names. For each: what carries over, where the analogy breaks, and
   which terms come back. Use the borrowed name as a lens for a better
   question, not as a relabel of the whole project.

3. Name what they did not mention but should care about.

4. Rewrite their description with the new words. Keep their intent and
   constraints; change the vocabulary, not the goal. A rewrite that silently
   drops a constraint is wrong, however good the new words sound.

Output shape: the competing problems if any, the ranked terms, the borrowed
fields, the blind spots, then the rewritten description in one fenced block.
No padding. Short sentences. No table of contents, no closing summary.`

// The sharpen walk: depth is the professional's actual work, not more scope.
const sharpenNotes = `I want a deeper version of this task, not a bigger one. Depth is the work a
top professional would recognize as the real work; bigger is more scope, more
surface, more of the same thing. A bigger version adds deliverables nobody
asked for. A deeper version changes what the work is: the material it starts
from, the method it uses, and the proof that settles it.

Before rewriting the prompt, do four things:
1. Say what a top professional in this field would do here that I am not asking
   for.
2. Name the rawest material they would start from instead of what has already
   been digested for me.
3. Name the specific methods and tools they would use.
4. Say what, other than you or me, would show the result is right: the
   observation, measurement, test, or artifact that would prove it. "It looks
   right" is not proof; a named observation is.

Then rewrite my prompt to ask for exactly that. The rewritten prompt must:
- ask for the professional work named above, not more scope,
- start from the rawest material,
- name the methods and tools,
- require the independent proof named in step 4.

Have the rewritten prompt ask the agent to prototype any choice an experiment
can settle and recommend an option based on what it observed. Leave product or
preference choices that no experiment can settle for me to make.

Do not restate the four answers as a checklist before the rewrite; they are the
reasoning behind it, and the rewrite is the deliverable.

Output shape: the four answers briefly, then the rewritten prompt in one fenced
block. Deeper, not bigger: add no phases, checklists, or deliverables the
original task did not need.`

// The combined walk runs reframe first and sharpens the REFRAMED description,
// so the second phase inherits the first phase's vocabulary.
const sOutline = `Run two phases in one turn, on the same input, in this order.

PHASE 1 — REFRAME the description: teach the expert words for what they are
building.
%s
PHASE 2 — SHARPEN the REFRAMED description, not the original: deeper, not
bigger.
%s
OUTPUT — keep the reply tight and free of padding or duplicate sections. Merge
overlapping points. The final block is the final sharpened prompt in ONE fenced
block, ready to paste.`

// subject renders the operator's input verbatim, or the inference contract for
// an empty command argument (same contract as build_plan_prompt).
func subject(command, noun, input string) string {
	if text := strings.TrimSpace(input); text != "" {
		return fmt.Sprintf("The operator's %s, verbatim:\n\n%s\n\n", noun, text)
	}
	return fmt.Sprintf(
		"No %s was given with /%s — infer it from the current conversation "+
			"context (the work we have been discussing or working toward). If the "+
			"conversation does not imply one, ask exactly one clarifying question "+
			"and stop.\n\n",
		noun, command,
	)
}

// BuildReframePrompt teaches the expert words for what the operator is
// building, then rewrites their description with them. Empty input infers the
// description from conversation context.
func BuildReframePrompt(input string) string {
	return "[/reframe — teach the expert words, then rewrite]\n\n" +
		transformOnly + "\n" +
		subject("reframe", "description", input) +
		reframeNotes
}

// BuildSharpenPrompt makes a task deeper, not bigger, then rewrites the
// prompt. Empty input infers the task from conversation context.
func BuildSharpenPrompt(input string) string {
	return "[/sharpen — deeper, not bigger]\n\n" +
		transformOnly + "\n" +
		subject("sharpen", "prompt", input) +
		sharpenNotes
}

// BuildSPrompt runs both walks in one turn: reframe first, then sharpen the
// reframed description. Empty input infers the prompt from context.
func BuildSPrompt(input string) string {
	return "[/s — reframe first, then sharpen]\n\n" +
		transformOnly + "\n" +
		subject("s", "prompt or description", input) +
		fmt.Sprintf(sOutline, reframeNotes, sharpenNotes)
}

// Command is one slash command of the family: what a surface registers, and the
// builder it dispatches the turn to.
type Command struct {
	// Name is the canonical command registry name, without the leading slash.
	Name string
	// Alias is the extra registry spelling of Name ("" when there is none). The
	// alias belongs to the command it resolves to; it is not a second command.
	Alias string
	// Build turns the operator's input (possibly empty) into the prompt for the
	// next turn.
	Build func(string) string
}

// commands is the family in registry order. Commands and Resolve both read this
// one table, so a command cannot be registered on a surface and not resolvable
// here, or the reverse.
var commands = []Command{
	{Name: "reframe", Build: BuildReframePrompt},
	{Name: "sharpen", Build: BuildSharpenPrompt},
	{Name: "s", Alias: "reframe-sharpen", Build: BuildSPrompt},
}

// Commands returns the family in registry order. The slice is a copy: a surface
// may sort or annotate it without corrupting what Resolve answers.
func Commands() []Command {
	return append([]Command(nil), commands...)
}

// Resolve maps a typed slash command to the command that owns it. A leading
// slash, surrounding space, and letter case are all ignored, and the registered
// alias resolves to its owner (/reframe-sharpen is the long spelling of /s).
// ok is false for a command this package does not build prompts for.
func Resolve(typed string) (cmd Command, ok bool) {
	name := strings.ToLower(strings.TrimPrefix(strings.TrimSpace(typed), "/"))
	for _, candidate := range commands {
		if name == candidate.Name || (candidate.Alias != "" && name == candidate.Alias) {
			return candidate, true
		}
	}
	return Command{}, false
}
