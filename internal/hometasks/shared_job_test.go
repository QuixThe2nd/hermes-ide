package hometasks

import (
	"net/http"
	"reflect"
	"strings"
	"testing"
)

// sharedJob is a cron job this feature created for the first task and that the
// other tasks link as well.
func sharedJob(t *testing.T, e *Env, others int) (ids []string) {
	t.Helper()
	in := baseCreate()
	in.Wake = Wake{Kind: WakeJob}
	owner := createOK(t, e, in).Task.ID
	if _, err := LinkJob(e, owner, "shared"); err != nil {
		t.Fatal(err)
	}
	ids = append(ids, owner)
	for range others {
		in.Wake = Wake{Kind: WakeExistingJob, JobID: "shared"}
		ids = append(ids, createOK(t, e, in).Task.ID)
	}
	return ids
}

func removals(t *testing.T, e *Env, taskID string) []Removal {
	t.Helper()
	pending, err := Removals(e, taskID)
	if err != nil {
		t.Fatal(err)
	}
	return pending
}

// The job goes with the last task that links it, whichever that is.
func TestSharedJobGoesWithItsLastTask(t *testing.T) {
	for name, order := range map[string][]int{
		"owner first": {0, 1, 2}, "owner in between": {1, 0, 2}, "owner last": {2, 1, 0},
	} {
		for _, state := range []string{StateDone, StateDropped} {
			t.Run(name+", "+state, func(t *testing.T) {
				_, e := legacyEnv(t)
				ids := sharedJob(t, e, 2)
				// Tasks without that job, or no longer open, do not keep it.
				unrelated := createOK(t, e, baseCreate()).Task.ID
				for i, n := range order {
					closed, err := closeWith(e, ids[n], state, "over")
					if err != nil {
						t.Fatal(err)
					}
					var want []Removal
					wantID := ""
					if i == len(order)-1 {
						want, wantID = []Removal{{TaskID: ids[0], JobID: "shared"}}, "shared"
					}
					if closed.RemoveJobID != wantID {
						t.Errorf("close %d: job to remove = %q, want %q", i+1, closed.RemoveJobID, wantID)
					}
					for _, scope := range []string{"", ids[n]} {
						if got := removals(t, e, scope); !reflect.DeepEqual(got, want) {
							t.Errorf("close %d: removals(%q) = %v, want %v", i+1, scope, got, want)
						}
					}
				}
				if got := removals(t, e, unrelated); got != nil {
					t.Errorf("an unrelated task removes %v", got)
				}
				if err := Removed(e, Removal{TaskID: ids[0], JobID: "shared"}); err != nil {
					t.Fatal(err)
				}
				if got := removals(t, e, ""); got != nil {
					t.Errorf("still to be removed: %v", got)
				}
			})
		}
	}
}

// A job the user made is never removed, however many tasks link it.
func TestSharedJobOfTheUserStays(t *testing.T) {
	_, e := legacyEnv(t)
	ids := sharedJob(t, e, 2)
	editTask(t, e, ids[0], func(task *Task) { task.Wake.Kind, task.Wake.JobOwned = WakeExistingJob, false })
	for _, id := range ids {
		closed, err := Finish(e, id, "over")
		if err != nil || closed.RemoveJobID != "" || removals(t, e, "") != nil {
			t.Fatalf("close of %s: %+v, %v, removals %v", id, closed, err, removals(t, e, ""))
		}
	}
}

// Two tasks close at once: the first is still being delivered while the second
// closes. An outcome that is only saved keeps the job until it is delivered.
func TestSharedJobOverlappingCloses(t *testing.T) {
	for name, order := range map[string][2]int{"owner outer": {0, 1}, "owner inner": {1, 0}} {
		t.Run(name, func(t *testing.T) {
			f, e := legacyEnv(t)
			ids := sharedJob(t, e, 1)
			outer, inner := ids[order[0]], ids[order[1]]
			var during *CloseResult
			f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
				if during == nil && method == "POST" && strings.Contains(path, loadTask(t, e.Home, outer).ThreadID) {
					during = &CloseResult{}
					var err error
					if during, err = Finish(e, inner, "over"); err != nil {
						t.Error(err)
					}
				}
				return false
			}
			last, err := Finish(e, outer, "over")
			if err != nil || during == nil {
				t.Fatalf("overlap: %v, inner close %v", err, during)
			}
			if during.RemoveJobID != "" || last.RemoveJobID != "shared" {
				t.Errorf("job to remove = %q for the first to close and %q for the last", during.RemoveJobID, last.RemoveJobID)
			}
		})
		t.Run(name+", delivered by a check", func(t *testing.T) {
			f, e := legacyEnv(t)
			ids := sharedJob(t, e, 1)
			pending, other := ids[order[0]], ids[order[1]]
			f.FailPosts = 1
			if closed, err := Finish(e, pending, "over"); err == nil || closed == nil || closed.RemoveJobID != "" {
				t.Fatalf("undelivered close: %+v, %v", closed, err)
			}
			if closed, err := Finish(e, other, "over"); err != nil || closed.RemoveJobID != "" || removals(t, e, "") != nil {
				t.Fatalf("close beside a pending one: %+v, %v, removals %v", closed, err, removals(t, e, ""))
			}
			tickOK(t, e, map[string]JobFacts{"shared": healthyJob()})
			if got, want := removals(t, e, ""), []Removal{{TaskID: ids[0], JobID: "shared"}}; !reflect.DeepEqual(got, want) {
				t.Errorf("removals = %v, want %v", got, want)
			}
		})
	}
}
