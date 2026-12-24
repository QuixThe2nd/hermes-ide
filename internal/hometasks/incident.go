package hometasks

import (
	"fmt"
	"time"
)

func (t *Task) needsSuccessfulRun() bool {
	for _, key := range []string{FaultJobFailing, FaultJobError} {
		if _, seen := t.Faults[key]; seen || t.FaultKey == key {
			return true
		}
	}
	return false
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
	t.FaultKey, t.FaultCause, t.FaultPinged = "", "", false
	t.syncOpenState()
}

func (e *Env) observeFault(current *Task, key, cause string, result *TickResult) error {
	if current.FaultKey == key && current.FaultCause == cause && current.FaultPinged {
		return nil
	}
	var observed *Task
	changed := false
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.FaultSequence != current.FaultSequence ||
			t.Wake.JobID != current.Wake.JobID || t.Wake.SetupKey != current.Wake.SetupKey || t.FaultKey != current.FaultKey {
			return false, nil
		}
		observed = t
		changed = t.FaultKey != key || t.FaultCause != cause
		if !changed {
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
	if changed {
		e.refreshStateDisplay(observed)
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
