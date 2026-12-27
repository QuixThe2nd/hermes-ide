package generations

import (
	"encoding/json"
	"os"
	"testing"
)

// attachCase is one row of testdata/attach-cases.json, which
// tests/gateway/test_overlap_successor_registry.py replays too.
type attachCase struct {
	Name    string        `json:"name"`
	Records []SpawnRecord `json:"records"`
	Running map[int]int64 `json:"running"`
	Claim   AttachClaim   `json:"claim"`
	Verdict AttachVerdict `json:"verdict"`
}

func TestDecideAttachReplaysSharedTable(t *testing.T) {
	data, err := os.ReadFile("testdata/attach-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []attachCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("attach case table is empty")
	}
	for _, tc := range table.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			if got := DecideAttach(tc.Records, tc.Running, tc.Claim); got != tc.Verdict {
				t.Errorf("verdict = %q, want %q", got, tc.Verdict)
			}
		})
	}
}

// TestALostRecordNeverAttests walks every claim about one spawned successor,
// with and without its record. Without the record nothing is attested,
// whatever the claim says. With it, only the exact process is, and a claim
// that differs in any field is refused rather than taken for ordinary.
func TestALostRecordNeverAttests(t *testing.T) {
	const home, other = "/srv/main", "/srv/other"
	record := SpawnRecord{PID: 102, StartTime: 7, Predecessor: 101, Home: home}
	running := map[int]int64{101: 5, 102: 7, 103: 8}
	for _, pid := range []int{102, 103} {
		for _, start := range []int64{0, 6, 7, 8} {
			for _, claimed := range []string{home, other} {
				for _, peer := range []int{0, 102, 103} {
					claim := AttachClaim{
						PID: pid, StartTime: start, Home: claimed, Predecessor: 101, PeerPID: peer,
					}
					if got := DecideAttach(nil, running, claim); got != AttachOrdinary {
						t.Errorf("no record, %+v: verdict = %q, want %q", claim, got, AttachOrdinary)
					}
					got := DecideAttach([]SpawnRecord{record}, running, claim)
					exact := pid == 102 && start == 7 && claimed == home && peer != 103
					if (got == AttachAttested) != exact {
						t.Errorf("recorded, %+v: verdict = %q, exact match = %v", claim, got, exact)
					}
					// Only a gateway of a home without a record of its own is ordinary.
					if (got == AttachOrdinary) != (pid == 103 && claimed == other) {
						t.Errorf("recorded, %+v: verdict = %q", claim, got)
					}
				}
			}
		}
	}
}
