package generations

import (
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
