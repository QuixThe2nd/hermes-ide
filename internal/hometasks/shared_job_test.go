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

// Closing a task moves the job at once, without waiting for a check.
func TestCloseMovesTheSharedJob(t *testing.T) {
	_, e := legacyEnv(t)
	ids := sharedJob(t, e, 3)
	own := moveTo(t, e, "", ids[0]).Delivery
	for _, step := range []struct {
		closes int
		want   *JobTarget
	}{
		{1, nil}, // the job's own task is open
		{0, moveTo(t, e, own, ids[2])},
		{2, moveTo(t, e, moveTo(t, e, "", ids[2]).Delivery, ids[3])},
		{3, nil}, // the job goes as well
	} {
		closed, err := Finish(e, ids[step.closes], "over")
		if err != nil || !reflect.DeepEqual(closed.Retarget, step.want) {
			t.Errorf("close of task %d: moves to %+v, %v, want %+v", step.closes, closed.Retarget, err, step.want)
		}
	}
}

// deliveryMoves runs one check and returns where it has the shared job deliver.
func deliveryMoves(t *testing.T, e *Env, delivery string) []JobTarget {
	t.Helper()
	job := with(healthyJob(), func(j *JobFacts) { j.Delivery = delivery })
	return tickOK(t, e, map[string]JobFacts{"shared": job}).Retarget
}

// moveTo is the job's way from one place to the thread of an open task.
func moveTo(t *testing.T, e *Env, from, taskID string) *JobTarget {
	t.Helper()
	to := loadTask(t, e.Home, taskID)
	return &JobTarget{JobID: "shared", Previous: from,
		Delivery: "discord:" + to.ChannelID + ":" + to.ThreadID, URL: ThreadURL(e.GuildID, to.ThreadID)}
}

// A job made for a task that has closed delivers to one that is still open: a
// delivery to the closed task's thread would reopen it.
func TestSharedJobDeliversToAnOpenTask(t *testing.T) {
	_, e := legacyEnv(t)
	ids := sharedJob(t, e, 3)
	at := moveTo(t, e, "", ids[0]).Delivery
	finish := func(n int) {
		t.Helper()
		if _, err := Finish(e, ids[n], "over"); err != nil {
			t.Fatal(err)
		}
	}
	step := func(name string, want *JobTarget) {
		t.Helper()
		got := deliveryMoves(t, e, at)
		if want == nil {
			if got != nil {
				t.Errorf("%s: moves to %+v, want none", name, got)
			}
			return
		}
		if !reflect.DeepEqual(got, []JobTarget{*want}) {
			t.Errorf("%s: moves to %+v, want only %+v", name, got, *want)
		}
		at = want.Delivery
	}
	step("all open", nil)
	finish(1)
	step("another one closed", nil)
	finish(0)
	step("its own task closed", moveTo(t, e, at, ids[2]))
	step("settled", nil)
	finish(2)
	step("the one it moved to closed", moveTo(t, e, at, ids[3]))
	finish(3)
	step("none left", nil)
}

// An outcome that is saved but not delivered yet closes the thread soon.
func TestSharedJobLeavesAClosingTask(t *testing.T) {
	f, e := legacyEnv(t)
	ids := sharedJob(t, e, 1)
	want := moveTo(t, e, moveTo(t, e, "", ids[0]).Delivery, ids[1])
	f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
		refuse := method == "POST" && strings.Contains(path, loadTask(t, e.Home, ids[0]).ThreadID)
		if refuse {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"message": "down"})
		}
		return refuse
	}
	if closed, err := Finish(e, ids[0], "over"); err == nil || closed == nil {
		t.Fatalf("expected an undelivered close: %+v, %v", closed, err)
	}
	job := with(healthyJob(), func(j *JobFacts) { j.Delivery = want.Previous })
	result, err := Tick(e, map[string]JobFacts{"shared": job})
	if err != nil || !reflect.DeepEqual(result.Retarget, []JobTarget{*want}) {
		t.Errorf("moves to %+v, %v, want only %+v", result, err, *want)
	}
}

// Where a job the user made delivers is the user's business.
func TestJobOfTheUserKeepsItsDelivery(t *testing.T) {
	_, e := legacyEnv(t)
	ids := sharedJob(t, e, 2)
	editTask(t, e, ids[0], func(task *Task) { task.Wake.Kind, task.Wake.JobOwned = WakeExistingJob, false })
	for _, id := range ids {
		if got := deliveryMoves(t, e, "origin"); got != nil {
			t.Errorf("moves to %+v", got)
		}
		if _, err := Finish(e, id, "over"); err != nil {
			t.Fatal(err)
		}
	}
}
