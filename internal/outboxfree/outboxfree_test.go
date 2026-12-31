package outboxfree

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

type stateCase struct {
	Name   string `json:"name"`
	State  string `json:"state"`
	Outbox string `json:"outbox"`
}

type ruleCase struct {
	Name           string   `json:"name"`
	Outbox         string   `json:"outbox"`
	Free           []string `json:"free"`
	ThreadFree     []string `json:"thread_free"`
	From           *Origin  `json:"from"`
	WantFree       []string `json:"want_free"`
	WantThreadFree []string `json:"want_thread_free"`
}

type homeCase struct {
	Name    string `json:"name"`
	Current string `json:"current"`
	Attach  Attach `json:"attach"`
	Want    string `json:"want"`
}

type caseTable struct {
	States []stateCase `json:"state_cases"`
	Rules  []ruleCase  `json:"rule_cases"`
	Homes  []homeCase  `json:"home_cases"`
}

func loadCases(t testing.TB) caseTable {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "outbox_cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var table caseTable
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.States) == 0 || len(table.Rules) == 0 || len(table.Homes) == 0 {
		t.Fatal("shared table has an empty section")
	}
	return table
}

// sameMembers compares lists as sets: order carries no meaning, but a repeated
// entry is a defect.
func sameMembers(got, want []string) bool {
	return slices.Equal(slices.Sorted(slices.Values(got)), slices.Sorted(slices.Values(want)))
}

func TestRecordedOutboxTable(t *testing.T) {
	for _, tc := range loadCases(t).States {
		t.Run(tc.Name, func(t *testing.T) {
			if got := RecordedOutbox([]byte(tc.State)); got != tc.Outbox {
				t.Errorf("RecordedOutbox(%s) = %q, want %q", tc.State, got, tc.Outbox)
			}
		})
	}
}

func TestResolveTable(t *testing.T) {
	for _, tc := range loadCases(t).Rules {
		t.Run(tc.Name, func(t *testing.T) {
			got := Resolve(tc.Outbox, Sets{Free: tc.Free, ThreadFree: tc.ThreadFree}, tc.From)
			if !sameMembers(got.Free, tc.WantFree) {
				t.Errorf("free = %q, want %q", got.Free, tc.WantFree)
			}
			if !sameMembers(got.ThreadFree, tc.WantThreadFree) {
				t.Errorf("thread-free = %q, want %q", got.ThreadFree, tc.WantThreadFree)
			}
		})
	}
}

func TestPinnedHomeTable(t *testing.T) {
	for _, tc := range loadCases(t).Homes {
		t.Run(tc.Name, func(t *testing.T) {
			if got := PinnedHome(tc.Current, tc.Attach); got != tc.Want {
				t.Errorf("PinnedHome(%q, %+v) = %q, want %q", tc.Current, tc.Attach, got, tc.Want)
			}
		})
	}
}

// Shapes a JSON string in the shared table cannot carry.
func TestRecordedOutboxSurvivesHostileBytes(t *testing.T) {
	valid := `"channels": {"chat": {"outbox": "8001"}}`
	for name, state := range map[string]string{
		"nil":                       "",
		"invalid UTF-8 in a value":  "{\"x\": \"\xff\", " + valid + "}",
		"UTF-16 text":               "\xff\xfe{\x00}\x00",
		"NUL bytes":                 strings.Repeat("\x00", 64),
		"nested past decoder depth": strings.Repeat("[", 200_000),
		"nested sibling":            `{"x": ` + strings.Repeat("[", 200_000) + ", " + valid + "}",
		"two byte order marks":      "\ufeff\ufeff{" + valid + "}",
	} {
		t.Run(name, func(t *testing.T) {
			if got := RecordedOutbox([]byte(state)); got != "" {
				t.Errorf("RecordedOutbox = %q, want none", got)
			}
		})
	}
}

// Whatever ends up on disk, the answer is nothing or a plain ID. A name or a
// wildcard here would exempt channels the home server does not own.
func FuzzRecordedOutboxIsAlwaysAnID(f *testing.F) {
	for _, tc := range loadCases(f).States {
		f.Add([]byte(tc.State))
	}
	f.Fuzz(func(t *testing.T, state []byte) {
		for _, char := range RecordedOutbox(state) {
			if char < '0' || char > '9' {
				t.Fatalf("RecordedOutbox(%q) contains %q", state, char)
			}
		}
	})
}

// Every combination of configuration and message must keep these promises.
func TestResolveInvariants(t *testing.T) {
	const outbox, other = "8001", "8002"
	lists := [][]string{nil, {other}, {outbox}, {Wildcard}, {other, outbox}, {"#outbox"}}
	origins := []*Origin{
		nil,
		{ChannelID: outbox},
		{ChannelID: outbox, Bot: true},
		{ChannelID: other},
		{ChannelID: other, Bot: true},
	}
	for _, free := range lists {
		for _, threadFree := range lists {
			for _, from := range origins {
				configured := Sets{Free: free, ThreadFree: threadFree}
				got := Resolve(outbox, configured, from)

				for _, id := range free {
					if !slices.Contains(got.Free, id) {
						t.Errorf("free %q from %+v: lost configured %q", free, from, id)
					}
				}
				for _, id := range threadFree {
					if !slices.Contains(got.ThreadFree, id) {
						t.Errorf("thread-free %q from %+v: lost configured %q", threadFree, from, id)
					}
				}

				added := !sameMembers(got.Free, free)
				if added && !slices.Contains(got.ThreadFree, outbox) {
					t.Errorf("free %q from %+v: default outbox would reply inline", free, from)
				}
				if added && from != nil && (from.Bot || from.ChannelID != outbox) {
					t.Errorf("free %q from %+v: exempted a message outside the rule", free, from)
				}
				if !added && !sameMembers(got.ThreadFree, threadFree) {
					t.Errorf("free %q from %+v: threading changed without the default", free, from)
				}

				again := Resolve(outbox, got, from)
				if !sameMembers(again.Free, got.Free) || !sameMembers(again.ThreadFree, got.ThreadFree) {
					t.Errorf("free %q from %+v: not idempotent", free, from)
				}
			}
		}
	}
}

// The configured lists outlive one message, so a result must not write into
// their spare capacity: the next message would see the previous one's outbox.
func TestResolveDoesNotWriteIntoTheConfiguredLists(t *testing.T) {
	backing := []string{"5", "spare"}
	configured := Sets{Free: backing[:1], ThreadFree: backing[:1]}
	Resolve("8001", configured, nil)
	if backing[1] != "spare" || len(configured.Free) != 1 || len(configured.ThreadFree) != 1 {
		t.Errorf("configured lists changed: %q", backing)
	}
}

// Re-provisioning records a new channel; the old one must lose the exemption.
func TestReprovisionedOutboxReplacesTheOldOne(t *testing.T) {
	configured := Sets{Free: []string{"5"}}
	for _, step := range []struct{ state, exempt, normal string }{
		{`{"channels": {"chat": {"outbox": "8001"}}}`, "8001", "8002"},
		{`{"channels": {"chat": {"outbox": "8002"}}}`, "8002", "8001"},
	} {
		outbox := RecordedOutbox([]byte(step.state))
		if got := Resolve(outbox, configured, &Origin{ChannelID: step.exempt}); !slices.Contains(got.Free, step.exempt) {
			t.Errorf("state %s: %s is not mention-free", step.state, step.exempt)
		}
		if got := Resolve(outbox, configured, &Origin{ChannelID: step.normal}); slices.Contains(got.Free, step.normal) {
			t.Errorf("state %s: %s is still mention-free", step.state, step.normal)
		}
	}
}
