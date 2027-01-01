package injectionlabels

import (
	"regexp"
	"strings"
)

// Route is where a provider request goes: the model it asks for, the base URL
// and the provider. A name learned on one route says nothing about another.
type Route struct {
	Model, BaseURL, Provider string
}

// LLMCall is one announced provider request and the model its line names.
type LLMCall struct {
	ID      int // never 0, never reused
	Route   Route
	Attempt int
	Shown   string
}

// Heading renders the call's progress line.
func (c *LLMCall) Heading() string {
	return LLMCallHeading(c.Shown, c.Attempt)
}

// ServedModels picks the model name for one agent's "is thinking" lines. Behind
// a routing proxy the requested model is only an alias, and the model that
// serves it is known once the response starts. So a request is announced under
// the model that last served its exact route, if any, and its own response
// corrects the line. The zero value is ready to use.
//
// Mirrored by the emitters in agent/context_injection_cards.py;
// testdata/served_model_scenarios.json pins both.
type ServedModels struct {
	calls  int
	served map[Route]string
}

// Announce records a request that is about to be sent.
func (s *ServedModels) Announce(route Route, attempt int) *LLMCall {
	s.calls++
	shown := s.served[route]
	if shown == "" {
		shown = route.Model
	}
	return &LLMCall{ID: s.calls, Route: route, Attempt: attempt, Shown: shown}
}

// Served records the model name found in the response to call and reports
// whether the call's line has to change. deployment says the name comes from
// the proxy's deployment header. Any other name equal to the requested one is
// the proxy repeating its alias, which says nothing about what served it. A nil
// call was never announced: it has no line, and no route to credit.
func (s *ServedModels) Served(call *LLMCall, served string, deployment bool) bool {
	if call == nil {
		return false
	}
	name, requested := DisplayModelName(served), DisplayModelName(call.Route.Model)
	if name == "" || (!deployment && strings.EqualFold(name, requested)) {
		return false
	}
	if SameModel(name, requested) {
		name = requested
	}
	same := SameModel(name, call.Shown)
	if same {
		name = call.Shown // keep the spelling on the line for the next call too
	}
	if s.served == nil {
		s.served = map[Route]string{}
	}
	s.served[call.Route], call.Shown = name, name
	return !same
}

// DisplayModelName is the model name without the vendor and router prefixes
// ("anthropic/claude-opus-5-6" is "claude-opus-5-6").
func DisplayModelName(model string) string {
	model = strings.TrimSpace(model)
	if name := model[strings.LastIndex(model, "/")+1:]; name != "" {
		return name
	}
	return model
}

var snapshotDate = regexp.MustCompile(`^-\d{4}(-\d{2}-\d{2}|\d{4})$`)

// SameModel reports whether two names mean the same model: equal without their
// vendors, or one is the dated snapshot of the other. Providers answer a
// request for "gpt-5.2" as "gpt-5.2-2025-12-11", which is not a different
// model worth correcting a line for.
func SameModel(a, b string) bool {
	short, long := strings.ToLower(DisplayModelName(a)), strings.ToLower(DisplayModelName(b))
	if len(short) > len(long) {
		short, long = long, short
	}
	date, ok := strings.CutPrefix(long, short)
	return ok && (date == "" || short != "" && snapshotDate.MatchString(date))
}
