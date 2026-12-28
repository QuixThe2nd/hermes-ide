// Package hubrefresh decides when a starting gateway replaces the running
// Discord hub, and how. The hub is a separate long-lived process holding the
// platform adapters, so an update that only restarts gateways leaves the old
// adapter code running.
//
// gateway/hub_refresh.py is the Python twin. Both replay
// testdata/refresh_cases.json against a simulated host.
//
// Contract:
//   - At most one replacement per call, and one call per gateway start.
//   - Without a request, only a hub known to run other code than this gateway
//     is replaced. A gateway that does not know its own code, or whose
//     checkout moved under it, passes checkout "" and replaces nothing, so an
//     older generation cannot downgrade a newer hub.
//   - Gateways sharing a hub take turns and look again once it is their turn,
//     so together they replace it once.
//   - The hub is the process listening on its socket, never a name match. A
//     service manager is used only when it names that same process, or serves
//     this installation and can start the next hub.
//   - A hub is left running when nothing could start the next one, or when
//     stopping it would take gateways down with it. That includes a hub inside
//     the hub unit while the service manager cannot be asked about it. A failed
//     lookup alone keeps no hub: machines without a service manager have
//     nothing else to offer.
package hubrefresh

import "fmt"

// Unit is the service that runs the hub where a service manager is used.
const Unit = "hermes-discord-hub.service"

// HubState is what asking the hub endpoint for its build produced.
type HubState string

const (
	// Absent: nothing listens, so the next hub starts from current code.
	Absent HubState = "absent"
	// Unreachable: something listens but did not answer in time.
	Unreachable HubState = "unreachable"
	// Legacy: the hub refused the question, so it predates build reporting.
	Legacy HubState = "legacy"
	// Answered: the hub replied. SHA is "" when it cannot tell its own build.
	Answered HubState = "answered"
)

// Hub is one look at the hub endpoint. PID is the listening process as the
// kernel reports it, or 0 when unknown. Started is when that process began.
type Hub struct {
	State   HubState `json:"state"`
	PID     int      `json:"pid"`
	SHA     string   `json:"sha"`
	Started float64  `json:"started"`
}

// Scope is a service manager that may own the hub unit.
type Scope string

const (
	System Scope = "system"
	User   Scope = "user"
	// Detached: no service manager is involved.
	Detached Scope = ""
)

var scopes = []Scope{System, User}

// Host is the machine the gateway runs on.
type Host interface {
	Probe() Hub
	// Lock waits a bounded time for the other gateways that share the hub and
	// returns why it gave up, or "".
	Lock() string
	Unlock()
	// InstalledScope is where the hub unit lives when no hub process can tell.
	InstalledScope() Scope
	// Serves reports whether the hub unit in scope belongs to this
	// installation and keeps starting its hub until that succeeds.
	Serves(scope Scope) bool
	// MainPID is the hub unit's process, or 0 when it definitely has none. A
	// reason means the lookup failed and nothing is known.
	MainPID(scope Scope) (pid int, failure string)
	// InHubUnit reports whether pid runs inside the hub unit of any service
	// manager, as the kernel sees it. False when that cannot be read.
	InHubUnit(pid int) bool
	// Property reads one property of the hub unit, or "" when unavailable.
	Property(scope Scope, name string) string
	// Restart restarts the hub unit and returns why it could not, or "".
	Restart(scope Scope) string
	// Stop ends pid, and nothing else, after proving it is this user's hub.
	Stop(pid int) bool
	// CanSpawn reports whether adapters may start a detached hub themselves.
	CanSpawn() bool
	// Pause waits one poll interval; false means the time for this gateway
	// start is used up.
	Pause() bool
}

// Verdict is what comparing builds concludes.
type Verdict string

const (
	Keep Verdict = "keep"
	// Unclear hubs are reported and left alone. Replacing a hub that cannot
	// name its build would repeat on every gateway start.
	Unclear Verdict = "unclear"
	Replace Verdict = "replace"
)

// Judge compares the hub's build with checkout, the code this gateway runs.
func Judge(checkout string, hub Hub) Verdict {
	switch {
	case checkout == "", hub.State == Absent, hub.State == Answered && hub.SHA == checkout:
		return Keep
	case hub.PID == 0:
		return Unclear
	case hub.State == Legacy, hub.State == Answered && hub.SHA != "":
		return Replace
	}
	return Unclear
}

// Outcome describes a replacement, or a hub that was due one and kept running.
// An empty Warning means it worked. NewPID is 0 while the next hub is left for
// the first adapter that connects to start.
type Outcome struct {
	OldPID  int    `json:"old_pid"`
	NewPID  int    `json:"new_pid"`
	Warning string `json:"warning"`
}

// Refresh replaces the hub at most once and returns nil when nothing is owed.
// requestedAt is when someone asked for a new hub whatever code the current one
// runs, or 0. A hub that started since then already satisfies the request.
func Refresh(host Host, checkout string, requestedAt float64) *Outcome {
	requested := requestedAt != 0
	if !requested && Judge(checkout, host.Probe()) == Keep {
		return nil
	}
	if why := host.Lock(); why != "" {
		return &Outcome{Warning: why}
	}
	defer host.Unlock()
	hub := host.Probe()
	verdict := Judge(checkout, hub)
	switch {
	case requested && verdict != Replace && hub.Started > requestedAt:
		return &Outcome{NewPID: hub.PID}
	case requested && hub.PID == 0:
		return bounceUnit(host)
	case !requested && verdict == Keep:
		return nil
	case !requested && verdict == Unclear:
		return &Outcome{OldPID: hub.PID,
			Warning: "could not tell which code the Discord hub runs; it was left running"}
	}
	next, why := replace(host, hub.PID)
	if why == "" && Judge(checkout, next) == Replace {
		why = fmt.Sprintf("the new Discord hub (pid %d) still runs different code than this gateway", next.PID)
	}
	return &Outcome{OldPID: hub.PID, NewPID: next.PID, Warning: why}
}

// replace ends the hub running as old. Unless adapters start the next hub
// themselves, it returns once that one listens.
func replace(host Host, old int) (Hub, string) {
	scope, failed := Detached, ""
	for _, candidate := range scopes {
		pid, failure := host.MainPID(candidate)
		if pid == old {
			scope = candidate
			break
		}
		if failed == "" {
			failed = failure
		}
	}
	stop := scope == Detached
	if stop && failed != "" && host.InHubUnit(old) {
		return Hub{}, fmt.Sprintf("could not tell whether replacing the Discord hub (pid %d) would end gateways; "+
			"it was left running: %s", old, failed)
	}
	if stop && !host.CanSpawn() {
		for _, candidate := range scopes {
			if host.Serves(candidate) {
				scope = candidate
				break
			}
		}
		if scope == Detached {
			return Hub{}, fmt.Sprintf(
				"no hub service is installed to replace the Discord hub (pid %d); it was left running", old)
		}
	}
	if scope != Detached {
		if why := endsGateways(host, scope, old); why != "" {
			return Hub{}, why
		}
		// Before ending a hub the unit does not own: a unit that cannot be
		// started must not cost the running one.
		if why := host.Restart(scope); why != "" {
			if stop || host.Property(scope, "Restart") != "always" {
				return Hub{}, why
			}
			// A gateway may own the hub process without being allowed to manage
			// its unit, which starts the next hub once that process ends.
			stop = true
		}
	}
	if stop && !host.Stop(old) {
		return Hub{}, fmt.Sprintf("could not confirm and stop the Discord hub (pid %d); it was left running", old)
	}
	for {
		next := host.Probe()
		if next.PID != 0 && next.PID != old || scope == Detached && next.State == Absent {
			return next, ""
		}
		if !host.Pause() {
			switch {
			case next.PID == old:
				return Hub{}, fmt.Sprintf("the Discord hub (pid %d) is still running after a restart", old)
			case next.State == Absent:
				return Hub{}, fmt.Sprintf("the Discord hub (pid %d) stopped but the next one is not listening yet", old)
			}
			return Hub{}, fmt.Sprintf("could not confirm that the Discord hub (pid %d) was replaced", old)
		}
	}
}

// endsGateways explains why restarting the unit is unsafe, or returns "". The
// hub starts successor gateways inside its own unit, so any KillMode but
// "process" takes them down with it.
func endsGateways(host Host, scope Scope, old int) string {
	if host.Property(scope, "KillMode") == "process" {
		return ""
	}
	return fmt.Sprintf("restarting %s could end gateways too; the Discord hub (pid %d) was left running, "+
		"and `hermes gateway install` updates the service", Unit, old)
}

// bounceUnit serves a request while no hub listens. Only the unit can be meant.
func bounceUnit(host Host) *Outcome {
	scope := host.InstalledScope()
	old, failure := host.MainPID(scope)
	if failure != "" {
		return &Outcome{Warning: failure}
	}
	if old == 0 {
		return &Outcome{Warning: Unit + " is not running"}
	}
	if why := endsGateways(host, scope, old); why != "" {
		return &Outcome{OldPID: old, Warning: why}
	}
	if why := host.Restart(scope); why != "" {
		return &Outcome{OldPID: old, Warning: why}
	}
	for {
		if pid, _ := host.MainPID(scope); pid != 0 && pid != old {
			return &Outcome{OldPID: old, NewPID: pid}
		}
		if !host.Pause() {
			return &Outcome{OldPID: old,
				Warning: fmt.Sprintf("MainPID unchanged after restarting %s (pid %d)", Unit, old)}
		}
	}
}
