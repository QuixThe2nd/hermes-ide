package footerfmt

import (
	"sync"
	"time"
)

// RequestClock times the main model's requests, the twin of request_stamper
// and request_seconds in agent/turn_usage_metrics.py. Seconds covers only the
// latest physical send, so failed attempts and backoff never count.
type RequestClock struct {
	// Now replaces time.Now when set.
	Now func() time.Time

	mu      sync.Mutex
	request int
	started time.Time
}

func (c *RequestClock) time() time.Time {
	if c.Now != nil {
		return c.Now()
	}
	return time.Now()
}

// Begin starts timing a request and returns the resend to call before each of
// its later sends. A resend goes inert once another request has begun, so a
// worker abandoned by /stop cannot restart its successor's clock.
func (c *RequestClock) Begin() (resend func()) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.request++
	c.started = c.time()
	mine := c.request
	return func() {
		c.mu.Lock()
		defer c.mu.Unlock()
		if c.request == mine {
			c.started = c.time()
		}
	}
}

// Seconds is the time since the latest send of the current request, or 0
// before any request, which leaves the speed unmeasured.
func (c *RequestClock) Seconds() float64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.request == 0 {
		return 0
	}
	return c.time().Sub(c.started).Seconds()
}
