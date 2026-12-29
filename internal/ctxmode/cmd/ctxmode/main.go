// Command ctxmode is the stdin/stdout bridge the Python plugin invokes.
//
// Subcommands:
//
//	ctxmode cut --store DIR --session KEY --tool NAME [--intent TEXT] [--budget N]
//	      stdin: full tool result; stdout: the cut text.
//	      exit 0 = cut written, exit 3 = no cut needed (caller keeps the
//	      original), exit 0 with stdin copied through on any internal error.
//
//	ctxmode search --store DIR --session KEY [--source ID] --query "q1,q2" [--limit N]
//	      stdout: one "[<source> <tool> lines A-B] <text>" line per hit, where
//	      <text> starts at the first line of the chunk holding a query term,
//	      or exactly "no matches".
//
//	ctxmode stats --store DIR --session KEY
//	      stdout: "ctx-mode: N sources, X stored, Y in context" or
//	      "ctx-mode: no stored results".
//
// Exit codes are deliberately boring: search/stats errors degrade to their
// empty answer, and cut fails open, because a helper failure must never
// replace a real tool result with an error string.
package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"

	"hermeside/internal/ctxmode"
)

const exitUnchanged = 3

func main() {
	os.Exit(run(os.Args[1:], os.Stdin, os.Stdout))
}

func run(args []string, stdin io.Reader, stdout io.Writer) int {
	if len(args) == 0 {
		usage(stdout)
		return 0
	}
	switch args[0] {
	case "cut":
		return runCut(args[1:], stdin, stdout)
	case "search":
		return runSearch(args[1:], stdout)
	case "stats":
		return runStats(args[1:], stdout)
	default:
		usage(stdout)
		return 0
	}
}

func usage(stdout io.Writer) {
	fmt.Fprintln(stdout, "usage: ctxmode <cut|search|stats> [flags]")
}

func runCut(args []string, stdin io.Reader, stdout io.Writer) int {
	flags := flag.NewFlagSet("cut", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	store := flags.String("store", "", "store base directory")
	session := flags.String("session", "", "session key")
	tool := flags.String("tool", "", "tool name")
	intent := flags.String("intent", "", "search intent")
	budget := flags.Int("budget", ctxmode.DefaultBudget, "byte budget")
	if err := flags.Parse(args); err != nil {
		copyThrough(stdin, stdout)
		return 0
	}
	raw, err := io.ReadAll(stdin)
	if err != nil {
		return 0
	}
	text := string(raw)
	budgetValue := *budget
	if budgetValue <= 0 {
		budgetValue = ctxmode.DefaultBudget
	}
	if len(text) <= budgetValue {
		return exitUnchanged
	}
	open, err := ctxmode.OpenStore(*store, *session)
	if err != nil {
		copyThrough(strings.NewReader(text), stdout)
		return 0
	}
	open.Budget = budgetValue
	source, err := open.Add(*tool, *intent, text)
	if err != nil {
		copyThrough(strings.NewReader(text), stdout)
		return 0
	}
	result := ctxmode.Cut(text, ctxmode.Options{
		Budget:   budgetValue,
		Intent:   *intent,
		SourceID: source.ID,
		Tool:     *tool,
	})
	if !result.Cut {
		return exitUnchanged
	}
	if _, err := io.WriteString(stdout, result.Text); err != nil {
		return exitUnchanged
	}
	return 0
}

func runSearch(args []string, stdout io.Writer) int {
	flags := flag.NewFlagSet("search", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	store := flags.String("store", "", "store base directory")
	session := flags.String("session", "", "session key")
	source := flags.String("source", "", "pin one source id")
	query := flags.String("query", "", "comma-separated queries")
	limit := flags.Int("limit", 8, "maximum hits")
	if err := flags.Parse(args); err != nil {
		fmt.Fprintln(stdout, "no matches")
		return 0
	}
	open, err := ctxmode.OpenStore(*store, *session)
	if err != nil {
		fmt.Fprintln(stdout, "no matches")
		return 0
	}
	queries := splitQueries(*query)
	hits, err := open.Search(queries, *source, *limit)
	if err != nil || len(hits) == 0 {
		fmt.Fprintln(stdout, "no matches")
		return 0
	}
	terms := ctxmode.Terms(strings.Join(queries, " "))
	for _, hit := range hits {
		fmt.Fprintln(stdout, hit.Line(terms, ctxmode.HitTextLimit))
	}
	return 0
}

func runStats(args []string, stdout io.Writer) int {
	flags := flag.NewFlagSet("stats", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	store := flags.String("store", "", "store base directory")
	session := flags.String("session", "", "session key")
	if err := flags.Parse(args); err != nil {
		fmt.Fprintln(stdout, "ctx-mode: no stored results")
		return 0
	}
	open, err := ctxmode.OpenStore(*store, *session)
	if err != nil {
		fmt.Fprintln(stdout, "ctx-mode: no stored results")
		return 0
	}
	stats, err := open.Stats()
	if err != nil || stats.Sources == 0 {
		fmt.Fprintln(stdout, "ctx-mode: no stored results")
		return 0
	}
	fmt.Fprintf(stdout, "ctx-mode: %d sources, %s stored, %s in context\n",
		stats.Sources, humanBytes(stats.Stored), humanBytes(stats.Returned))
	return 0
}

func copyThrough(stdin io.Reader, stdout io.Writer) {
	_, _ = io.Copy(stdout, stdin)
}

func splitQueries(raw string) []string {
	var queries []string
	for _, part := range strings.Split(raw, ",") {
		if trimmed := strings.TrimSpace(part); trimmed != "" {
			queries = append(queries, trimmed)
		}
	}
	return queries
}

// humanBytes mirrors the package's marker formatting. Kept local so the CLI's
// stats line cannot drift into a different spelling than the marker.
func humanBytes(n int64) string {
	if n < 1024 {
		return strconv.FormatInt(n, 10) + " B"
	}
	units := []string{"KB", "MB", "GB", "TB"}
	value := float64(n) / 1024
	unit := 0
	for value >= 1024 && unit < len(units)-1 {
		value /= 1024
		unit++
	}
	rendered := strconv.FormatFloat(value, 'f', 1, 64)
	rendered = strings.TrimSuffix(rendered, ".0")
	return rendered + " " + units[unit]
}
