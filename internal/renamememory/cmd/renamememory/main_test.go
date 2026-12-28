package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/renamememory"
)

func TestExitCodes(t *testing.T) {
	broken := t.TempDir()
	if err := os.MkdirAll(filepath.Join(broken, "mesmer_rename"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(broken, "mesmer_rename", "state.json"), []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	request := func(home string) string {
		raw, err := json.Marshal(renamememory.Request{Home: home, Profile: "default", Toolsets: []string{"memory"}, Deliver: "local"})
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	for name, tc := range map[string]struct {
		stdin string
		code  int
	}{
		"job wanted":      {request(t.TempDir()), 0},
		"unusable record": {request(broken), 1},
		"malformed":       {"not json", 2},
	} {
		t.Run(name, func(t *testing.T) {
			var stdout, stderr bytes.Buffer
			if code := run(strings.NewReader(tc.stdin), &stdout, &stderr); code != tc.code {
				t.Fatalf("exit %d, want %d; stderr %s", code, tc.code, stderr.String())
			}
			if tc.code != 0 {
				if stdout.Len() != 0 || stderr.Len() == 0 {
					t.Errorf("stdout %q stderr %q", stdout.String(), stderr.String())
				}
				return
			}
			var v renamememory.Verdict
			if err := json.Unmarshal(stdout.Bytes(), &v); err != nil || v.Job == nil {
				t.Errorf("stdout %q: %v", stdout.String(), err)
			}
		})
	}
}
