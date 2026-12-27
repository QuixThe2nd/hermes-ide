// Package outboxnotice decides who is told, once, that the home server outbox
// now takes plain messages.
//
// An install that already had an outbox when this behaviour shipped is owed one
// notice, posted by its own bot. A repeated notice is worse than a missed one,
// so the record is written before the send and only taken back when Discord
// certainly refused the message.
//
// Production Python never runs this module. Its twin is
// plugins/home_server/notice_record.py; both answer testdata/notice_cases.json.
package outboxnotice

import "net/http"

// Record is what a profile home remembers about its notice.
type Record string

const (
	// Owed is the absence of a record.
	Owed Record = ""
	// Claimed is written before the send, so it also covers "sent" and "unknown".
	Claimed Record = "claimed"
	// NotNeeded marks a home server provisioned with the behaviour in place.
	NotNeeded Record = "not_needed"
)

// Provision returns the record to store before a provisioning run saves its
// state. hadOutbox is whether the state being replaced recorded an outbox.
func Provision(r Record, hadOutbox bool) Record {
	if r == Owed && !hadOutbox {
		return NotNeeded
	}
	return r
}

// Claim returns the record to store before sending, and whether to send at all.
func Claim(r Record) (Record, bool) {
	if r != Owed {
		return r, false
	}
	return Claimed, true
}

// Settle returns the record after a send that failed with an HTTP status, 0
// when there was no response.
func Settle(r Record, status int) Record {
	if r == Claimed && Refused(status) {
		return Owed
	}
	return r
}

// Refused reports whether a failed send certainly posted nothing. A server
// error or a timeout can hide a message that did arrive.
func Refused(status int) bool {
	return status >= 400 && status < 500 && status != http.StatusRequestTimeout
}

// Channel is how one adapter's settings treat its recorded outbox.
type Channel struct {
	RequireMention bool `json:"require_mention"` // other channels need a ping
	NewlyExempt    bool `json:"newly_exempt"`    // no ping is needed there, and only by the new default
	Admitted       bool `json:"admitted"`        // the allowed/ignored channel policy accepts it
	Threaded       bool `json:"threaded"`        // a plain message opens its own thread
	Gated          bool `json:"gated"`           // the response gate may still drop a plain message
}

// Applies reports whether the notice is both true and news for the outbox.
func Applies(c Channel) bool {
	return c.RequireMention && c.NewlyExempt && c.Admitted && c.Threaded && !c.Gated
}
