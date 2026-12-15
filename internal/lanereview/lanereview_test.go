package lanereview

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestParseSlotDictTrimsAndLowercases(t *testing.T) {
	slot, ok := ParseSlot(json.RawMessage(
		`{"provider":" custom:litellm ","model":" grok-4.6 ","harness":" claude ","reasoning_effort":" MEDIUM "}`,
	))
	if !ok {
		t.Fatal("expected a valid slot")
	}
	want := Slot{Provider: "custom:litellm", Model: "grok-4.6", Harness: "claude", ReasoningEffort: "medium"}
	if slot != want {
		t.Fatalf("got %+v want %+v", slot, want)
	}
}

func TestParseSlotDictRequiresModel(t *testing.T) {
	for _, raw := range []string{
		`{}`,
		`{"model":"   "}`,
		`{"provider":"openrouter"}`,
	} {
		if slot, ok := ParseSlot(json.RawMessage(raw)); ok {
			t.Errorf("%s: expected invalid, got %+v", raw, slot)
		}
	}
}

func TestParseSlotRejectsNonStringDictField(t *testing.T) {
	if slot, ok := ParseSlot(json.RawMessage(`{"model":42}`)); ok {
		t.Errorf("numeric model should be invalid, got %+v", slot)
	}
	if slot, ok := ParseSlot(json.RawMessage(`{"model":"grok-4.6","harness":["claude"]}`)); ok {
		t.Errorf("non-string harness should be invalid, got %+v", slot)
	}
}

func TestParseSlotStringLastColonWins(t *testing.T) {
	slot, ok := ParseSlot(json.RawMessage(`"custom:litellm:grok-4.6"`))
	if !ok {
		t.Fatal("expected a valid slot")
	}
	if slot.Provider != "custom:litellm" || slot.Model != "grok-4.6" {
		t.Fatalf("got %+v", slot)
	}
}

func TestParseSlotBareModelNeedsDigit(t *testing.T) {
	if _, ok := ParseSlot(json.RawMessage(`"requesting agent"`)); ok {
		t.Error("prose should not parse as a model")
	}
	slot, ok := ParseSlot(json.RawMessage(`"gpt5"`))
	if !ok || slot.Model != "gpt5" {
		t.Fatalf("bare model with a digit should parse, got %+v ok=%v", slot, ok)
	}
}

func TestParseSlotEffortSuffixNeedsDigitInModel(t *testing.T) {
	if _, ok := ParseSlot(json.RawMessage(`"reasoning-high"`)); ok {
		t.Error("an effort suffix must not be the only digit-bearing part")
	}
	slot, ok := ParseSlot(json.RawMessage(`"gpt-5.2-high"`))
	if !ok {
		t.Fatal("expected a valid slot")
	}
	if slot.Model != "gpt-5.2" || slot.ReasoningEffort != "high" {
		t.Fatalf("got %+v", slot)
	}
}

func TestParseSlotStripsTrailingAnnotation(t *testing.T) {
	slot, ok := ParseSlot(json.RawMessage(`"grok-4.6 (moa)"`))
	if !ok || slot.Model != "grok-4.6" {
		t.Fatalf("got %+v ok=%v", slot, ok)
	}
}

func TestParseSlotRejectsEmptyAndNonString(t *testing.T) {
	for _, raw := range []string{`""`, `null`, `42`, `[]`, `   `} {
		if slot, ok := ParseSlot(json.RawMessage(raw)); ok {
			t.Errorf("%s: expected invalid, got %+v", raw, slot)
		}
	}
}

func TestParseVerdictScansFromTheEnd(t *testing.T) {
	status, detail := ParseVerdict("first pass\nAPPROVED\n\n")
	if status != "approved" || detail != "" {
		t.Fatalf("got (%q, %q)", status, detail)
	}
}

func TestParseVerdictBlockedKeepsTheMatchedLine(t *testing.T) {
	status, detail := ParseVerdict("notes\nBLOCKED: tests fail\nsome trailing note")
	if status != "blocked" || detail != "BLOCKED: tests fail" {
		// The trailing note does not match, so the scan keeps walking down to
		// the BLOCKED line and reports that line as the detail.
		t.Fatalf("got (%q, %q)", status, detail)
	}
}

func TestParseVerdictNoVerdictTruncatesTo500Runes(t *testing.T) {
	text := strings.Repeat("x", 600)
	status, detail := ParseVerdict(text)
	if status != "failed" {
		t.Fatalf("got status %q", status)
	}
	if len([]rune(detail)) != 500 {
		t.Fatalf("detail length = %d, want 500", len([]rune(detail)))
	}
}

func TestParseVerdictEmptyText(t *testing.T) {
	status, detail := ParseVerdict("")
	if status != "failed" || detail != "" {
		t.Fatalf("got (%q, %q)", status, detail)
	}
}

func TestBuildPromptWithoutRepoMatchesLegacyShape(t *testing.T) {
	got := BuildPrompt("task text", "report text", false)
	want := reviewerInstructions + "\n\nTask brief:\ntask text\n\nAgent report:\nreport text"
	if got != want {
		t.Fatalf("got %q want %q", got, want)
	}
	if strings.Contains(got, "working directory") {
		t.Error("the model-only prompt must not mention the working directory")
	}
}

func TestBuildPromptCapsTaskAndReport(t *testing.T) {
	task := strings.Repeat("t", TaskCap+50)
	report := strings.Repeat("r", ReportCap+50)
	got := BuildPrompt(task, report, false)
	if !strings.Contains(got, strings.Repeat("t", TaskCap)+"\n\nAgent report:\n") {
		t.Error("task was not capped at TaskCap")
	}
	if !strings.HasSuffix(got, strings.Repeat("r", ReportCap)) {
		t.Error("report was not capped at ReportCap")
	}
}

func TestBuildPromptWithRepoMentionsWorkingDirectoryAndClosingRule(t *testing.T) {
	got := BuildPrompt("task", "report", true)
	if !strings.Contains(got, "read files and run tests in the working directory") {
		t.Error("harness prompt must allow repository inspection")
	}
	if !strings.HasSuffix(got, closingRule) {
		t.Errorf("harness prompt must end with the closing rule, got %q", got)
	}
}

func TestBuildPromptTruncatesByRunes(t *testing.T) {
	task := strings.Repeat("é", TaskCap+1)
	got := BuildPrompt(task, "", false)
	if !strings.Contains(got, strings.Repeat("é", TaskCap)+"\n\nAgent report:\n") {
		t.Error("truncation cut inside a multi-byte rune")
	}
}
