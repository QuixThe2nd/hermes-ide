package goalwake

import "testing"

func TestAnotherGatewayRuns(t *testing.T) {
	const me, older, newer = 10, 9, 11
	const home, elsewhere = "/home/a", "/home/b"
	for _, tc := range []struct {
		name string
		seen Gateways
		want bool
	}{
		{"alone", Gateways{Recorded: me}, false},
		{"alone before the pid file is written", Gateways{}, false},
		{"the pid file names the older one until it has drained", Gateways{Recorded: older}, true},
		{"the older one has given up the pid file and still drains",
			Gateways{Recorded: me, Predecessor: older, Confirmed: []int{older}}, true},
		{"the older one has ended", Gateways{Recorded: me, Predecessor: older}, false},
		{"only the registry knows who came before",
			Gateways{Successors: []Successor{{me, home, older}}, Confirmed: []int{older}}, true},
		{"the older one's pid belongs to another program", Gateways{Successors: []Successor{{me, home, older}}}, false},
		{"a newer one was started", Gateways{Recorded: me, Successors: []Successor{{newer, home, me}}, Confirmed: []int{me}}, true},
		{"another install restarts",
			Gateways{Recorded: me, Successors: []Successor{{newer, elsewhere, older}}, Confirmed: []int{older}}, false},
	} {
		tc.seen.Me, tc.seen.Home = me, home
		if got := tc.seen.another(); got != tc.want {
			t.Errorf("%s: got %v, want %v", tc.name, got, tc.want)
		}
	}
}
