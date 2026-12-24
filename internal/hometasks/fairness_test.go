package hometasks

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// stall makes matching requests hang until the client gives up. That time
// passes on the client's clock alone, so a busy machine cannot use it up.
func stall(e *Env, match func(*http.Request) bool) {
	client := e.discord()
	// An hour ahead, so that no request really runs into the tick's deadline.
	now, timeout := time.Now().Add(time.Hour), client.HTTP.Timeout
	client.clock = func() time.Time { return now }
	client.HTTP.Timeout = 0 // leaves that deadline as the only one a request has
	client.HTTP.Transport = intercept(func(r *http.Request) (*http.Response, error) {
		deadline, bounded := r.Context().Deadline()
		if bounded && !now.Before(deadline) {
			return nil, context.DeadlineExceeded
		}
		if !match(r) {
			return http.DefaultTransport.RoundTrip(r)
		}
		now = now.Add(timeout)
		if bounded && deadline.Before(now) {
			now = deadline
		}
		return nil, context.DeadlineExceeded
	})
}

func TestHangingThreadsDoNotStarveOthers(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	hung := map[string]bool{}
	var ids []string
	for range 10 {
		task := createOK(t, e, dueCreate()).Task
		hung[task.ThreadID] = true
		ids = append(ids, task.ID)
	}
	good := createOK(t, e, dueCreate()).Task
	e.discord().HTTP.Timeout = 15 * time.Second // two of these outlast a task's share
	stall(e, func(r *http.Request) bool {
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/v10/channels/"), "/")
		return hung[parts[0]]
	})

	// Each hanging task is cut off at its share, so four of them fill a tick.
	ticks := 0
	for loadTask(t, e.Home, good.ID).LastPostedFor == "" {
		if ticks++; ticks > 3 {
			t.Fatal("a due reminder waited more than 3 ticks behind ten hanging threads")
		}
		began := e.discord().clock()
		if _, err := Tick(e, nil); err != nil {
			t.Fatal(err)
		}
		if took := e.discord().clock().Sub(began); took > tickLimit {
			t.Fatalf("tick ran for %s, past its budget", took)
		}
	}

	// Discord recovers: nobody was dropped, nobody is pinged twice.
	e.discord().HTTP.Transport = nil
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
