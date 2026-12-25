// Command otpcapture is the executable form of internal/otpcode: it reads
// one dropped unauthorized DM's text on stdin and appends a private capture
// record to the JSONL file named by --file — but only when the text is a
// verification-code message.
//
//	otpcapture --platform whatsapp --sender-id 1555... --sender-name Eve \
//	    --file <hermes_home>/state/unauthorized_code_captures.jsonl
//
// The Python bridge (gateway/otp_capture.py) invokes this binary only after
// its own copy of the decision rule has already matched, and always off the
// event loop (asyncio.to_thread), so a process spawn never sits in the hot
// message path. The binary re-decides independently: the capture file is
// owner-private state, so the write side re-validates rather than trusting
// the caller.
//
// Exit codes:
//
//	0  decided (record appended iff the text is a code message)
//	1  I/O error (unwritable capture file, unreadable stdin, ...)
//	2  invalid invocation (missing --file, unknown flag)
package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/QuixThe2nd/hermes-ide/internal/otpcode"
)

// maxStdinBytes bounds the stdin read. The decision rule rejects anything
// past otpcode.MaxTextChars runes anyway; the bound exists so a broken
// caller cannot stream unbounded input into the process.
const maxStdinBytes = 1 << 20

// run is the whole command, extracted for tests: parse args, read the text
// from stdin, decide, append. The process exits with the returned code.
func run(args []string, stdin io.Reader, stderr io.Writer, now func() time.Time) int {
	flags := flag.NewFlagSet("otpcapture", flag.ContinueOnError)
	flags.SetOutput(stderr)
	platform := flags.String("platform", "", "dropping platform name")
	senderID := flags.String("sender-id", "", "sender's platform user id")
	senderName := flags.String("sender-name", "", "sender's display name")
	file := flags.String("file", "", "capture JSONL path (required)")
	if err := flags.Parse(args); err != nil {
		return 2
	}
	if *file == "" {
		fmt.Fprintln(stderr, "otpcapture: --file is required")
		return 2
	}
	raw, err := io.ReadAll(io.LimitReader(stdin, maxStdinBytes))
	if err != nil {
		fmt.Fprintf(stderr, "otpcapture: read stdin: %v\n", err)
		return 1
	}
	text := string(raw)
	if !otpcode.IsCode(text) {
		return 0
	}
	record := otpcode.Record{
		TS:         now().UTC().Format(time.RFC3339),
		Platform:   *platform,
		SenderID:   *senderID,
		SenderName: *senderName,
		Text:       text,
	}
	if err := otpcode.Append(record, *file); err != nil {
		fmt.Fprintf(stderr, "otpcapture: append: %v\n", err)
		return 1
	}
	return 0
}

func main() {
	os.Exit(run(os.Args[1:], os.Stdin, os.Stderr, time.Now))
}
