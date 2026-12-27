package generations

import "encoding/json"

// Lineage: what a gateway hands down to the successor it spawns.
//
// The hub knows the older generations of a line from the spawns it recorded.
// A hub that is replaced between a spawn and its record loses them, and with
// every generation that exits the remaining rows say less. The spawner knows
// them first hand, so it passes them on with the launch, and the successor
// feeds the ones that still run into ArrayFromRegistry as Me.Ancestors.
//
// The Python twin is lineage_for_successor in gateway/overlap_restart.py.
// Both replay testdata/lineage-cases.json.

// Process names one process of a restart line. The PID alone would also name
// whatever process gets it later; the start time tells the two apart.
type Process struct {
	PID       int
	StartTime int64
}

// MarshalJSON writes the pair [pid, start time], the form that the launch
// marker and the hub's registry file use.
func (p Process) MarshalJSON() ([]byte, error) {
	return json.Marshal([2]int64{int64(p.PID), p.StartTime})
}

// UnmarshalJSON reads the pair that MarshalJSON writes.
func (p *Process) UnmarshalJSON(data []byte) error {
	var pair [2]int64
	if err := json.Unmarshal(data, &pair); err != nil {
		return err
	}
	p.PID, p.StartTime = int(pair[0]), pair[1]
	return nil
}

// StillRunning keeps the processes of line that run, in their order. running
// maps the PID of every live process to its start time.
func StillRunning(line []Process, running map[int]int64) []Process {
	alive := make([]Process, 0, len(line))
	for _, p := range line {
		if p.StartTime > 0 && running[p.PID] == p.StartTime {
			alive = append(alive, p)
		}
	}
	return alive
}

// Lineage returns what me hands down: itself, then the older generations it
// inherited that still run, nearest first.
func Lineage(me Process, inherited []Process, running map[int]int64) []Process {
	return StillRunning(append([]Process{me}, inherited...), running)
}
