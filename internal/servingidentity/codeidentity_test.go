package servingidentity

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

const (
	headA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	headB = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
)

func checkoutAt(sha string) CodeSources { return CodeSources{Head: &sha} }

// TestCodeIdentityMatchesSharedTable replays every lifetime in the shared
// table, the same records the Python contract test puts to the real module.
func TestCodeIdentityMatchesSharedTable(t *testing.T) {
	seen := 0
	for _, c := range loadSharedCases(t) {
		if c.Op != "code_identity" {
			continue
		}
		seen++
		raw, err := json.Marshal(c.Input)
		if err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		var replay CodeIdentityReplay
		if err := json.Unmarshal(raw, &replay); err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		if got := replay.Lines(); !reflect.DeepEqual(got, c.ExpectLines) {
			t.Errorf("%s:\n got: %q\nwant: %q", c.Name, got, c.ExpectLines)
		}
	}
	if seen == 0 {
		t.Fatal("shared table has no code_identity cases")
	}
}

func TestCodeIdentityHoldsUntilRefreshed(t *testing.T) {
	lookup := CodeIdentityLookup{PackageVersion: "1.2.3"}
	if got := lookup.Answer(checkoutAt(headA)); got.SHA != headA {
		t.Fatalf("first answer: %+v", got)
	}
	stamp := &InstallStamp{Commit: headB, UpdateMechanism: "self"}
	for name, moved := range map[string]CodeSources{
		"head moved":       checkoutAt(headB),
		"checkout removed": {},
		"stamp appeared":   {Stamp: stamp},
	} {
		if got := lookup.Answer(moved); got.SHA != headA || got.Source != CodeSourceGit {
			t.Errorf("%s changed a fixed identity: %+v", name, got)
		}
	}
	lookup.Refresh()
	if got := lookup.Answer(checkoutAt(headB)); got.SHA != headB {
		t.Errorf("refresh must read the sources again: %+v", got)
	}
}

// An unreadable HEAD is an answer like any other: it holds too, so identity
// cannot flip from "no commit" to a commit the process may not be running.
func TestUnreadableHeadIsAFixedAnswer(t *testing.T) {
	lookup := CodeIdentityLookup{PackageVersion: "1.2.3"}
	want := CodeIdentity{Version: "1.2.3", Source: CodeSourceGit}
	for _, head := range []string{"ref: refs/heads/release-train-2026-12-xx", headA} {
		if got := lookup.Answer(checkoutAt(head)); got != want {
			t.Errorf("head %q: got %+v want %+v", head, got, want)
		}
	}
}

func TestStampThatProvesNothingFallsThrough(t *testing.T) {
	for name, stamp := range map[string]*InstallStamp{
		"absent":               nil,
		"no update mechanism":  {Commit: headB},
		"bad update mechanism": {Commit: headB, UpdateMechanism: "electron-updater"},
		"no commit":            {UpdateMechanism: "self"},
		"placeholder commit":   {Commit: strings.Repeat("0", 40), UpdateMechanism: "self"},
	} {
		sources := checkoutAt(headA)
		sources.Stamp = stamp
		if got := ResolveCodeIdentity("1.2.3", sources); got.SHA != headA || got.Source != CodeSourceGit {
			t.Errorf("%s stamp must fall through to git: %+v", name, got)
		}
	}
}

func TestStampSourceAndVersionDefaults(t *testing.T) {
	stamp := InstallStamp{Commit: headB, Source: "desktop-app", UpdateMechanism: "external"}
	want := CodeIdentity{SHA: headB, Version: "1.2.3", Source: CodeSourceBuild}
	if got := ResolveCodeIdentity("1.2.3", CodeSources{Stamp: &stamp}); got != want {
		t.Errorf("unrecognised source and missing version: got %+v want %+v", got, want)
	}
	stamp.Source, stamp.BaseVersion = "docker", "9.9.9"
	want.Source, want.Version = "docker", "9.9.9"
	if got := ResolveCodeIdentity("1.2.3", CodeSources{Stamp: &stamp}); got != want {
		t.Errorf("recorded source and version: got %+v want %+v", got, want)
	}
}
