package hometasks

import (
	"cmp"
	"errors"
	"fmt"
	"maps"
	"slices"
	"time"
)

// recovered reports whether a job that looks healthy again ends the incident.
// Every cause seen during it must be settled.
func (t *Task) recovered(j JobFacts) bool {
	// A run in progress hides these two states from JobFaults.
	return j.Exists && j.State != "completed" && len(t.unsettled(j)) == 0
}

// unsettled returns the causes of this incident that these facts do not settle.
func (t *Task) unsettled(j JobFacts) (left []Fault) {
	// Older records do not say when the incident began, but it was no later
	// than their last change.
	start, err := ParseTime(cmp.Or(t.FaultSince, t.UpdatedAt))
	for _, kind := range faultKinds {
		cause, open := t.FaultCauses[kind.key]
		if open && kind.settled != nil && (err != nil || !kind.settled(j, start)) {
			left = append(left, Fault{kind.key, cause})
		}
	}
	return left
}

// recallCauses completes the record of an older build. Those kept the text of
// the shown cause only, and the first ones neither the other causes nor when
// the incident began.
func (t *Task) recallCauses() {
	if _, kept := t.FaultCauses[t.FaultKey]; kept || t.FaultKey == "" {
		return
	}
	faults := map[string]bool{t.FaultKey: t.FaultPinged}
	maps.Copy(faults, t.Faults)
	t.Faults, t.FaultCauses = faults, map[string]string{}
	for key := range faults {
		t.FaultCauses[key] = faultOf(key, "").Cause
	}
	t.FaultCauses[t.FaultKey] = t.FaultCause
	t.FaultSince = cmp.Or(t.FaultSince, t.UpdatedAt)
}

// pingedCauses names the causes that the owner was pinged about and that still
// have to be put right.
func (t *Task) pingedCauses() string {
	record := *t
	record.recallCauses()
	var pinged []Fault
	for _, kind := range faultKinds {
		if cause, open := record.FaultCauses[kind.key]; open && record.Faults[kind.key] {
			pinged = append(pinged, Fault{kind.key, cause})
		}
	}
	return causesText(pinged)
}

// noteFaults makes the causes that hold now, and those that still have to be
// put right, what the incident shows and remembers.
func (t *Task) noteFaults(held []Fault, facts JobFacts, now time.Time) {
	found := append(slices.Clone(held), t.unsettled(facts)...) // the text found now comes first
	var shown []Fault
	for _, kind := range faultKinds {
		if i := slices.IndexFunc(found, func(f Fault) bool { return f.Key == kind.key }); i >= 0 {
			shown = append(shown, found[i])
		}
	}
	if len(shown) == 0 {
		return // a run in progress hides whether the job is still gone or completed
	}
	if t.FaultKey == "" {
		t.FaultSince = cmp.Or(facts.CheckedAt, now.UTC().Format(time.RFC3339Nano))
	}
	if t.Faults == nil {
		t.Faults = map[string]bool{}
	}
	t.FaultCauses = map[string]string{}
	for _, fault := range shown {
		t.Faults[fault.Key] = t.Faults[fault.Key] // seen, even if no ping gets out
		t.FaultCauses[fault.Key] = fault.Cause
	}
	t.FaultKey, t.FaultCause, t.FaultPinged = shown[0].Key, causesText(shown), t.Faults[shown[0].Key]
	t.syncOpenState()
}

func (t *Task) faultClaim(key string) string {
	claim := claimKey("fault", key)
	if t.FaultSequence != 0 {
		claim = claimKey(claim, fmt.Sprint(t.FaultSequence))
	}
	return claim
}

// Advance only on confirmed recovery. Even an unacknowledged POST may
// have left a marker that must not suppress the next incident.
func (t *Task) clearFault() {
	for key := range t.Faults {
		t.ReleaseClaim(t.faultClaim(key))
	}
	t.FaultSequence++
	t.Faults, t.FaultCauses = nil, nil
	t.FaultKey, t.FaultCause, t.FaultPinged, t.FaultSince = "", "", false, ""
	t.syncOpenState()
}

// clockStep is how far ahead the last read may lie before the clock must have
// been set back. It is longer than a tick can hold on to its facts, so a small
// step does not let old ones through; at worst checks pause for this long.
const clockStep = 5 * time.Minute

// lateChecks is what LateChecks becomes with a check that found these facts.
func (t *Task) lateChecks(j JobFacts, now time.Time) int {
	if !j.late(now) || j.attended() {
		return 0
	}
	if !isAfter(t.JobCheckedAt, j.lateAt()) {
		return 1 // the checks before it were about an earlier run
	}
	return t.LateChecks + 1
}

// acceptFacts reports whether facts read at that time may still be used, and
// remembers them as the last ones if so. Ticks can overlap, and the child of a
// killed gateway can outlive it with facts from before the current state.
func (t *Task) acceptFacts(readAt string, now time.Time) bool {
	read, err := ParseTime(readAt)
	if err != nil {
		return true // not read from a job, or by a bridge that gives no time
	}
	if last, err := ParseTime(t.JobCheckedAt); err == nil && read.Before(last) && !last.After(now.Add(clockStep)) {
		return false
	}
	t.JobCheckedAt = readAt
	return true
}

// observeFaults records the causes that hold in the current incident, or its
// end when there are none and the facts settle it. Facts older than the last
// ones used for this task change nothing.
func (e *Env) observeFaults(current *Task, held []Fault, facts JobFacts, result *TickResult) error {
	var observed *Task
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.FaultSequence != current.FaultSequence ||
			t.Wake.JobID != current.Wake.JobID || t.Wake.SetupKey != current.Wake.SetupKey || t.FaultKey != current.FaultKey {
			return false, nil
		}
		before := *t
		if !t.acceptFacts(facts.CheckedAt, e.now()) {
			return false, nil
		}
		t.LateChecks = before.lateChecks(facts, e.now())
		checked := t.JobCheckedAt != before.JobCheckedAt || t.LateChecks != before.LateChecks
		if len(held) == 0 && t.FaultKey == "" {
			return checked, nil
		}
		observed = t
		t.recallCauses()
		if len(held) == 0 && t.recovered(facts) {
			t.clearFault()
		} else if t.noteFaults(held, facts, e.now()); t.FaultKey == before.FaultKey &&
			t.FaultCause == before.FaultCause && maps.Equal(t.FaultCauses, before.FaultCauses) {
			return checked, nil
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		return true, nil
	})
	if err != nil || observed == nil {
		return err
	}
	if observed.FaultKey == "" {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: recovered", observed.ID))
		return nil
	}
	return e.pingFaults(observed, held, result)
}

// pingFaults tells the owner about the causes that hold and that this incident
// has not pinged yet, all in one message.
func (e *Env) pingFaults(task *Task, held []Fault, result *TickResult) error {
	owed := map[string]Fault{}
	var claims []string
	for _, fault := range held {
		if !task.Faults[fault.Key] {
			claim := task.faultClaim(fault.Key)
			owed[claim], claims = fault, append(claims, claim)
		}
	}
	if len(claims) == 0 {
		return nil
	}
	faults := func(claims []string) (faults []Fault) {
		for _, claim := range claims {
			faults = append(faults, owed[claim])
		}
		return faults
	}
	delivered, _, err := e.postTogether(task, claims, func(claims []string) string {
		causes := causesText(faults(claims))
		return e.guided(task, FaultMessage(task, causes), broken(causes), len(claims))
	}, func(t *Task, claim string) bool {
		// A check with other findings since then sees to the ping itself.
		return t.FaultSequence == task.FaultSequence && t.FaultKey == task.FaultKey &&
			t.FaultCause == task.FaultCause && !t.Faults[owed[claim].Key]
	})
	if len(delivered) == 0 {
		return err
	}
	for _, fault := range faults(delivered) {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: broken (%s)", task.ID, fault.Key))
	}
	return errors.Join(err, WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || t.FaultSequence != task.FaultSequence || t.Faults == nil {
			return false, nil
		}
		for _, claim := range delivered {
			t.Faults[owed[claim].Key] = true
			t.ReleaseClaim(claim)
		}
		t.FaultPinged = t.Faults[t.FaultKey]
		return true, nil
	}))
}
