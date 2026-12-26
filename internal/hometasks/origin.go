package hometasks

import "slices"

// Origin is the conversation a task was created in. Whoever holds one may act
// in that conversation, so only the bridge's envelope can state it, never the
// tool's arguments, and only ThreadTask gives it out.
type Origin struct {
	Platform   string `json:"platform"`
	Profile    string `json:"profile"`
	SessionKey string `json:"session_key"`
	SessionID  string `json:"session_id"`
	ChatID     string `json:"chat_id"`
	ThreadID   string `json:"thread_id,omitempty"`
	UserID     string `json:"user_id"`
	// Delegated marks the session of a subagent, which is over when it reports.
	Delegated bool `json:"delegated,omitempty"`
}

// usable reports whether a reply could be handled in this conversation. A cron
// run has no chat or user, and a task owner's ID says nothing about the users
// of another platform.
func (o *Origin) usable() bool {
	return o != nil && o.Platform == "discord" && !o.Delegated &&
		!slices.Contains([]string{o.Profile, o.SessionKey, o.SessionID, o.ChatID, o.UserID}, "")
}

func (s *Store) keepOrigin(taskID string, origin *Origin) {
	if !origin.usable() {
		return
	}
	if s.Origins == nil {
		s.Origins = map[string]Origin{}
	}
	s.Origins[taskID] = *origin
}

// Found is what a message in a task's thread is about.
type Found struct {
	Task Task `json:"task"`
	// Origin is missing if the message has to be handled in the thread's own
	// session.
	Origin *Origin `json:"origin,omitempty"`
	// Request is what the task needs its owner for right now.
	Request *Ask `json:"request,omitempty"`
}

// ThreadTask looks up the task of a thread for a message that userID sent to
// profile. It finds nothing unless that is the task's owner. The origin must be
// a conversation of the same user and profile.
func ThreadTask(e *Env, threadID, userID, profile string) (*Found, error) {
	var found *Found
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByThread(threadID)
		if t == nil || t.OwnerID == "" || t.OwnerID != userID {
			return false, nil
		}
		found = &Found{Task: *t, Request: t.request()}
		if origin, known := s.Origins[t.ID]; known && origin.UserID == userID && origin.Profile == profile {
			found.Origin = &origin
		}
		return false, nil
	})
	return found, err
}

// request is what the task needs its owner for, asked in a ping or about to
// be, or nil. It holds in the same cases as StateNeedsYou, also while the task
// shows as broken.
func (t *Task) request() *Ask {
	if !t.Open() || t.PendingClose != "" {
		return nil
	}
	var ask Ask
	switch {
	case t.NeedsYou != "":
		ask = t.question()
	case t.CheckByPinged && t.Type != TypeWorking:
		ask = t.checkpoint()
	default:
		return nil
	}
	return &ask
}
