package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

func TestRunReducesOneRequest(t *testing.T) {
	const in = `{"text": "Goal: ship <it>\nContract:\n- Outcome (drafted): x\n- Constraints (typed): y\nEnd",
		"template": "Goal: {goal}\nContract:\n{contract_block}\nEnd",
		"fields": ["Outcome", "Constraints"], "criterion": "- Extra 1: ", "drafted": "drafted", "unknown": "unknown"}`
	var out bytes.Buffer
	if err := run(strings.NewReader(in), &out); err != nil {
		t.Fatal(err)
	}
	var got response
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if want := "- Constraints (typed): y\nGoal: ship <it>"; got.Text != want {
		t.Fatalf("text = %q, want %q", got.Text, want)
	}
}

func TestRunWritesNothingForABadRequest(t *testing.T) {
	for _, in := range []string{"", "not json", `{"text": "hi"}`} {
		var out bytes.Buffer
		if err := run(strings.NewReader(in), &out); err == nil || out.Len() != 0 {
			t.Errorf("request %q: err = %v, output = %q", in, err, out.String())
		}
	}
}
