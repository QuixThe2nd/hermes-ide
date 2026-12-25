// Package injectionlabels is the Go twin of the gateway context-injection
// heading-label contract in gateway/context_injection_labels.py: the label
// table that maps an injected segment's *kind* to the sentence-cased heading
// the progress card renders, the generic heading for everything the display
// layer cannot classify, the memory heading with its optional discrete
// recall count, the meta suffix that names WHAT a kind carried (the skill's
// name, the goal's title), and the anchored classifier for user messages
// that were assembled rather than typed (standing-goal continuations, skill
// invocations).
//
// This is the canonical statement of the contract; the Python module is what
// the runtime renders with (executed by tests, not imported at runtime —
// deployments (pip, docker) carry no Go toolchain, the same arrangement as
// every other internal/* twin). The shared table
// (testdata/labels.json) is asserted from BOTH sides: the Go tests here and
// the Python contract test (tests/gateway/test_context_injection_labels.py)
// read the same bytes, so the twins cannot drift.
//
// Contract (shared with the Python twin):
//   - Known kinds render exactly their table label; the kind set is additive
//     display metadata that never changes the API-bound bytes.
//   - Anything else — an unknown kind, a blank kind, or a legacy payload
//     without kinds — renders the generic heading. Unclassifiable bytes are
//     never given a specific label they may not deserve.
//   - Memory is special-cased: it keeps its dedicated heading (with the
//     discrete recall count pluralized when a positive count is known)
//     rather than a table label.
//   - A legacy payload (no kinds) derives from memory-sourced alone, exactly
//     as the pre-kinds formatter did.
//   - A kind with a non-empty meta detail renders "label (detail)", or the
//     kind's detail template when it has one (the detail names WHAT was
//     carried in place of the generic tail); the detail never changes the
//     label bytes themselves. Memory ignores meta (its count already
//     speaks), and meta on an unclassifiable kind is dropped with the label.
//   - Duplicate OUTPUT lines render once, whatever kinds produced them.
package injectionlabels

import (
	"fmt"
	"slices"
	"strings"
)

// GenericLabel is the heading for every kind the display layer cannot
// classify: unknown kinds, blank kinds, and legacy payloads without kinds.
// Mirrors CONTEXT_INJECTION_GENERIC_LABEL.
const GenericLabel = "🧠 Injecting context"

// KindMemory is the special-cased memory kind: it keeps its dedicated
// heading rather than a table label. Mirrors KIND_MEMORY.
const KindMemory = "memory"

// SpilloverContinuationLabel distinguishes later chunks of one persisted-output
// card from a separate card. Mirrors CONTEXT_INJECTION_SPILLOVER_CONTINUATION_LABEL.
const SpilloverContinuationLabel = "📄 Large tool result saved to disk (continued)"

// KindLabels maps a known injection kind to its heading line. Mirrors
// CONTEXT_INJECTION_KIND_LABELS; a kind absent from the table renders
// GenericLabel. The kinds split by surface:
//
//   - gateway envelope (message_id, restart, session_reset, intro,
//     surface_switch, plugin, process, code_delta) — bytes added around the
//     clean user message;
//   - session — the once-per-session inventory of what the system prompt
//     carries (identity, context files, skills index, workspace, …);
//   - saved_notes — the standing MEMORY / USER PROFILE blocks the system
//     prompt carries; never counted, because a recall count describes the
//     memories recalled for one turn, which ride the memory kind;
//   - goal / skill — the current user message was assembled by the
//     standing-goal loop or a skill slash command, not typed by the user;
//   - compaction — a conversation summary replaced pruned history;
//   - steer — a mid-turn user steering row landed after a tool result;
//   - subdirectory / spillover — context appended inside a tool result
//     (directory AGENTS.md hints, persisted-output stubs).
var KindLabels = map[string]string{
	"message_id":     "📎 Injecting message id",
	"restart":        "🔁 Injecting restart notice",
	"session_reset":  "🆕 Injecting session reset",
	"intro":          "👋 Injecting intro",
	"surface_switch": "🔀 Injecting surface switch",
	"plugin":         "🧩 Injecting plugin context",
	"process":        "🖥️ Injecting process info",
	"code_delta":     "📝 Injecting code delta",
	"session":        "🗺️ Injecting session context",
	"saved_notes":    "📌 Injecting saved notes",
	"goal":           "🎯 Injecting standing goal",
	"skill":          "📚 Injecting skill",
	"compaction":     "🗜️ Injecting conversation summary",
	"steer":          "🧭 Injecting steering update",
	"subdirectory":   "🗂️ Injecting directory context",
	"spillover":      "📦 Large tool result saved to disk",
}

// KindDetailTemplates maps a kind to the heading template used when its meta
// carries a detail: the detail REPLACES the generic tail of the label
// ("🗂️ Injecting pkg/AGENTS.md" names the loaded file, where
// "🗂️ Injecting directory context (pkg/AGENTS.md)" buries it). Kinds absent
// from this map keep the "label (detail)" suffix of FormatHeading; a blank
// or absent detail falls back to the table label either way. Mirrors
// CONTEXT_INJECTION_KIND_DETAIL_TEMPLATES; the shared table
// (testdata/labels.json, "kind_detail_templates") pins both byte-for-byte.
var KindDetailTemplates = map[string]string{
	"subdirectory": "🗂️ Injecting {detail}",
}

// MemoryHeading renders the memory heading. A positive recalledCount is
// spoken discretely and pluralized ("1 memory", "3 memories"); anything
// else — zero, negative, or unknown — renders the plain form, mirroring the
// Python twin's guarded int check (bools and junk shapes never count).
func MemoryHeading(recalledCount int) string {
	switch {
	case recalledCount == 1:
		return "🧠 Injecting 1 memory"
	case recalledCount > 1:
		return fmt.Sprintf("🧠 Injecting %d memories", recalledCount)
	default:
		return "🧠 Injecting memory"
	}
}

// RecallStartLabel is the line emitted the moment the memory recall
// lookup BEGINS. The prefetch blocks the first model call of the turn for
// seconds; this line makes that wait legible on chat platforms. When
// TextQueueGate opens it is the first row of the turn's progress box, above
// the injection rows the lookup leads to; otherwise it is a plain status
// message. It is display-only: no prompt bytes, message ordering, or the
// recall call itself change. Mirrors CONTEXT_INJECTION_RECALL_START_LABEL
// in gateway/context_injection_labels.py; the shared table
// (testdata/labels.json, "recall_start_label") pins both byte-for-byte.
const RecallStartLabel = "🧠 Initiating memory recall"

// RecallStartGate decides whether the recall-start line fires for a turn.
// It mirrors the guard sequence the Python turn prologue
// (agent/turn_context.py, _memory_turn_start_and_prefetch) applies before
// the prefetch: the line fires exactly when the recall will actually run —
// a memory manager is wired, the turn is not incognito (a start line would
// leak that recall happens at all), not a transparent continuation (no new
// user text to query with), and the prompt is not trivial. The gates are
// independent: any closed gate silences the line, and an open turn fires
// it exactly once (the prologue runs once per turn, never per model call).
func RecallStartGate(hasManager, incognito, continuation, trivial bool) bool {
	return hasManager && !incognito && !continuation && !trivial
}

// TextQueueGate decides whether a status line may ride the turn's text
// progress queue, keeping its place among the tool and injection rows,
// instead of being sent as a message of its own. A closed gate means the
// queued line would never be shown, so the caller must send it directly:
//
//   - toolProgress off: the session asked for no progress rows. A queue can
//     still exist then, for thinking text alone.
//   - hasQueue false: nothing consumes rows this turn.
//   - nativeCards: the consumer renders Slack task cards and drops text.
//   - canEdit false: the consumer drains once at turn start and drops text
//     rows, because each one would become a separate message.
//
// Mirrors text_queue_gate in the Python twin; the shared table
// (testdata/labels.json, "text_queue_gate_cases") pins both.
func TextQueueGate(toolProgress, hasQueue, nativeCards, canEdit bool) bool {
	return toolProgress && hasQueue && !nativeCards && canEdit
}

// LLMCallLabel is the progress line announcing one real model API call:
// the agent's turn loop emits it once per provider request — every
// iteration and every retry of a failed call — and the gateway renders it
// through the same progress card as the tool-progress and
// context-injection lines. Display-only: no request bytes, message
// ordering, or prompt content change. Auxiliary/side LLM calls
// (compression, titles, memory) never pass the emit site. Mirrors
// LLM_CALL_LABEL in gateway/context_injection_labels.py; the shared table
// (testdata/labels.json, "llm_call_label") pins both byte-for-byte.
const LLMCallLabel = "📤 Sending to LLM provider"

// LLMCallHeading renders the per-call progress line: the bare label plus a
// parenthesized detail naming the model, with the attempt number appended
// when the call is a retry ("(model, retry 2)"). Attempt ≤ 1 is the first
// try and carries no retry marker; an empty model is omitted rather than
// leaving empty parentheses, and a retry with no model still numbers.
// Mirrors llm_call_heading in the Python twin; the shared table
// ("llm_call_cases") pins both.
func LLMCallHeading(model string, attempt int) string {
	var details []string
	if model != "" {
		details = append(details, model)
	}
	if attempt > 1 {
		details = append(details, fmt.Sprintf("retry %d", attempt))
	}
	if len(details) == 0 {
		return LLMCallLabel
	}
	return LLMCallLabel + " (" + strings.Join(details, ", ") + ")"
}

// LLMCallGate decides whether the per-call line renders: tool progress is
// on for the session (display.tool_progress), the owning run is still
// current (a superseded turn never speaks), and the user has not stopped
// the agent (a late event from a pre-stop iteration must not appear after
// the stop lands). Payload validity (a dict of model/attempt) is checked
// separately by the caller — it is shape, not a display gate. Mirrors
// llm_call_gate in the Python twin; the shared table
// (testdata/labels.json, "llm_call_gate_cases") pins both.
func LLMCallGate(toolProgress, runCurrent, interrupted bool) bool {
	return toolProgress && runCurrent && !interrupted
}

// LLMCallRetryAttempt continues the per-call row numbering across a
// transport-level retry INSIDE one announced call (a stream reconnect on
// the codex or chat-completions wire): the retry must belong to the
// request the outer row announced (same, non-empty request id) and be a
// genuine re-send (extra >= 1 — the announced first pass is extra 0), and
// the attempt keeps counting from the outer row so one real HTTP request
// maps to one progress row, never zero and never two. emit is false when
// no row should render: an auxiliary call never pins a base, and a stale
// base from an earlier request (or a cleared one at the turn boundary)
// never speaks. Mirrors llm_call_retry_attempt in
// agent/context_injection_cards.py; the shared table
// (testdata/labels.json, "llm_call_retry_cases") pins both.
func LLMCallRetryAttempt(baseRequestID, currentRequestID string, baseAttempt, extra int) (attempt int, emit bool) {
	if baseAttempt < 1 || extra < 1 {
		return 0, false
	}
	if baseRequestID == "" || baseRequestID != currentRequestID {
		return 0, false
	}
	return baseAttempt + extra, true
}

// FormatHeading renders one table label with its optional meta detail:
// "label (detail)". Blank detail renders the bare label, so a producer
// without a name never renders empty parentheses.
func FormatHeading(label, detail string) string {
	if detail == "" {
		return label
	}
	return label + " (" + detail + ")"
}

// FormatKindHeading renders one kind's heading: the kind's detail template
// when it has one and a detail was carried, else the plain
// "label (detail)" suffix. The detail substitutes verbatim — it is never
// passed as a format string, so a path containing a percent sign or braces
// renders as-is. Mirrors _format_kind_heading in the Python twin.
func FormatKindHeading(kind, label, detail string) string {
	if template, ok := KindDetailTemplates[kind]; ok && detail != "" {
		return strings.Replace(template, "{detail}", detail, 1)
	}
	return FormatHeading(label, detail)
}

// ContinuationHeading labels later chunks of a lone spillover card without
// making them look like separate injections. Metadata details belong to the
// primary heading; every other kind shape retains its existing heading.
func ContinuationHeading(kinds []string, meta map[string]string, defaultHeading string) string {
	if len(kinds) == 1 && kinds[0] == "spillover" {
		return SpilloverContinuationLabel
	}
	return defaultHeading
}

// HeadingLines renders the ordered heading lines for an injection payload's
// kinds. Mirrors
// gateway.context_injection_labels.context_injection_heading_lines:
//
//   - nil/empty kinds is the legacy shape: the memory heading when the
//     payload was memory-sourced, else the generic label.
//   - the memory kind keeps its dedicated (optionally counted) heading;
//     meta never applies to it.
//   - known kinds render their table label, suffixed with the kind's meta
//     detail when one was carried (or through the kind's detail template
//     when it has one); unknown or blank kinds render the generic label
//     (their meta is dropped with the label).
//   - duplicate output lines render once.
func HeadingLines(kinds []string, memorySourced bool, recalledCount int, meta map[string]string) []string {
	if len(kinds) == 0 {
		if memorySourced {
			return []string{MemoryHeading(recalledCount)}
		}
		return []string{GenericLabel}
	}
	var lines []string
	for _, kind := range kinds {
		var line string
		switch {
		case kind == KindMemory:
			line = MemoryHeading(recalledCount)
		case kind != "":
			if label, ok := KindLabels[kind]; ok {
				line = FormatKindHeading(kind, label, meta[kind])
			} else {
				line = GenericLabel
			}
		default:
			line = GenericLabel
		}
		if !slices.Contains(lines, line) {
			lines = append(lines, line)
		}
	}
	return lines
}

// Anchors for ClassifyUserMessage — the exact bytes the goal loop and the
// skill-command builder emit, mirrored from hermes_cli/goals.py
// (CONTINUATION_PROMPT_TEMPLATE and friends) and agent/skill_commands.py
// (build_skill_invocation_message). Prefix/substring anchors, not a parser:
// the note bytes are load-bearing prompt scaffolding and stable by
// contract.
const (
	goalContinuationPrefix = "[Continuing toward your standing goal"
	skillInvocationOpen    = `[IMPORTANT: The user has invoked the "`
)

// splitSenderWrapper peels ONE leading "[label] " sender wrapper — the
// shared-session attribution prefix the gateway prepends when no trusted
// Discord block anchors the strip. It mirrors _SENDER_WRAPPER_RE in
// gateway/context_injection_labels.py and agent/memory_provider.py
// (^\[[^\]\n]+\] ): the label is non-empty and holds no ']' or newline,
// and a single space follows the closing bracket.
func splitSenderWrapper(text string) (string, bool) {
	if text == "" || text[0] != '[' {
		return text, false
	}
	end := strings.IndexByte(text, ']')
	if end < 2 || end+1 >= len(text) || text[end+1] != ' ' || strings.Contains(text[:end], "\n") {
		return text, false
	}
	return text[end+2:], true
}

// ClassifyUserMessage anchors a clean user message to the subsystem that
// assembled it. Returns ("goal", ""), ("skill", "<skill name>"), or ("", "")
// for a message the user typed themselves. Goal beats skill ordering: the
// goal-continuation templates never embed the skill note, so the prefix
// check is unambiguous. The goal anchor matches at the start of the text,
// or right after exactly ONE leading "[label] " sender wrapper — the
// shared-session prefix the goal loop's queued continuation picks up. A
// second wrapper already fails closed: after one peel the remainder must
// open with the goal prefix itself, so a user's own bracket tags can
// never misattribute typed text to the goal loop. Mirrors
// classify_user_message_injection.
func ClassifyUserMessage(text string) (kind, detail string) {
	if strings.HasPrefix(text, goalContinuationPrefix) {
		return "goal", ""
	}
	if rest, ok := splitSenderWrapper(text); ok && strings.HasPrefix(rest, goalContinuationPrefix) {
		return "goal", ""
	}
	if i := strings.Index(text, skillInvocationOpen); i >= 0 {
		rest := text[i+len(skillInvocationOpen):]
		if j := strings.IndexByte(rest, '"'); j > 0 {
			return "skill", rest[:j]
		}
	}
	return "", ""
}
