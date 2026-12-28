// Package memorysync is the Go contract twin of the memory boundary's
// goal-loop continuation substitution in agent/memory_manager.py
// (goal_continuation_memory_user_content, applied by MemoryManager.sync_all
// before the provider fan-out).
//
// The Python module is the runtime implementation; this twin exists so the
// fork's Go-native statement of the same contract is executable and tested,
// per the Go-only feature policy (go-line-balance gate). Production Python
// never calls this package; both sides' tests consume
// testdata/sync_cases.json, following the internal/forcebg shared-contract
// pattern.
//
// Contract: a turn's user content that the anchored classifier identifies
// as a standing-goal continuation (the goal/skill anchor in
// gateway/context_injection_labels.py and its twin internal/injectionlabels)
// must not reach memory providers as the user's own words — the template is
// model-assembled instructions, so storing it under user authorship teaches
// the memory store facts the user never stated. sync_all substitutes one
// fixed neutral marker for the whole template; every other content — typed
// messages, mid-text mentions of the goal phrase, skill invocations —
// passes through byte-for-byte. The assistant content is never rewritten
// by this boundary, and the prefetch paths never apply the substitution.
package memorysync

// GoalContinuationMarker replaces the goal-loop continuation template bytes
// at the memory boundary. Mirrors GOAL_CONTINUATION_MEMORY_MARKER in
// agent/memory_manager.py; the shared table (testdata/sync_cases.json,
// "marker") pins both byte-for-byte. The marker is fixed by contract so the
// memory store never embeds template particulars (goal text, gate output,
// contract blocks) under user authorship.
const GoalContinuationMarker = "[Automatic goal-loop continuation prompt; not written by the user.]"

// KindGoal is the classifier verdict SyncUserContent rewrites: the user
// message was assembled by the standing-goal loop, not typed. It mirrors
// the "goal" kind of the injectionlabels ClassifyUserMessage contract.
const KindGoal = "goal"

// SyncUserContent mirrors goal_continuation_memory_user_content: the exact
// marker when kind is the goal verdict, the content unchanged otherwise.
// The kind arrives already decided — classification is the injectionlabels
// contract — so this function owns only the substitution the sync fan-out
// performs with it, never the anchoring itself.
func SyncUserContent(text, kind string) string {
	if kind == KindGoal {
		return GoalContinuationMarker
	}
	return text
}
