package silencesignature

import "testing"

// TestAutonomousSilenceTrailingSignature pins the same table as the Python
// twin's test_autonomous_silence_ignores_trailing_signature_lines in
// tests/gateway/test_response_filters.py — every input, same expected verdict.
func TestAutonomousSilenceTrailingSignature(t *testing.T) {
	cases := []struct {
		name string
		in   string
	}{
		{"the leaked shape (blank line between)", "Nothing new at 04:46.\n\n[SILENT]\n\n🚬"},
		{"adjacent canary after token", "Nothing new.\n\n[SILENT]\n🚬"},
		{"a rule line counts as signature", "Nothing new.\n\n[SILENT]\n---\n🚬"},
		{"more than one signature line", "Nothing new.\n\n[SILENT]\n\n🚬\n🚬"},
	}
	for _, tc := range cases {
		if !IsAutonomousSilence(tc.in) {
			t.Errorf("%s: IsAutonomousSilence(%q) = false, want true", tc.name, tc.in)
		}
	}
}

// TestAutonomousSilenceTrimKeepsGuards pins the same table as the Python
// twin's test_autonomous_silence_trailing_signature_trim_keeps_guards —
// every guard keeps its stated verdict under the trailing-signature trim.
func TestAutonomousSilenceTrimKeepsGuards(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want bool
	}{
		{"head is never trimmed", "[SILENT]\n\nNothing new this tick.", true},
		{"words after token keep delivering", "Nothing new.\n\n[SILENT]\n\nTo stop this job, send a new message. 🚬", false},
		{"prose after the token is content", "counts changed\n[SILENT]\nSee the report.", false},
		{"signature alone is not silence", "🚬", false},
		{"prose mention", "The job printed [SILENT] and ran.", false},
		{"bare silent-word prose", "Silent retry succeeded", false},
		{"empty response is not silence", "", false},
	}
	for _, tc := range cases {
		if got := IsAutonomousSilence(tc.in); got != tc.want {
			t.Errorf("%s: IsAutonomousSilence(%q) = %v, want %v", tc.name, tc.in, got, tc.want)
		}
	}
	if !IsIntentionalSilence("[SILENT]") {
		t.Errorf("interactive rule untouched: IsIntentionalSilence(%q) = false, want true", "[SILENT]")
	}
	if IsIntentionalSilence("[SILENT]\n🚬") {
		t.Errorf("interactive rule untouched: IsIntentionalSilence(%q) = true, want false", "[SILENT]\n🚬")
	}
}

// TestExistingSuppressAndDeliverShapes mirrors the pre-existing assertions of
// the Python test file so both implementations stay pinned on the shapes the
// matcher already handled before the trailing-signature trim.
func TestExistingSuppressAndDeliverShapes(t *testing.T) {
	suppress := []string{
		"[SILENT]",
		"[SILENT]\n\nNothing new this tick.",
		"2 deals filtered\n\n[SILENT]",
		"no_reply\nduplicate inbound, already handled",
		"[SILENT] No changes detected",
		"[静默]\n\nNothing new this tick.",
		"2 deals filtered\n\n[沉默]",
		"静默",
	}
	for _, in := range suppress {
		if !IsAutonomousSilence(in) {
			t.Errorf("IsAutonomousSilence(%q) = false, want true", in)
		}
	}
	deliver := []string{
		"the lane said 静默 mid-sentence and kept talking",
	}
	for _, in := range deliver {
		if IsAutonomousSilence(in) {
			t.Errorf("IsAutonomousSilence(%q) = true, want false", in)
		}
	}
	for _, variant := range []string{"【静默】", "静默。", "【沉默】", "沉默。", "**[静默]**", "NO_REPLY."} {
		if !IsIntentionalSilence(variant) {
			t.Errorf("IsIntentionalSilence(%q) = false, want true", variant)
		}
		if IsAutonomousSilence(variant) != IsIntentionalSilence(variant) {
			t.Errorf("lanes drift on %q: autonomous=%v intentional=%v",
				variant, IsAutonomousSilence(variant), IsIntentionalSilence(variant))
		}
	}
	if IsIntentionalSilence("status: 静默 means the lane is quiet") {
		t.Errorf("prose mentioning the translated sentinel must deliver")
	}
}
