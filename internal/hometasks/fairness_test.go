package hometasks

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// stall makes matching requests hang until the client gives up.
func stall(e *Env, match func(*http.Request) bool) {
	e.discord().HTTP.Transport = intercept(func(r *http.Request) (*http.Response, error) {
		if match(r) {
			<-r.Context().Done()
			return nil, r.Context().Err()
		}
		return http.DefaultTransport.RoundTrip(r)
	})
}

func TestHangingThreadsDoNotStarveOthers(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	e.limits = limits{task: 450 * time.Millisecond, tick: time.Second}
	e.discord().HTTP.Timeout = 200 * time.Millisecond
	hung := map[string]bool{}
	var ids []string
	for range 10 {
		task := createOK(t, e, dueCreate()).Task
		hung[task.ThreadID] = true
		ids = append(ids, task.ID)
	}
	good := createOK(t, e, dueCreate()).Task
	stall(e, func(r *http.Request) bool {
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/v10/channels/"), "/")
		return hung[parts[0]]
	})

	// Ten hanging tasks at three or more per tick.
	ticks := 0
	for loadTask(t, e.Home, good.ID).LastPostedFor == "" {
		if ticks++; ticks > 8 {
			t.Fatal("a due reminder waited more than 8 ticks behind hanging threads")
		}
		began := time.Now()
		if _, err := Tick(e, nil); err != nil {
			t.Fatal(err)
		}
		if took := time.Since(began); took > e.limits.tick+2*time.Second {
			t.Fatalf("tick ran for %s, past its budget", took)
		}
	}

	// Discord recovers: nobody was dropped, nobody is pinged twice.
	e.limits = limits{}
	stall(e, func(*http.Request) bool { return false })
	e.discord().HTTP.Timeout = 10 * time.Second
	tickOK(t, e, nil)
	tickOK(t, e, nil)
	for _, id := range append(ids, good.ID) {
		pings := 0
		for _, m := range f.messages(loadTask(t, e.Home, id).ThreadID) {
			if strings.Contains(m.Content, "<@owner-1>") {
				pings++
			}
		}
		if pings != 1 {
			t.Errorf("task %s pinged %d times", id, pings)
		}
	}
}

// A hanging thread lookup alone must not hold back that task's reminder.
func TestReminderSurvivesHangingLookup(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	task := createOK(t, e, dueCreate()).Task
	e.discord().HTTP.Timeout = 100 * time.Millisecond
	stall(e, func(r *http.Request) bool {
		return r.Method == "GET" && strings.HasSuffix(r.URL.Path, "/channels/"+task.ThreadID)
	})
	if _, err := Tick(e, nil); err != nil {
		t.Fatal(err)
	}
	if loadTask(t, e.Home, task.ID).LastPostedFor == "" {
		t.Error("reminder held back by the thread lookup")
	}
}

// Discord can ask for ten minutes, for example after two renames. Sleeping
// for part of that only wastes the tick.
func TestLongRateLimitIsNotWaitedOut(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls++
		writeJSON(w, http.StatusTooManyRequests, map[string]any{"retry_after": 540})
	}))
	defer srv.Close()
	c := NewClient("tok", srv.URL)
	var slept time.Duration
	c.Sleep = func(d time.Duration) { slept += d }
	if err := c.RenameThread("th", "name"); !IsRateLimited(err) {
		t.Errorf("rate limit not reported: %v", err)
	}
	if calls != 1 || slept != 0 {
		t.Errorf("%d calls, slept %s", calls, slept)
	}
}
