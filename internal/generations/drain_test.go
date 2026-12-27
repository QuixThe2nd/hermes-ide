package generations

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"os"
	"slices"
	"testing"
)

// drainTable is testdata/drain-cases.json. The Python twin replays the same
// file in tests/gateway/test_generations_drain.py; a case failing only there
// means the twin drifted.
type drainTable struct {
	Arrays []struct {
		Name        string `json:"name"`
		Generations Array  `json:"generations"`
		State       struct {
			PlainShutdown     bool `json:"plain_shutdown"`
			SuccessorStarted  bool `json:"successor_started"`
			SuccessorSpawning bool `json:"successor_spawning"`
		} `json:"state"`
		Me    int  `json:"me"`
		Newer int  `json:"newer"`
		Taker bool `json:"taker"`
	} `json:"arrays"`
	Handoffs []struct {
		Name string `json:"name"`
		RoutingState
		Trail     []string `json:"trail"`
		StartTime int64    `json:"start_time"`
		Home      string   `json:"home"`
		Barred    []string `json:"barred"`
		Receiver  string   `json:"receiver"`
	} `json:"handoffs"`
	Holders []struct {
		Name string `json:"name"`
		RoutingState
		Sender    string `json:"sender"`
		TargetPID int    `json:"target_pid"`
		Holder    string `json:"holder"`
	} `json:"holders"`
	Placements []struct {
		Stored    bool      `json:"stored"`
		Internal  bool      `json:"internal"`
		Queued    bool      `json:"queued"`
		Placement Placement `json:"placement"`
	} `json:"placements"`
}

func loadDrainTable(t *testing.T) drainTable {
	t.Helper()
	raw, err := os.ReadFile("testdata/drain-cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table drainTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(table.Arrays) == 0 || len(table.Handoffs) == 0 || len(table.Holders) == 0 ||
		len(table.Placements) == 0 {
		t.Fatal("shared table is empty")
	}
	return table
}

func TestDrainSharedArrays(t *testing.T) {
	for _, tc := range loadDrainTable(t).Arrays {
		t.Run(tc.Name, func(t *testing.T) {
			if got := pidOf(tc.Generations.NewerThan(tc.Me)); got != tc.Newer {
				t.Errorf("NewerThan = %d, want %d", got, tc.Newer)
			}
			st := DrainState{
				Restarting:        !tc.State.PlainShutdown,
				SuccessorStarted:  tc.State.SuccessorStarted,
				SuccessorSpawning: tc.State.SuccessorSpawning,
			}
			if got := TakerExpected(st, tc.Generations, tc.Me); got != tc.Taker {
				t.Errorf("TakerExpected = %v, want %v", got, tc.Taker)
			}
		})
	}
}

func TestDrainSharedHandoffs(t *testing.T) {
	for _, tc := range loadDrainTable(t).Handoffs {
		t.Run(tc.Name, func(t *testing.T) {
			barred := HandoffBarred(tc.RoutingState, "s", tc.Trail, tc.StartTime, tc.Home)
			if !slices.Equal(barred, tc.Barred) {
				t.Errorf("HandoffBarred = %v, want %v", barred, tc.Barred)
			}
			if got, _ := Route(tc.RoutingState, "s", barred, 0); got != tc.Receiver {
				t.Errorf("Route = %q, want %q", got, tc.Receiver)
			}
		})
	}
}

func TestDrainSharedHolders(t *testing.T) {
	for _, tc := range loadDrainTable(t).Holders {
		if got := Holder(tc.RoutingState, tc.Sender, tc.TargetPID); got.ID != tc.Holder {
			t.Errorf("%s: Holder = %q, want %q", tc.Name, got.ID, tc.Holder)
		}
	}
}

func TestDrainSharedPlacements(t *testing.T) {
	seen := map[[3]bool]bool{}
	for _, tc := range loadDrainTable(t).Placements {
		seen[[3]bool{tc.Stored, tc.Internal, tc.Queued}] = true
		if got := Place(tc.Stored, tc.Internal, tc.Queued); got != tc.Placement {
			t.Errorf("Place(stored=%v, internal=%v, queued=%v) = %q, want %q",
				tc.Stored, tc.Internal, tc.Queued, got, tc.Placement)
		}
	}
	if len(seen) != 8 {
		t.Errorf("the table covers %d of 8 inputs", len(seen))
	}
}

// simGateway is one process of the random overlap simulation below.
type simGateway struct {
	pid, predecessor int
	home, id         string
	live, attached   bool
	draining         bool
	spawning         bool        // its restart began, the successor process does not exist yet
	successor        *simGateway // the process it spawned, until its watcher noticed the exit
	turns            map[string]bool
	parked           []*simEvent
}

// simEvent carries what the hub stamps on a record: the handoff trail and the
// gateway it last belonged to (nil for a message straight from the platform).
type simEvent struct {
	n       int
	session string
	trail   []string
	sender  *simGateway
	ranOn   *simGateway
}

// simHub is the overlap as the hub and its gateways see it. PIDs double as
// start times and spawn sequences: both only ever grow within the simulation.
type simHub struct {
	t        *testing.T
	rng      *rand.Rand
	gateways []*simGateway
	order    []*simGateway // attach order, oldest first
	owners   map[string]string
	held     []*simEvent
	served   map[int]int // event → times a turn received it
	events   int
	ids      int
}

func newSimHub(t *testing.T) *simHub {
	return &simHub{t: t, owners: map[string]string{}, served: map[int]int{}}
}

func (h *simHub) live(home string) []*simGateway {
	var out []*simGateway
	for _, g := range h.gateways {
		if g.live && (home == "" || g.home == home) {
			out = append(out, g)
		}
	}
	return out
}

func (h *simHub) array(home string) Array {
	var a Array
	for _, g := range h.gateways {
		if g.home == home {
			a = append(a, Generation{
				PID: g.pid, Predecessor: g.predecessor, SpawnSeq: g.pid,
				Attached: g.attached, Draining: g.draining, Live: g.live,
			})
		}
	}
	return a
}

func (h *simHub) state() RoutingState {
	st := RoutingState{Owners: h.owners}
	for _, g := range h.order {
		st.Attached = append(st.Attached, AttachedGeneration{
			ID: g.id, PID: g.pid, StartTime: int64(g.pid), Home: g.home,
		})
	}
	return st
}

// start adds a gateway that predecessor (nil for the first one) launched.
func (h *simHub) start(home string, predecessor *simGateway) *simGateway {
	g := &simGateway{pid: 100 + len(h.gateways), home: home, live: true, turns: map[string]bool{}}
	if predecessor != nil {
		g.predecessor = predecessor.pid
	}
	h.gateways = append(h.gateways, g)
	return g
}

// spawn restarts the serving gateway of home, which begins its drain, or
// completes a restart that already began.
func (h *simHub) spawn(home string) *simGateway {
	running := h.live(home)
	if len(running) == 0 {
		return h.start(home, nil)
	}
	newest := running[len(running)-1]
	newest.draining, newest.spawning = true, false
	newest.successor = h.start(home, newest)
	return newest.successor
}

// attach connects g under a new generation id and replays what the hub held.
func (h *simHub) attach(g *simGateway) {
	h.detach(g)
	h.ids++
	g.id, g.attached = fmt.Sprintf("gen-%d", h.ids), true
	h.order = append(h.order, g)
	held := h.held
	h.held = nil
	for _, e := range held {
		h.route(e)
	}
}

func (h *simHub) detach(g *simGateway) {
	g.attached = false
	h.order = slices.DeleteFunc(h.order, func(o *simGateway) bool { return o == g })
}

func (h *simHub) exit(g *simGateway) {
	h.detach(g)
	g.live = false
}

// restart replaces the hub process. Only the held records are on disk: every
// gateway has to attach again, under a new id, and all ownership is forgotten.
func (h *simHub) restart() {
	for _, g := range slices.Clone(h.order) {
		h.detach(g)
	}
	clear(h.owners)
}

// checkOneLine fails when a home has two gateways that both mean to stay.
func (h *simHub) checkOneLine() {
	serving := map[string]int{}
	for _, g := range h.live("") {
		if g.draining {
			continue
		}
		if other := serving[g.home]; other != 0 {
			h.t.Fatalf("gateways %d and %d of %s both serve", other, g.pid, g.home)
		}
		serving[g.home] = g.pid
	}
}

// route delivers e or holds it, and checks the receiver against the sender.
func (h *simHub) route(e *simEvent) {
	var excluded []string
	if e.sender != nil {
		excluded = HandoffBarred(h.state(), e.session, e.trail, int64(e.sender.pid), e.sender.home)
	}
	id, ok := Route(h.state(), e.session, excluded, 0)
	if !ok {
		for _, g := range h.order {
			if e.sender == nil || g.home == e.sender.home && g.pid > e.sender.pid {
				h.t.Fatalf("event %d is held although gateway %d can take it", e.n, g.pid)
			}
		}
		h.held = append(h.held, e)
		return
	}
	at := slices.IndexFunc(h.order, func(g *simGateway) bool { return g.id == id })
	g := h.order[at]
	if e.sender != nil {
		if g.home != e.sender.home {
			h.t.Fatalf("event %d crossed from home %s to %s", e.n, e.sender.home, g.home)
		}
		if g.pid < e.sender.pid && h.owners[e.session] != id {
			h.t.Fatalf("event %d moved back from gateway %d to %d", e.n, e.sender.pid, g.pid)
		}
	}
	h.owners[e.session] = id
	h.receive(g, e)
}

// notify is an event produced inside g; one for a busy chat waits for the turn.
func (h *simHub) notify(g *simGateway, e *simEvent) {
	if g.turns[e.session] {
		g.parked = append(g.parked, e)
	} else {
		h.receive(g, e)
	}
}

// receive is a gateway admitting an event: it runs the turn unless it drains
// or its predecessor still runs one for the same session.
func (h *simHub) receive(g *simGateway, e *simEvent) {
	switch {
	case g.turns[e.session] && e.sender == g:
		g.parked = append(g.parked, e) // a restarted hub returned it to its sender
	case h.giveBack(g, e):
	case g.draining && !g.turns[e.session]:
		h.offer(g, e)
	default:
		h.served[e.n]++
		e.ranOn = g
		g.turns[e.session] = true
	}
}

// giveBack returns e to the predecessor whose turn holds the session's lease,
// as after a hub restart that forgot the owner. The running turn may read the
// event, or end without it.
func (h *simHub) giveBack(g *simGateway, e *simEvent) bool {
	at := slices.IndexFunc(h.order, func(p *simGateway) bool { return p.pid == g.predecessor })
	if at < 0 || !h.order[at].turns[e.session] {
		return false
	}
	p := h.order[at]
	if !HandoffEligible(h.state(), append(slices.Clone(e.trail), g.id), p.pid) {
		return false // it was there before: g waits for the lease and runs it
	}
	h.stamp(e, g, p.pid)
	fate := 1 // parked
	if h.rng != nil {
		fate = h.rng.IntN(3)
	}
	switch {
	case fate == 0 && len(p.parked) == 0: // p dies before it can read the event
		h.exit(p)
		h.route(e)
		return true
	case fate == 2: // the running turn reads it
		h.served[e.n]++
		e.ranOn = p
	default:
		p.parked = append(p.parked, e)
	}
	h.owners[e.session] = p.id
	return true
}

// stamp records on e that from hands it over, as the hub does.
func (h *simHub) stamp(e *simEvent, from *simGateway, targetPID int) {
	holder := Holder(h.state(), from.id, targetPID)
	at := slices.IndexFunc(h.gateways, func(g *simGateway) bool { return g.pid == holder.PID })
	e.trail, e.sender = append(e.trail, from.id), h.gateways[at]
}

// offer hands e over, or parks it on g while no newer gateway is expected.
func (h *simHub) offer(g *simGateway, e *simEvent) {
	st := DrainState{
		Restarting: true, SuccessorStarted: g.successor != nil, SuccessorSpawning: g.spawning,
	}
	if !g.attached || !TakerExpected(st, h.array(g.home), g.pid) {
		g.parked = append(g.parked, e)
		return
	}
	h.stamp(e, g, 0)
	h.route(e)
}

// watch is one poll of g's successor watcher: it keeps a newer gateway alive
// and offers that one what g could not hand over before.
func (h *simHub) watch(g *simGateway) {
	if !g.draining || g.spawning {
		return
	}
	if g.successor != nil && !g.successor.live {
		g.successor = nil
	}
	if g.successor == nil && h.array(g.home).NewerThan(g.pid) == nil {
		if len(h.gateways) < 12 {
			g.successor = h.start(g.home, g)
		}
		return
	}
	h.offerParked(g)
}

// offerParked offers what g kept, except for the chats that still run a turn.
func (h *simHub) offerParked(g *simGateway) {
	parked := g.parked
	g.parked = nil
	for _, e := range parked {
		if g.turns[e.session] {
			g.parked = append(g.parked, e)
		} else {
			h.offer(g, e)
		}
	}
}

func (h *simHub) endTurns(g *simGateway) {
	for session := range g.turns {
		if h.owners[session] == g.id {
			delete(h.owners, session)
		}
	}
	clear(g.turns)
}

func (h *simHub) newEvent() *simEvent {
	return h.eventFor(fmt.Sprintf("chat-%d", h.rng.IntN(3)))
}

func (h *simHub) eventFor(session string) *simEvent {
	h.events++
	return &simEvent{n: h.events, session: session}
}

func (h *simHub) step() {
	home := []string{"/h", "/h", "/h", "/other"}[h.rng.IntN(4)]
	running := h.live(home)
	if len(running) == 0 {
		h.spawn(home)
		return
	}
	g := running[h.rng.IntN(len(running))]
	switch h.rng.IntN(11) {
	case 0:
		if len(h.gateways) < 12 {
			h.spawn(home)
		}
	case 1, 2: // a starting gateway attaches, an attached one reconnects
		h.attach(g)
	case 3: // a gateway exits or dies in its turn, wherever it is in the chain
		if g.draining {
			h.offerParked(g) // the last offer before it stops
		}
		if len(g.parked) == 0 {
			h.exit(g)
		}
	case 4:
		h.endTurns(g)
	case 5, 6: // a message from the platform
		h.route(h.newEvent())
	case 7: // a notification produced inside g
		h.notify(g, h.newEvent())
	case 8:
		h.watch(g)
	case 9:
		h.restart()
	case 10: // the serving gateway begins a restart
		newest := running[len(running)-1]
		if !newest.draining {
			newest.draining, newest.spawning = true, true
		}
	}
}

// settle lets every turn end and one last gateway per home come up. Nothing
// may be left behind then, and nothing may have run twice.
func (h *simHub) settle() {
	for _, g := range h.live("") {
		h.endTurns(g)
	}
	for _, home := range []string{"/h", "/other"} {
		h.attach(h.spawn(home))
	}
	for _, g := range h.live("") {
		if !g.attached {
			h.attach(g)
		}
		h.endTurns(g)
		h.watch(g)
		for _, e := range g.parked {
			if !g.draining { // the serving gateway runs its own queue
				h.served[e.n]++
			} else {
				h.t.Fatalf("event %d is stuck on gateway %d", e.n, g.pid)
			}
		}
	}
	for _, e := range h.held {
		h.t.Fatalf("the hub still holds event %d", e.n)
	}
	for n := 1; n <= h.events; n++ {
		if h.served[n] != 1 {
			h.t.Fatalf("event %d ran %d times, want once", n, h.served[n])
		}
	}
}

// TestOverlapDeliversEveryEventOnce runs random restart chains through the real
// decisions: gateways spawn, attach, reconnect and exit in any order, two homes
// share the hub, and events arrive from the platform and from inside gateways.
// Whatever the order, work only moves to a newer gateway of the same home or to
// the one running the session, the hub never holds what a newer gateway can
// take, and every event ends up in exactly one turn.
func TestOverlapDeliversEveryEventOnce(t *testing.T) {
	for seed := range uint64(3000) {
		t.Run(fmt.Sprintf("seed-%d", seed), func(t *testing.T) {
			h := newSimHub(t)
			h.rng = rand.New(rand.NewPCG(seed, 0))
			for range 60 {
				h.step()
				h.checkOneLine()
			}
			h.settle()
		})
	}
}

// closedSuccessor is the incident: B restarted into C, C restarted into D and
// exited, and B still drains.
func closedSuccessor(t *testing.T) (h *simHub, b, d *simGateway) {
	t.Helper()
	h = newSimHub(t)
	b = h.spawn("/h")
	h.attach(b)
	c := h.spawn("/h")
	h.attach(c)
	d = h.spawn("/h")
	h.exit(c)
	return h, b, d
}

// wantRan checks that each event ran once, on g.
func (h *simHub) wantRan(g *simGateway, events ...*simEvent) {
	h.t.Helper()
	for _, e := range events {
		if h.served[e.n] != 1 || e.ranOn != g {
			h.t.Errorf("event %d ran %d times, want once on gateway %d", e.n, h.served[e.n], g.pid)
		}
	}
}

func TestClosedSuccessorHandsWorkToTheNewest(t *testing.T) {
	for _, noticed := range []bool{false, true} {
		h, b, d := closedSuccessor(t)
		h.attach(d)
		if noticed {
			h.watch(b)
		}
		message, notification := h.eventFor("a"), h.eventFor("b")
		h.owners["a"] = b.id // B answered this chat last, but runs no turn for it
		h.route(message)
		h.notify(b, notification)
		h.wantRan(d, message, notification)
	}
}

// TestReturnedWorkMovesForwardAgain: a restarted hub no longer knows that B
// runs the chat and picks C. C returns the message, B's turn ends without
// reading it, and B offers it to the newest gateway, which is C again.
func TestReturnedWorkMovesForwardAgain(t *testing.T) {
	h := newSimHub(t)
	b := h.spawn("/h")
	c := h.spawn("/h")
	b.turns["a"] = true
	h.attach(b)
	h.attach(c)
	message := h.eventFor("a")
	h.route(message)
	if len(b.parked) != 1 {
		t.Fatalf("parked %d events on B, want the returned message", len(b.parked))
	}
	h.endTurns(b)
	h.watch(b)
	h.wantRan(c, message)
}

// TestReturnedWorkComesBackFromADeadGateway: B dies before it can read the
// message C returned, so the hub sends it to C again instead of holding it for
// a gateway that may never be started.
func TestReturnedWorkComesBackFromADeadGateway(t *testing.T) {
	h := newSimHub(t)
	b := h.spawn("/h")
	c := h.spawn("/h")
	h.attach(b)
	h.attach(c)
	message := h.eventFor("a")
	h.stamp(message, c, b.pid)
	h.exit(b)
	h.route(message)
	h.wantRan(c, message)
}

// TestHandoffRulesHoldForPartlyKnownGateways walks every hub state with three
// gateways whose start time or home may be unknown, as while gateways of an
// older version still run. Known facts always count, unknown ones bar nothing.
func TestHandoffRulesHoldForPartlyKnownGateways(t *testing.T) {
	ids := []string{"a", "b", "c"}
	var known []AttachedGeneration
	for start := range int64(4) {
		for _, home := range []string{"", "/h", "/other"} {
			known = append(known, AttachedGeneration{StartTime: start, Home: home})
		}
	}
	check := func(st RoutingState, trail []string, sender AttachedGeneration) {
		barred := HandoffBarred(st, "s", trail, sender.StartTime, sender.Home)
		got, _ := Route(st, "s", barred, 0)
		for _, g := range st.Attached {
			dated := sender.StartTime > 0 && g.StartTime > 0
			newer, older := dated && g.StartTime > sender.StartTime, dated && g.StartTime < sender.StartTime
			foreign := sender.Home != "" && g.Home != "" && g.Home != sender.Home
			visited, owner := slices.Contains(trail, g.ID), st.Owners["s"] == g.ID
			if g.ID == got && (foreign || visited && !newer || older && !owner) {
				t.Fatalf("%+v from %+v, trail %v: went to %s", st, sender, trail, got)
			}
			if got == "" && !foreign && (newer || !visited && !older) {
				t.Fatalf("%+v from %+v, trail %v: held although %s may take it", st, sender, trail, g.ID)
			}
			if owner && got != g.ID && !foreign && !visited {
				t.Fatalf("%+v from %+v, trail %v: %s took it from the owner", st, sender, trail, got)
			}
		}
	}
	for n := range len(known) * len(known) * len(known) {
		st := RoutingState{Attached: []AttachedGeneration{
			known[n%12], known[n/12%12], known[n/144],
		}}
		for i, id := range ids {
			st.Attached[i].ID = id
		}
		for _, owner := range append(ids, "") {
			st.Owners = map[string]string{"s": owner}
			for mask := range 8 {
				var trail []string
				for i, id := range ids {
					if mask>>i&1 == 1 {
						trail = append(trail, id)
					}
				}
				for _, sender := range []AttachedGeneration{
					{}, {StartTime: 2}, {Home: "/h"}, {StartTime: 2, Home: "/h"},
				} {
					check(st, trail, sender)
				}
			}
		}
	}
}

func TestHubHoldsWorkForAStartingGateway(t *testing.T) {
	h := newSimHub(t)
	older := h.spawn("/h")
	h.attach(older)
	b := h.spawn("/h")
	h.attach(b)
	stranger := h.spawn("/other")
	h.attach(stranger)
	d := h.spawn("/h")

	notification := h.eventFor("a")
	h.notify(b, notification)
	h.exit(b)
	h.restart() // the hub knows the sender from the record alone
	h.attach(older)
	h.attach(stranger)
	if len(h.held) != 1 {
		t.Fatalf("the hub holds %d events, want the notification", len(h.held))
	}
	h.attach(d)
	h.wantRan(d, notification)
}

func TestClosedSuccessorKeepsWorkWithoutANewerGateway(t *testing.T) {
	h, b, d := closedSuccessor(t)
	h.watch(b) // notices that C is gone while D still lives
	h.exit(d)
	h.attach(h.spawn("/other"))
	notification := h.eventFor("a")
	h.notify(b, notification)
	if len(b.parked) != 1 || len(h.held) != 0 {
		t.Fatalf("parked %d, held %d; want the notification to stay with B", len(b.parked), len(h.held))
	}
	h.watch(b) // starts the replacement
	replacement := h.gateways[len(h.gateways)-1]
	h.attach(replacement)
	h.watch(b)
	h.wantRan(replacement, notification)
}

func TestClosedSuccessorLeavesABusyChatAlone(t *testing.T) {
	h, b, d := closedSuccessor(t)
	b.turns["a"], h.owners["a"] = true, b.id
	h.attach(d)
	message, notification := h.eventFor("a"), h.eventFor("a")
	h.route(message)
	h.notify(b, notification)
	h.watch(b)
	h.wantRan(b, message)
	if len(b.parked) != 1 {
		t.Fatalf("parked %d events, want the notification to wait for the turn", len(b.parked))
	}
	h.endTurns(b)
	h.watch(b)
	h.wantRan(d, notification)
}
