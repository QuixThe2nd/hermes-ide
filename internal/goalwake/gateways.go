package goalwake

import "slices"

// Gateways is what the asking gateway sees of the gateway processes around it.
// A pid of 0 stands for none.
type Gateways struct {
	Me int `json:"me"`
	// Home is the install this gateway serves.
	Home string `json:"home"`
	// Recorded is the running gateway that the install's pid file names.
	Recorded int `json:"recorded"`
	// Predecessor is the gateway that this one takes over from.
	Predecessor int `json:"predecessor"`
	// Successors has every running gateway, of any install, that another one
	// started to take over from it.
	Successors []Successor `json:"successors"`
	// Confirmed has the predecessors that still run as a gateway. Only their
	// pids are known, and another program may have got such a pid since.
	Confirmed []int `json:"confirmed"`
}

// Successor is a gateway that was started to take over from another one.
type Successor struct {
	PID         int    `json:"pid"`
	Home        string `json:"gateway_home"`
	Predecessor int    `json:"predecessor_pid"`
}

// another tells whether an older or a newer gateway of the same install runs
// beside this one, as during a restart.
func (g Gateways) another() bool {
	running, named := []int{g.Recorded}, []int{g.Predecessor}
	for _, s := range g.Successors {
		if s.Home == g.Home {
			running, named = append(running, s.PID), append(named, s.Predecessor)
		}
	}
	for _, pid := range named {
		if slices.Contains(g.Confirmed, pid) {
			running = append(running, pid)
		}
	}
	return slices.ContainsFunc(running, func(pid int) bool { return pid != 0 && pid != g.Me })
}
