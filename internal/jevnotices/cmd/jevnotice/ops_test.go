package main

import (
	"encoding/json"
	"strings"
	"testing"
)

// TestRunSummarizeToolActivityOp: the op assembles the evidence string from
// raw records; payloads stay out of the output.
func TestRunSummarizeToolActivityOp(t *testing.T) {
	out, errOut, code := runRecord(t, `{"op":"summarize_tool_activity",`+
		`"tool_names":["terminal","read_file"],`+
		`"tool_result_heads":["{\"success\": false, \"error\": \"boom detail\"}"]}`)
	if code != 0 || errOut != "" {
		t.Fatalf("run exit=%d stderr=%q", code, errOut)
	}
	var result struct {
		ToolActivity string `json:"tool_activity"`
	}
	if err := json.Unmarshal([]byte(out), &result); err != nil {
		t.Fatalf("stdout %q: %v", out, err)
	}
	want := "tools called (2): terminal, read_file; tool results reporting errors: 1"
	if result.ToolActivity != want {
		t.Fatalf("tool_activity = %q, want %q", result.ToolActivity, want)
	}
	if strings.Contains(result.ToolActivity, "boom") {
		t.Fatalf("payload leaked: %q", result.ToolActivity)
	}
}

// TestRunDraftFrictionPapercutOp: the op assembles the papercut fields with
// the [auto] marker.
func TestRunDraftFrictionPapercutOp(t *testing.T) {
	out, errOut, code := runRecord(t, `{"op":"draft_friction_papercut",`+
		`"message":"the deploy failed","final_response":"worked around it",`+
		`"tool_activity":"tools called (1): terminal; tool results reporting errors: 1",`+
		`"category":"tool","severity":"major","confidence":0.9,"platform":"discord"}`)
	if code != 0 || errOut != "" {
		t.Fatalf("run exit=%d stderr=%q", code, errOut)
	}
	var result struct {
		Summary      string `json:"summary"`
		Observed     string `json:"observed"`
		SuggestedFix string `json:"suggested_fix"`
	}
	if err := json.Unmarshal([]byte(out), &result); err != nil {
		t.Fatalf("stdout %q: %v", out, err)
	}
	if !strings.HasPrefix(result.Summary, "[auto] Jev retrospective detected tool friction (0.90): ") {
		t.Fatalf("summary = %q", result.Summary)
	}
	for _, fragment := range []string{"User message: the deploy failed", "Final response: worked around it", "Platform: discord"} {
		if !strings.Contains(result.Observed, fragment) {
			t.Errorf("observed %q lacks %q", result.Observed, fragment)
		}
	}
	if !strings.Contains(result.SuggestedFix, "the tool friction") {
		t.Fatalf("suggested_fix = %q", result.SuggestedFix)
	}
}

// TestRunDetectFrictionOpFailsClosedWithoutACredential: no request is made
// and the verdict is the sanitized failure shape — the contract the Python
// bridge shape-checks.
func TestRunDetectFrictionOpFailsClosedWithoutACredential(t *testing.T) {
	out, errOut, code := runRecord(t, `{"op":"detect_friction","message":"m","final_response":"r"}`)
	if code != 0 || errOut != "" {
		t.Fatalf("run exit=%d stderr=%q", code, errOut)
	}
	var result map[string]any
	if err := json.Unmarshal([]byte(out), &result); err != nil {
		t.Fatalf("stdout %q: %v", out, err)
	}
	if result["friction"] != false || result["error"] != "missing_credential" {
		t.Fatalf("result = %v", result)
	}
}

// TestRunRejectsUnreadableOps: malformed op payloads exit 2, never a partial
// verdict.
func TestRunRejectsUnreadableOps(t *testing.T) {
	for _, stdin := range []string{
		`{"op":"detect_friction","message":`,
		`{"op":"summarize_tool_activity","tool_names":`,
		`{"op":"draft_friction_papercut","message":`,
		`{"op":"unknown_op"}`,
	} {
		out, _, code := runRecord(t, stdin)
		if code != 2 || out != "" {
			t.Errorf("stdin %q: exit=%d stdout=%q, want exit 2 and no output", stdin, code, out)
		}
	}
}
