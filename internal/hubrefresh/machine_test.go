package hubrefresh

import (
	"fmt"
	"slices"
	"sync"
	"testing"
)

// process is one hub process and the service manager that started it.
type process struct {
	pid     int
	sha     string
	state   HubState
	started float64
	owner   Scope
	hidden  bool // the kernel does not say which process listens
}

// service is the hub unit as one service manager knows it.
type service struct {
	killMode string
	restart  string
	ours     bool // serves this installation
	denied   bool // this user may not manage it
}

// machine behaves like a host: ending a hub frees its endpoint, units start
// hubs from the code on disk, and other gateways contend for the same lock.
type machine struct {
	mu       sync.Mutex // guards the state below
	turn     sync.Mutex // the lock gateways share
	hub      *process
	units    map[Scope]service
	starting Scope // unit that starts a hub once the endpoint is free
	disk     string
	spawns   bool
	broken   bool // hubs no longer start
	blind    bool // asking a service manager for the hub's process fails
	clock    float64
	lastPID  int

	held         bool
	ended        int
	unsafe       bool // the hub unit went down and took gateways with it
	endedUnowned int  // processes ended that were not the hub
}

const bootTime = 100.0

func newMachine(hub *process, units map[Scope]service) *machine {
	return &machine{hub: hub, units: units, disk: "new", clock: bootTime, lastPID: 100}
}

func (m *machine) launch(owner Scope) {
	m.lastPID++
	m.hub = &process{pid: m.lastPID, sha: m.disk, state: Answered, started: m.clock, owner: owner}
}

func (m *machine) end() {
	m.ended++
	owner := m.hub.owner
	m.hub = nil
	if owner != Detached && m.units[owner].restart == "always" {
		m.starting = owner
	}
}

func (m *machine) Probe() Hub {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.hub == nil {
		return Hub{State: Absent}
	}
	seen := Hub{State: m.hub.state, PID: m.hub.pid, Started: m.hub.started}
	if m.hub.hidden {
		seen.PID, seen.Started = 0, 0
	}
	if seen.State == Answered {
		seen.SHA = m.hub.sha
	}
	return seen
}

func (m *machine) Lock() string {
	m.turn.Lock()
	m.held = true
	return ""
}

func (m *machine) Unlock() {
	m.held = false
	m.turn.Unlock()
}

func (m *machine) InstalledScope() Scope {
	if _, ok := m.units[System]; !ok {
		return User
	}
	return System
}

func (m *machine) Serves(scope Scope) bool {
	unit, ok := m.units[scope]
	return ok && unit.ours && unit.restart == "always"
}

func (m *machine) MainPID(scope Scope) (int, string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.blind {
		return 0, "lookup failed"
	}
	if m.hub == nil || m.hub.owner != scope {
		return 0, ""
	}
	return m.hub.pid, ""
}

func (m *machine) InHubUnit(pid int) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.hub != nil && m.hub.pid == pid && m.hub.owner != Detached
}

func (m *machine) Property(scope Scope, name string) string {
	return map[string]string{
		"KillMode": m.units[scope].killMode,
		"Restart":  m.units[scope].restart,
	}[name]
}

func (m *machine) Restart(scope Scope) string {
	m.mu.Lock()
	defer m.mu.Unlock()
	unit := m.units[scope]
	if unit.denied {
		return "denied"
	}
	if unit.killMode != "process" {
		m.unsafe = true
	}
	if m.hub != nil && m.hub.owner == scope {
		m.end()
	}
	m.starting = scope
	return ""
}

func (m *machine) Stop(pid int) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.hub == nil || m.hub.pid != pid {
		m.endedUnowned++
		return false
	}
	if m.hub.owner != Detached && m.units[m.hub.owner].killMode != "process" {
		m.unsafe = true
	}
	m.end()
	return true
}

func (m *machine) CanSpawn() bool { return m.spawns }

// Pause lets time pass for this gateway. A unit takes the free endpoint.
func (m *machine) Pause() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.clock++
	if m.starting != Detached && m.hub == nil && !m.broken {
		m.launch(m.starting)
		m.starting = Detached
	}
	return m.clock < bootTime+20
}

// adapterConnects is the first adapter after a start: without a hub it starts
// one where that is allowed.
func (m *machine) adapterConnects() {
	if m.hub == nil && m.spawns {
		m.launch(Detached)
	}
}

// everyMachine calls visit with each combination of hub, unit and permissions.
func everyMachine(visit func(name string, build func() *machine)) {
	hubs := map[string]*process{
		"no hub":      nil,
		"old hub":     {pid: 50, sha: "old", state: Answered, started: 10},
		"legacy hub":  {pid: 50, state: Legacy, started: 10},
		"silent hub":  {pid: 50, sha: "old", state: Unreachable, started: 10},
		"unnamed hub": {pid: 50, state: Answered, started: 10},
		"hidden hub":  {pid: 50, sha: "old", state: Answered, started: 10, hidden: true},
		"current hub": {pid: 50, sha: "new", state: Answered, started: 10},
	}
	for hubName, hub := range hubs {
		for _, owner := range []Scope{Detached, System, User} {
			for _, installed := range []Scope{Detached, System, User} {
				if owner != Detached && owner != installed {
					continue // a hub cannot belong to a unit that does not exist
				}
				for _, killMode := range []string{"process", "control-group"} {
					for _, restart := range []string{"always", "no"} {
						for bits := range 32 {
							ours, denied, spawns, broken := bits&1 != 0, bits&2 != 0, bits&4 != 0, bits&8 != 0
							blind := bits&16 != 0
							name := fmt.Sprintf("%s/owner=%q/unit=%q/%s/%s/ours=%t/denied=%t/spawns=%t/broken=%t/blind=%t",
								hubName, owner, installed, killMode, restart, ours, denied, spawns, broken, blind)
							visit(name, func() *machine {
								var running *process
								if hub != nil {
									copied := *hub
									copied.owner = owner
									running = &copied
								}
								units := map[Scope]service{}
								if installed != Detached {
									units[installed] = service{killMode, restart, ours, denied}
								}
								m := newMachine(running, units)
								m.spawns, m.broken, m.blind = spawns, broken, blind
								return m
							})
						}
					}
				}
			}
		}
	}
}

// Whatever the machine looks like, one gateway start ends at most one process,
// only the hub, never gateways, and never a hub that nothing would replace.
func TestRefreshIsSafeOnEveryMachine(t *testing.T) {
	seen := 0
	everyMachine(func(name string, build func() *machine) {
		for _, checkout := range []string{"new", ""} {
			for _, requestedAt := range []float64{0, 5, 90} {
				seen++
				m := build()
				verdict := Judge(checkout, m.Probe())
				outcome := Refresh(m, checkout, requestedAt)
				fail := func(problem string) {
					t.Errorf("%s/checkout=%q/requested=%v: %s (outcome %+v)", name, checkout, requestedAt, problem, outcome)
				}
				if m.ended > 1 {
					fail("more than one hub was ended")
				}
				if m.unsafe {
					fail("ending the hub took gateways down")
				}
				if m.endedUnowned > 0 {
					fail("tried to end a process that is not the hub")
				}
				if m.held {
					fail("the lock was kept")
				}
				if m.ended == 1 && m.hub == nil && m.starting == Detached && !m.spawns {
					fail("no hub is left and nothing starts the next one")
				}
				if requestedAt == 0 && verdict != Replace && m.ended > 0 {
					fail("a hub was ended without reason")
				}
				if requestedAt == 0 && (verdict == Keep) != (outcome == nil) {
					fail("a report is due exactly when the hub is not known to be fine")
				}
				if requestedAt != 0 && outcome == nil {
					fail("a request went unanswered")
				}
				if outcome != nil && outcome.Warning == "" && requestedAt == 0 && m.ended != 1 {
					fail("claims a replacement that did not happen")
				}
			}
		}
	})
	if seen == 0 {
		t.Fatal("no machine was tried")
	}
}

// A replacement that worked is final: later gateway starts leave the hub alone.
func TestLaterStartsKeepTheNewHub(t *testing.T) {
	replaced := 0
	everyMachine(func(name string, build func() *machine) {
		m := build()
		if outcome := Refresh(m, "new", 0); outcome == nil || outcome.Warning != "" {
			return
		}
		replaced++
		m.adapterConnects()
		if m.hub == nil && !m.broken {
			t.Errorf("%s: no hub runs after a successful replacement", name)
		}
		for start := range 3 {
			if outcome := Refresh(m, "new", 0); outcome != nil || m.ended != 1 {
				t.Errorf("%s: start %d touched the new hub again: %+v", name, start, outcome)
			}
		}
	})
	if replaced == 0 {
		t.Fatal("no machine replaced its hub")
	}
}

// Gateways that restart together after an update replace their hub once.
func TestGatewaysSharingAHubReplaceItOnce(t *testing.T) {
	unit := service{killMode: "process", restart: "always", ours: true}
	for _, requestedAt := range []float64{0, 90} {
		for _, owner := range []Scope{System, User} {
			t.Run(fmt.Sprintf("%s/requested=%v", owner, requestedAt), func(t *testing.T) {
				old := &process{pid: 50, sha: "old", state: Answered, started: 10, owner: owner}
				m := newMachine(old, map[Scope]service{owner: unit})
				var gateways sync.WaitGroup
				for range 8 {
					gateways.Add(1)
					go func() {
						defer gateways.Done()
						if outcome := Refresh(m, "new", requestedAt); outcome != nil && outcome.Warning != "" {
							t.Errorf("unexpected warning: %s", outcome.Warning)
						}
					}()
				}
				gateways.Wait()
				if m.ended != 1 || m.hub == nil || m.hub.sha != "new" {
					t.Errorf("ended %d hubs, now running %+v", m.ended, m.hub)
				}
			})
		}
	}
}

// Without a service manager, as on macOS, an outdated hub is replaced once
// however many gateways start, provided the kernel names its process. When it
// does not, every start says so and none guesses which process to end.
func TestHubWithoutAServiceManager(t *testing.T) {
	unknown := Outcome{Warning: "could not tell which code the Discord hub runs; it was left running"}
	for _, state := range []HubState{Answered, Legacy} {
		for _, hidden := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/hidden=%t", state, hidden), func(t *testing.T) {
				m := newMachine(&process{pid: 50, sha: "old", state: state, started: 10, hidden: hidden}, nil)
				m.spawns = true
				var reports []Outcome
				for range 3 {
					outcomes := make(chan *Outcome, 4)
					for range cap(outcomes) {
						go func() { outcomes <- Refresh(m, "new", 0) }()
					}
					for range cap(outcomes) {
						if outcome := <-outcomes; outcome != nil {
							reports = append(reports, *outcome)
						}
					}
					m.adapterConnects()
				}
				want, ended, runs := []Outcome{{OldPID: 50}}, 1, "new"
				if hidden {
					want, ended, runs = slices.Repeat([]Outcome{unknown}, 12), 0, "old"
				}
				if !slices.Equal(reports, want) {
					t.Errorf("reports = %+v, want %+v", reports, want)
				}
				if m.ended != ended || m.hub.sha != runs {
					t.Errorf("ended %d hubs, now running %+v", m.ended, m.hub)
				}
			})
		}
	}
}

// A failed lookup says nothing about the hub. It is kept only where it shares
// the unit with gateways; elsewhere, as in a container without a service
// manager, the lookup makes no difference.
func TestFailedLookupsOnlyKeepHubsInsideTheUnit(t *testing.T) {
	kept, replaced := 0, 0
	everyMachine(func(name string, build func() *machine) {
		blind, sighted := build(), build()
		blind.blind, sighted.blind = true, false
		if Judge("new", blind.Probe()) != Replace {
			return
		}
		inside := blind.InHubUnit(50)
		got, want := Refresh(blind, "new", 0), Refresh(sighted, "new", 0)
		if inside {
			kept++
			if blind.ended != 0 || got.Warning == "" {
				t.Errorf("%s: ended %d hubs with outcome %+v", name, blind.ended, got)
			}
			return
		}
		replaced += blind.ended
		if *got != *want || blind.ended != sighted.ended {
			t.Errorf("%s: outcome = %+v, but %+v with a working lookup", name, got, want)
		}
	})
	if kept == 0 || replaced == 0 {
		t.Fatalf("kept %d and replaced %d hubs", kept, replaced)
	}
}

// An older generation still finishing its start must not undo the update.
func TestOlderGatewayDoesNotDowngradeTheHub(t *testing.T) {
	unit := service{killMode: "process", restart: "always", ours: true}
	m := newMachine(&process{pid: 50, sha: "new", state: Answered, started: 10, owner: System},
		map[Scope]service{System: unit})
	if outcome := Refresh(m, "", 0); outcome != nil || m.ended != 0 {
		t.Errorf("a gateway whose checkout moved ended the hub: %+v", outcome)
	}
}

// A hub started from code that moved on again is reported, not chased.
func TestCheckoutMovingDuringTheRestartIsNotRetried(t *testing.T) {
	unit := service{killMode: "process", restart: "always", ours: true}
	m := newMachine(&process{pid: 50, sha: "old", state: Answered, started: 10, owner: System},
		map[Scope]service{System: unit})
	m.disk = "newer"
	outcome := Refresh(m, "new", 0)
	if m.ended != 1 || outcome == nil || outcome.NewPID != m.hub.pid || outcome.Warning == "" {
		t.Errorf("ended %d hubs with outcome %+v", m.ended, outcome)
	}
}

// The wait for the next hub ends with the time this gateway start has.
func TestWaitingForTheNextHubIsBounded(t *testing.T) {
	unit := service{killMode: "process", restart: "always", ours: true}
	m := newMachine(&process{pid: 50, sha: "old", state: Answered, started: 10, owner: User},
		map[Scope]service{User: unit})
	m.broken = true
	outcome := Refresh(m, "new", 0)
	if waited := m.clock - bootTime; waited > 20 {
		t.Errorf("waited %v beyond the budget", waited)
	}
	if outcome == nil || outcome.OldPID != 50 || outcome.NewPID != 0 || outcome.Warning == "" {
		t.Errorf("a hub that never came back was not reported: %+v", outcome)
	}
}
