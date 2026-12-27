package hubrefresh

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

type refreshCase struct {
	Name         string            `json:"name"`
	Checkout     string            `json:"checkout"`
	RequestedAt  float64           `json:"requested_at"`
	Probes       []Hub             `json:"probes"`
	MainPIDs     map[Scope][]int   `json:"main_pids"`
	LookupFails  []Scope           `json:"lookup_fails"`
	InUnit       bool              `json:"in_unit"`
	Unit         map[string]string `json:"unit"`
	Installed    Scope             `json:"installed"`
	Serves       []Scope           `json:"serves"`
	CanSpawn     bool              `json:"can_spawn"`
	LockFails    string            `json:"lock_fails"`
	RestartFails string            `json:"restart_fails"`
	StopFails    bool              `json:"stop_fails"`
	Want         *Outcome          `json:"want"`
	Actions      []string          `json:"actions"`
}

type table struct {
	Judge []struct {
		Name     string  `json:"name"`
		Checkout string  `json:"checkout"`
		Hub      Hub     `json:"hub"`
		Want     Verdict `json:"want"`
	} `json:"judge_cases"`
	Refresh []refreshCase `json:"refresh_cases"`
}

func loadTable(t *testing.T) table {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "refresh_cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cases table
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.Judge) == 0 || len(cases.Refresh) == 0 {
		t.Fatal("refresh_cases.json has an empty section")
	}
	return cases
}

// scripted answers from a table row. Each look takes the next entry of its
// list and the last entry repeats; actions records whatever has an effect.
type scripted struct {
	refreshCase
	pauses  int
	actions []string
}

func next[T any](script *[]T) T {
	var head T
	if len(*script) > 0 {
		head = (*script)[0]
	}
	if len(*script) > 1 {
		*script = (*script)[1:]
	}
	return head
}

func (s *scripted) did(action string) { s.actions = append(s.actions, action) }

func (s *scripted) Probe() Hub                        { return next(&s.Probes) }
func (s *scripted) Lock() string                      { s.did("lock"); return s.LockFails }
func (s *scripted) Unlock()                           { s.did("unlock") }
func (s *scripted) Serves(scope Scope) bool           { return slices.Contains(s.refreshCase.Serves, scope) }
func (s *scripted) Property(_ Scope, n string) string { return s.Unit[n] }
func (s *scripted) CanSpawn() bool                    { return s.refreshCase.CanSpawn }
func (s *scripted) Pause() bool                       { s.pauses--; return s.pauses >= 0 }
func (s *scripted) InHubUnit(int) bool                { return s.InUnit }

func (s *scripted) InstalledScope() Scope {
	if s.Installed == "" {
		return System
	}
	return s.Installed
}

func (s *scripted) MainPID(scope Scope) (int, string) {
	if slices.Contains(s.LookupFails, scope) {
		return 0, "lookup failed"
	}
	script := s.MainPIDs[scope]
	pid := next(&script)
	if len(script) > 0 {
		s.MainPIDs[scope] = script
	}
	return pid, ""
}

func (s *scripted) Restart(scope Scope) string {
	s.did("restart " + string(scope))
	return s.RestartFails
}

func (s *scripted) Stop(pid int) bool {
	s.did(fmt.Sprintf("stop %d", pid))
	return !s.StopFails
}

func TestJudgeTable(t *testing.T) {
	for _, tc := range loadTable(t).Judge {
		t.Run(tc.Name, func(t *testing.T) {
			if got := Judge(tc.Checkout, tc.Hub); got != tc.Want {
				t.Errorf("Judge(%q, %+v) = %s, want %s", tc.Checkout, tc.Hub, got, tc.Want)
			}
		})
	}
}

func TestRefreshTable(t *testing.T) {
	for _, tc := range loadTable(t).Refresh {
		t.Run(tc.Name, func(t *testing.T) {
			host := &scripted{refreshCase: tc, pauses: 5}
			got := Refresh(host, tc.Checkout, tc.RequestedAt)
			if (got == nil) != (tc.Want == nil) || got != nil && *got != *tc.Want {
				t.Errorf("outcome = %+v, want %+v", got, tc.Want)
			}
			if !slices.Equal(host.actions, tc.Actions) {
				t.Errorf("actions = %q, want %q", host.actions, tc.Actions)
			}
		})
	}
}
