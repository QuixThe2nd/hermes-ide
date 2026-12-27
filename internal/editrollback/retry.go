package editrollback

// Retried says which platform messages /retry is about to run again, with their
// digests, and who wrote them. /retry removes the newest turn and sends its text
// once more without a platform message of its own, so what this returns is all
// that connects a later edit to the new turn.
//
// The gateway shows the model user messages that follow each other directly as
// one, and /retry repeats all of that text. Each of them is therefore named, and
// one that has no platform message stays as an unnamed part: a later edit is then
// explained as Merged instead of replacing text it does not own. The author is ""
// when the messages do not agree on one. parts is nil when no message has a name.
func Retried(rows []Row) (parts map[string]string, author string) {
	found := map[string]string{}
	named, authors := false, map[string]bool{}
	name := func(id, digest string) {
		found[id] = digest
		named = named || id != ""
	}
	for i := len(rows) - 1; i >= 0; i-- {
		row := rows[i]
		if !row.Active {
			continue
		}
		if !row.asks() {
			if len(found) > 0 {
				break
			}
			continue
		}
		authors[row.Author] = true
		if len(row.Parts)+len(row.Steered) == 0 {
			name(row.MessageID, "") // no digest: an edit is compared with the text
		}
		for id, digest := range row.Parts {
			name(id, digest)
		}
		for id, digest := range row.Steered {
			name(id, digest)
		}
	}
	if !named {
		return nil, ""
	}
	if len(authors) == 1 {
		for only := range authors {
			author = only
		}
	}
	return found, author
}

// asks reports whether a row is text that /retry sends again and /undo counts as
// a turn. A message added to a tool's result belongs to that reply; one saved by
// itself is what /retry sends when nothing was sent after it.
func (r Row) asks() bool {
	return r.Turn || len(r.Steered) > 0 && !r.Tools
}
