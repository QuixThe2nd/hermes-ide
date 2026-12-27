package generations

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestLineageReplaysSharedTable(t *testing.T) {
	data, err := os.ReadFile("testdata/lineage-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []struct {
			Name       string        `json:"name"`
			Me         Process       `json:"me"`
			Inherited  []Process     `json:"inherited"`
			Running    map[int]int64 `json:"running"`
			HandedDown []Process     `json:"handed_down"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("lineage case table is empty")
	}
	for _, tc := range table.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			if got := Lineage(tc.Me, tc.Inherited, tc.Running); !reflect.DeepEqual(got, tc.HandedDown) {
				t.Errorf("handed down %v, want %v", got, tc.HandedDown)
			}
		})
	}
}

// TestLineageAloneKeepsTheSharedCredentialExclusive runs a line of four
// restarts whose hub never recorded one of them. Every older generation exits
// at any point after it spawned its successor, or not at all. At each step
// exactly one live generation may hold a shared credential, the oldest, and
// only the newest may claim.
func TestLineageAloneKeepsTheSharedCredentialExclusive(t *testing.T) {
	const line = 4
	schedules := 1
	for range line - 1 {
		schedules *= line
	}
	for schedule := range schedules {
		var exitStep [line]int // the last step at which each generation runs
		for index, rest := 0, schedule; index < line-1; index, rest = index+1, rest/line {
			exitStep[index] = max(index, rest%line) // it runs until it has spawned
		}
		exitStep[line-1] = line
		running := map[int]int64{}
		inherited := make([][]Process, line)
		for step := range line {
			for index := range step {
				if exitStep[index] < step {
					delete(running, 100+index)
				}
			}
			running[100+step] = int64(1 + step)
			oldest := true
			for index := range step + 1 {
				pid := 100 + index
				if _, alive := running[pid]; !alive {
					continue
				}
				me := Me{PID: pid, Attached: true, Home: "/srv/main"}
				var probes []Probe
				if index > 0 {
					_, alive := running[pid-1]
					me.Predecessor = pid - 1
					probes = []Probe{{PID: pid - 1, Live: alive}}
				}
				for _, older := range StillRunning(inherited[index], running) {
					me.Ancestors = append(me.Ancestors, older.PID)
				}
				a := ArrayFromRegistry(nil, me, probes)
				if got := a.MayStartSharedAdapters(pid); got != oldest {
					t.Errorf("exits %v, step %d: %d may hold the credential = %v, want %v",
						exitStep, step, pid, got, oldest)
				}
				if index == step && !a.MayClaimAuthority(pid) {
					t.Errorf("exits %v, step %d: the newest, %d, may not claim", exitStep, step, pid)
				}
				oldest = false
			}
			if step+1 < line {
				inherited[step+1] = Lineage(Process{PID: 100 + step, StartTime: int64(1 + step)}, inherited[step], running)
			}
		}
	}
}

// TestProcessTravelsAsAPair: the Python side writes and reads [pid, start].
func TestProcessTravelsAsAPair(t *testing.T) {
	data, err := json.Marshal([]Process{{PID: 102, StartTime: 7}, {PID: 101, StartTime: 5}})
	if err != nil || string(data) != "[[102,7],[101,5]]" {
		t.Errorf("wire form = %s, %v", data, err)
	}
	var p Process
	if err := json.Unmarshal([]byte(`{"pid": 102}`), &p); err == nil {
		t.Errorf("an object was read as %v", p)
	}
}
