package hometasks

import (
	"fmt"
	"regexp"
)

// timeMarkup is a time that Discord writes in each reader's own time zone. It
// is only read as one when it is whole.
var timeMarkup = regexp.MustCompile(`^<t:-?\d+(:[A-Za-z])?>`)

// shownTime writes a stored time for the people who read a message. What
// cannot be read as a time is shown as it is stored.
func shownTime(stored string) string {
	at, err := ParseTime(stored)
	if err != nil {
		return stored
	}
	return fmt.Sprintf("<t:%d:f>", at.Unix())
}

// recordTime writes a stored time for the agent, which reads the record's
// format and not Discord's markup.
func recordTime(stored string) string {
	at, err := ParseTime(stored)
	if err != nil {
		return stored
	}
	return slotKey(at)
}
