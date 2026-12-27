package generations

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestArrayFromRegistry(t *testing.T) {
	cases := []struct {
		name   string
		rows   []RegistryRow
		me     Me
		probes []Probe
		want   Array
	}{
		{
			name: "a lone original gateway",
			me:   Me{PID: 10, StartTime: 7, Attached: true},
			want: Array{{PID: 10, StartTime: 7, Attached: true, Live: true}},
		},
		{
			// PIDs wrap, so 20 can be spawned after 30.
			name: "spawn order outranks pid order",
			rows: []RegistryRow{
				{PID: 30, StartTime: 3, Predecessor: 10, Attached: true},
				{PID: 20, StartTime: 4, Predecessor: 30},
			},
			me: Me{PID: 20, StartTime: 4, Predecessor: 30, Attached: true},
			want: Array{
				{PID: 10, Draining: true, Live: true},
				{PID: 30, StartTime: 3, Predecessor: 10, SpawnSeq: 1, Attached: true, Draining: true, Live: true},
				{PID: 20, StartTime: 4, Predecessor: 30, SpawnSeq: 2, Attached: true, Live: true},
			},
		},
		{
			name: "my own drain and the hub's attach record both count",
			rows: []RegistryRow{{PID: 20, Predecessor: 10, Attached: true}},
			me:   Me{PID: 20, Predecessor: 10, Draining: true},
			want: Array{
				{PID: 10, Draining: true, Live: true},
				{PID: 20, Predecessor: 10, SpawnSeq: 1, Attached: true, Draining: true, Live: true},
			},
		},
		{
			name:   "a probed-dead original stays in the array as dead",
			rows:   []RegistryRow{{PID: 20, Predecessor: 10}},
			me:     Me{PID: 20, Predecessor: 10},
			probes: []Probe{{PID: 10, Live: false}, {PID: 77, Live: true}, {PID: 0, Live: true}},
			want: Array{
				{PID: 10, Draining: true},
				{PID: 20, Predecessor: 10, SpawnSeq: 1, Live: true},
			},
		},
		{
			name: "a row without a pid is ignored but keeps its place in spawn order",
			rows: []RegistryRow{{PID: 0, Predecessor: 5}, {PID: 20}},
			me:   Me{PID: 20},
			want: Array{{PID: 20, SpawnSeq: 2, Live: true}},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := ArrayFromRegistry(tc.rows, tc.me, tc.probes); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("array mismatch\n got %+v\nwant %+v", got, tc.want)
			}
		})
	}
}

// TestUnregisteredSuccessorPlacement covers a successor the hub never
// recorded: it must be placed between its predecessor and its own successor.
func TestUnregisteredSuccessorPlacement(t *testing.T) {
	cases := []struct {
		name    string
		rows    []RegistryRow
		me      Me
		wantSeq int
		newest  int
	}{
		{
			name:    "after its recorded predecessor",
			rows:    []RegistryRow{{PID: 20, Predecessor: 10}},
			me:      Me{PID: 15, Predecessor: 20},
			wantSeq: 2, newest: 15,
		},
		{
			name:    "after an original that has no record",
			me:      Me{PID: 15, Predecessor: 90},
			wantSeq: 1, newest: 15,
		},
		{
			name: "between its predecessor and its earliest successor",
			rows: []RegistryRow{
				{PID: 20, Predecessor: 10}, {PID: 0},
				{PID: 40, Predecessor: 30}, {PID: 50, Predecessor: 30},
			},
			me:      Me{PID: 30, Predecessor: 20, Draining: true},
			wantSeq: 2, newest: 50,
		},
		{
			name:    "oldest when no slot fits, so it can only wait longer",
			rows:    []RegistryRow{{PID: 20, Predecessor: 10}, {PID: 40, Predecessor: 30}},
			me:      Me{PID: 30, Predecessor: 20, Draining: true},
			wantSeq: 0, newest: 40,
		},
		{
			name:    "an original never outranks a successor it did not hear about",
			rows:    []RegistryRow{{PID: 20, Predecessor: 99}},
			me:      Me{PID: 99},
			wantSeq: 0, newest: 20,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			a := ArrayFromRegistry(tc.rows, tc.me, nil)
			if got := a.ByPID(tc.me.PID).SpawnSeq; got != tc.wantSeq {
				t.Errorf("spawn sequence = %d, want %d", got, tc.wantSeq)
			}
			if got := pidOf(a.NewestLive()); got != tc.newest {
				t.Errorf("newest live = %d, want %d", got, tc.newest)
			}
		})
	}
}

// TestEveryGenerationAgreesOnTheRestartTarget builds the array from each
// process's own point of view: a restart asked from any older generation
// must be forwarded to the same newest one, which runs its own restart.
func TestEveryGenerationAgreesOnTheRestartTarget(t *testing.T) {
	rows := []RegistryRow{
		{PID: 300, Predecessor: 100, Attached: true},
		{PID: 200, Predecessor: 300, Attached: true},
	}
	for _, tc := range []struct {
		me     Me
		target int
	}{
		{Me{PID: 100, Draining: true, Attached: true}, 200},
		{Me{PID: 300, Predecessor: 100, Draining: true, Attached: true}, 200},
		{Me{PID: 200, Predecessor: 300, Attached: true}, 0},
	} {
		a := ArrayFromRegistry(rows, tc.me, nil)
		if got := pidOf(a.NewestLiveOther(tc.me.PID)); got != tc.target {
			t.Errorf("restart target from %d = %d, want %d", tc.me.PID, got, tc.target)
		}
	}
}

// registryCase is one row of testdata/registry-cases.json, which
// tests/gateway/test_generations_contract.py replays too.
type registryCase struct {
	Name   string        `json:"name"`
	Rows   []RegistryRow `json:"rows"`
	Me     Me            `json:"me"`
	Probes []Probe       `json:"probes"`
	Expect struct {
		NewestLive     int   `json:"newest_live"`
		MayClaim       bool  `json:"may_claim"`
		MayStartShared bool  `json:"may_start_shared"`
		Ancestors      []int `json:"ancestors"`
	} `json:"expect"`
}

func TestRegistryGlueReplaysSharedTable(t *testing.T) {
	data, err := os.ReadFile("testdata/registry-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []registryCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("registry case table is empty")
	}
	for _, tc := range table.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			a := ArrayFromRegistry(tc.Rows, tc.Me, tc.Probes)
			me := tc.Me.PID
			if got := pidOf(a.NewestLive()); got != tc.Expect.NewestLive {
				t.Errorf("newest live = %d, want %d", got, tc.Expect.NewestLive)
			}
			if got := a.MayClaimAuthority(me); got != tc.Expect.MayClaim {
				t.Errorf("may claim = %v, want %v", got, tc.Expect.MayClaim)
			}
			if got := a.MayStartSharedAdapters(me); got != tc.Expect.MayStartShared {
				t.Errorf("may start shared = %v, want %v", got, tc.Expect.MayStartShared)
			}
			if got := a.AncestorsOf(me); !reflect.DeepEqual(got, tc.Expect.Ancestors) {
				t.Errorf("ancestors = %v, want %v", got, tc.Expect.Ancestors)
			}
		})
	}
}

// restartLine simulates the hub's registry over a line of restarts: every
// generation spawns the next one, and an exited generation takes its row, and
// the predecessor link in it, out of the snapshot.
type restartLine struct {
	home  string
	alive []bool // index 0 is the original gateway, which never has a row
}

func (l restartLine) pid(index int) int { return 100 + index }

func (l restartLine) rows() []RegistryRow {
	var rows []RegistryRow
	for index := 1; index < len(l.alive); index++ {
		if !l.alive[index] {
			continue
		}
		row := RegistryRow{
			PID: l.pid(index), Predecessor: l.pid(index - 1), Attached: true, Home: l.home,
		}
		for older := index - 1; older >= 0; older-- {
			if l.alive[older] {
				row.Ancestors = append(row.Ancestors, l.pid(older))
			}
		}
		rows = append(rows, row)
	}
	return rows
}

// TestNewestWaitsForEveryOlderGenerationWhicheverExits walks every
// combination of exited generations in a line of five. The newest one may
// connect a shared credential exactly when it is the last one running; every
// other survivor must leave the claim to it.
func TestNewestWaitsForEveryOlderGenerationWhicheverExits(t *testing.T) {
	const older = 4
	for exited := range 1 << older {
		line := restartLine{home: "/srv/main", alive: make([]bool, older+1)}
		line.alive[older] = true
		var probes []Probe
		alone := true
		for index := range older {
			line.alive[index] = exited&(1<<index) == 0
			alone = alone && !line.alive[index]
			probes = append(probes, Probe{PID: line.pid(index), Live: line.alive[index]})
		}
		rows := line.rows()
		for index, alive := range line.alive {
			if !alive {
				continue
			}
			me := Me{PID: line.pid(index), Attached: true, Home: line.home}
			if index > 0 {
				me.Predecessor = line.pid(index - 1)
			}
			a := ArrayFromRegistry(rows, me, probes)
			if got, want := a.MayClaimAuthority(me.PID), index == older; got != want {
				t.Errorf("alive %v: may %d claim = %v, want %v", line.alive, me.PID, got, want)
			}
			if index == older && a.MayStartSharedAdapters(me.PID) != alone {
				t.Errorf("alive %v: the newest may start shared adapters = %v, want %v",
					line.alive, !alone, alone)
			}
		}
	}
}

// lostRecords is a restart line in which hubs were replaced before they wrote
// the records of some generations. Behind such a gap a row's lineage ends, as
// it does in the hub: the hub knows the predecessor it was told about, and
// what that one descends from only if it has a record.
type lostRecords struct {
	restartLine
	recorded []bool // by index; the original gateway never has a record
}

func (l lostRecords) rows() []RegistryRow {
	// Another home's gateway comes first, so sequence and index differ.
	rows := []RegistryRow{{PID: 900, Predecessor: 899, Attached: true, Home: "/srv/other"}}
	for index := 1; index < len(l.alive); index++ {
		if !l.alive[index] || !l.recorded[index] {
			continue
		}
		row := RegistryRow{
			PID: l.pid(index), Predecessor: l.pid(index - 1), Attached: true, Home: l.home,
		}
		for older := index - 1; older >= 0; older-- {
			if l.alive[older] {
				row.Ancestors = append(row.Ancestors, l.pid(older))
			}
			if !l.recorded[older] {
				break
			}
		}
		rows = append(rows, row)
	}
	return rows
}

// array is the view of one generation: the hub's rows, and what its spawner
// handed down about the older ones that still run.
func (l lostRecords) array(index int) Array {
	me := Me{PID: l.pid(index), Attached: true, Home: l.home}
	if index > 0 {
		me.Predecessor = l.pid(index - 1)
	}
	var probes []Probe
	for older := index - 1; older >= 0; older-- {
		if l.alive[older] {
			me.Ancestors = append(me.Ancestors, l.pid(older))
		}
		probes = append(probes, Probe{PID: l.pid(older), Live: l.alive[older]})
	}
	return ArrayFromRegistry(l.rows(), me, probes)
}

// TestLostRecordsNeitherDuplicateNorStrandTheLine walks every combination of
// lost records and exited generations in a line of four. The newest one
// claims, and connects a shared credential exactly when it is the last one
// running. No older survivor starts a replacement beside it once it holds the
// PID file, and it takes no older holder for a newer generation.
func TestLostRecordsNeitherDuplicateNorStrandTheLine(t *testing.T) {
	const newest = 3
	for lost := range 1 << newest {
		for exited := range 1 << newest {
			line := lostRecords{
				restartLine: restartLine{home: "/srv/main", alive: make([]bool, newest+1)},
				recorded:    make([]bool, newest+1),
			}
			line.alive[newest] = true
			for index := range newest {
				line.alive[index] = exited&(1<<index) == 0
				line.recorded[index+1] = lost&(1<<index) == 0
			}
			me, a := line.pid(newest), line.array(newest)
			if !a.MayClaimAuthority(me) {
				t.Errorf("alive %v, recorded %v: the newest may not claim", line.alive, line.recorded)
			}
			alone := exited == 1<<newest-1
			if got := a.MayStartSharedAdapters(me); got != alone {
				t.Errorf("alive %v, recorded %v: the newest may start shared adapters = %v, want %v",
					line.alive, line.recorded, got, alone)
			}
			for index := range newest {
				if !line.alive[index] {
					continue
				}
				older := line.pid(index)
				if a.LineContinues(me, older) {
					t.Errorf("alive %v, recorded %v: the newest takes %d for a newer generation",
						line.alive, line.recorded, older)
				}
				if !line.array(index).LineContinues(older, me) {
					t.Errorf("alive %v, recorded %v: %d would start a replacement beside the newest",
						line.alive, line.recorded, older)
				}
			}
		}
	}
}

// TestHomesOfOneHubDecideApart puts the restart lines of two homes into one
// snapshot, in both spawn orders. Each home must get the answers it would get
// with a hub of its own.
func TestHomesOfOneHubDecideApart(t *testing.T) {
	mine := []RegistryRow{
		{PID: 11, Predecessor: 10, Attached: true, Home: "/srv/main", Ancestors: []int{10}},
		{PID: 12, Predecessor: 11, Attached: true, Home: "/srv/main", Ancestors: []int{11, 10}},
	}
	foreign := []RegistryRow{
		{PID: 21, Predecessor: 20, Attached: true, Home: "/srv/other", Ancestors: []int{20}},
	}
	probes := []Probe{{PID: 10, Live: true}, {PID: 20, Live: true}}
	for _, me := range []Me{
		{PID: 10, Draining: true, Home: "/srv/main"},
		{PID: 11, Predecessor: 10, Draining: true, Home: "/srv/main"},
		{PID: 12, Predecessor: 11, Attached: true, Home: "/srv/main"},
	} {
		alone := ArrayFromRegistry(mine, me, probes)
		for name, rows := range map[string][]RegistryRow{
			"foreign first": append(append([]RegistryRow{}, foreign...), mine...),
			"foreign last":  append(append([]RegistryRow{}, mine...), foreign...),
		} {
			shared := ArrayFromRegistry(rows, me, probes)
			if shared.ByPID(21) != nil || shared.ByPID(20) != nil {
				t.Errorf("%s: the array of %d holds another home's gateway: %+v", name, me.PID, shared)
			}
			if got, want := shared.MayClaimAuthority(me.PID), alone.MayClaimAuthority(me.PID); got != want {
				t.Errorf("%s: may %d claim = %v, want %v", name, me.PID, got, want)
			}
			if got, want := shared.MayStartSharedAdapters(me.PID), alone.MayStartSharedAdapters(me.PID); got != want {
				t.Errorf("%s: may %d start shared adapters = %v, want %v", name, me.PID, got, want)
			}
			if got, want := pidOf(shared.NewestLiveOther(me.PID)), pidOf(alone.NewestLiveOther(me.PID)); got != want {
				t.Errorf("%s: restart target from %d = %d, want %d", name, me.PID, got, want)
			}
		}
	}
}
