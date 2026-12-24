package hometasks

import (
	"cmp"
	"fmt"
	"time"
)

// recovered reports whether a job that looks healthy again ends the incident.
// Every cause seen during it must be settled.
func (t *Task) recovered(j JobFacts) bool {
	// A run in progress hides these two states from JobFault.
	if !j.Exists || j.State == "completed" {
		return false
	}
	// Older records do not say when the incident began, but it was no later
	// than their last change. They may also hold only the last cause.
	start, err := ParseTime(cmp.Or(t.FaultSince, t.UpdatedAt))
	if err != nil {
		return false
	}
	for cause, settled := range faultRecovery {
		if _, seen := t.Faults[cause]; (seen || t.FaultKey == cause) && !settled(j, start) {
			return false
		}
	}
	return true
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
	t.Faults = nil
	t.FaultKey, t.FaultCause, t.FaultPinged, t.FaultSince = "", "", false, ""
	t.syncOpenState()
}

// observeFault records a cause of the current incident, or its end when key
// is empty. since is when the facts behind it were read, if not just now.
func (e *Env) observeFault(current *Task, key, cause, since string, result *TickResult) error {
	if current.FaultKey == key && current.FaultCause == cause && current.FaultPinged {
		return nil
	}
	var observed *Task
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.FaultSequence != current.FaultSequence ||
			t.Wake.JobID != current.Wake.JobID || t.Wake.SetupKey != current.Wake.SetupKey || t.FaultKey != current.FaultKey {
			return false, nil
		}
		observed = t
		if t.FaultKey == key && t.FaultCause == cause {
			return false, nil
		}
		if key == "" {
			t.clearFault()
		} else {
			if t.Faults == nil {
				t.Faults = make(map[string]bool)
				// Older v1 records remember only the last reported cause.
				if t.FaultKey != "" {
					t.Faults[t.FaultKey] = t.FaultPinged
				}
			}
			if t.FaultKey == "" {
				t.FaultSince = cmp.Or(since, e.now().UTC().Format(time.RFC3339Nano))
			}
			t.FaultKey, t.FaultCause, t.FaultPinged = key, cause, t.Faults[key]
			t.Faults[key] = t.FaultPinged
			t.syncOpenState()
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		return true, nil
	})
	if err != nil || observed == nil {
		return err
	}
	if key == "" {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: recovered", observed.ID))
		return nil
	}
	if observed.FaultPinged {
		return nil
	}
	claim := observed.faultClaim(key)
	status, err := e.postOnce(observed, claim, FaultMessage(observed, cause), func(t *Task) bool {
		return t.FaultSequence == observed.FaultSequence && t.FaultKey == key && !t.FaultPinged
	})
	if err != nil || status == skipped {
		return err
	}
	result.Actions = append(result.Actions, fmt.Sprintf("task %s: broken (%s)", observed.ID, key))
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(observed.ID)
		if t == nil || t.FaultSequence != observed.FaultSequence || t.Faults == nil {
			return false, nil
		}
		t.Faults[key] = true
		if t.FaultKey == key {
			t.FaultPinged = true
		}
		t.ReleaseClaim(claim)
		return true, nil
	})
}
