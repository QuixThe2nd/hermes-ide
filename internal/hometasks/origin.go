package hometasks

import (
	"cmp"
	"slices"
)

// Origin is the conversation a task was created in. Whoever holds one may act
// in that conversation, so only the bridge's envelope can state it, never the
// tool's arguments, and only ThreadTask gives it out. One that is saved with
// nothing but a profile says who created the task, not where.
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

// keepOrigin records which profile created a task, and the conversation if a
// reply could be handled there. A conversation of any other profile than the
// stated one is not to be trusted.
func (s *Store) keepOrigin(taskID, profile string, origin *Origin) {
	kept := Origin{Profile: profile}
	if origin != nil {
		kept.Profile = cmp.Or(profile, origin.Profile)
		if origin.usable() && origin.Profile == kept.Profile {
			kept = *origin
		}
	}
	if kept.Profile == "" {
		return
	}
	if s.Origins == nil {
		s.Origins = map[string]Origin{}
	}
	s.Origins[taskID] = kept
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
// profile. It finds nothing unless that is the task's owner, in the profile that
// created the task. Where none is on record, any profile of this home will do,
// but without an origin. The origin must be a conversation of the same user.
func ThreadTask(e *Env, threadID, userID, profile string) (*Found, error) {
	var found *Found
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByThread(threadID)
		if t == nil || t.OwnerID == "" || t.OwnerID != userID {
			return false, nil
		}
		origin := s.Origins[t.ID]
		if origin.Profile != "" && origin.Profile != profile {
			return false, nil
		}
		found = &Found{Task: *t, Request: t.request()}
		if origin.UserID == userID {
			found.Origin = &origin
		}
		return false, nil
	})
	return found, err
}
