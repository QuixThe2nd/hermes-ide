// Package mcppurpose is the canonical contract for the purpose phrase the
// model attaches to native MCP tool calls, so that "describe" tool progress
// can say what a call is for instead of printing "mcp__browse__execute".
//
// The phrase travels in an optional "description" argument that Hermes adds
// to each tool's schema. Three rules keep that safe:
//
//   - Ownership comes from the server's own schema, never from the call. A
//     server may already have a "description" parameter (an issue body, say);
//     its schema and its values then pass through untouched.
//   - A Hermes-owned phrase is display-only. The server never declared it, may
//     reject it as an unknown argument, and must not receive it on any attempt.
//   - Inputs are never mutated: the progress row and the transcript read the
//     same arguments the call was built from.
//   - Rewording a Hermes-owned phrase does not make a new call. Loop detection
//     compares what the server receives, or a model stuck on one call would
//     escape it by describing each attempt differently.
//
// The Python twin is tools/mcp_tool_schema.py (server_owns_purpose,
// _convert_mcp_schema, mcp_tool_label) with the argument filter applied in
// tools/mcp_tool_handlers.py and call identity in agent/tool_guardrails.py.
// Both sides assert testdata/cases.json.
package mcppurpose

import (
	"maps"
	"reflect"
	"strings"
)

// Field is the argument that carries the purpose phrase. It matches the
// built-in tools that already take one, so one renderer covers both.
const Field = "description"

// toolPrefix marks a native MCP tool: mcp__<server>__<tool>.
const (
	toolPrefix = "mcp__"
	separator  = "__"
)

// propertyText tells the model how to fill the field. It is part of every
// request's tool schemas, so changing it invalidates cached prompt prefixes.
const propertyText = `One short phrase (max ~80 chars) saying WHAT this call is for. ` +
	`Start with an -ing verb, e.g. "Counting Gmail messages by sender". ` +
	`Shown to the user as progress and never sent to the MCP server. ` +
	`Never put secrets, code or payload here.`

// Property returns a fresh copy of the schema Hermes adds for Field.
func Property() map[string]any {
	return map[string]any{"type": "string", "description": propertyText}
}

// ServerOwned reports whether the server's raw input schema declares its own
// top-level Field property.
//
// "Top-level" is about the argument object, not the schema's nesting: a root
// $ref or an allOf/anyOf/oneOf branch describes that same object, so a Field
// declared there is the server's too, and dropping it would lose user data. A
// "description" annotation on the schema, or one nested inside another
// property, is not. Naming Field in "required" without declaring it is not a
// declaration either; schema normalization prunes that entry.
//
// Each local reference is followed once, so cyclic and densely connected
// definitions terminate in linear time. Remote references are never fetched.
func ServerOwned(schema map[string]any) bool {
	pending := []any{schema}
	followed := map[string]bool{}
	for len(pending) > 0 {
		last := len(pending) - 1
		node, isObject := pending[last].(map[string]any)
		pending = pending[:last]
		if !isObject {
			continue
		}
		if properties, ok := node["properties"].(map[string]any); ok {
			if _, declared := properties[Field]; declared {
				return true
			}
		}
		for _, keyword := range []string{"allOf", "anyOf", "oneOf"} {
			if branches, ok := node[keyword].([]any); ok {
				pending = append(pending, branches...)
			}
		}
		if ref, ok := node["$ref"].(string); ok && !followed[ref] {
			followed[ref] = true
			pending = append(pending, resolve(schema, ref))
		}
	}
	return false
}

// pointerUnescape decodes the two JSON Pointer escapes in one left-to-right
// pass, so "~01" becomes "~1" rather than "/".
var pointerUnescape = strings.NewReplacer("~1", "/", "~0", "~")

// resolve follows a local "#/a/b" reference from root. It returns nil when the
// reference is remote or leads nowhere.
func resolve(root map[string]any, ref string) any {
	pointer, local := strings.CutPrefix(ref, "#/")
	if !local {
		return nil
	}
	var node any = root
	for _, token := range strings.Split(pointer, "/") {
		object, ok := node.(map[string]any)
		if !ok {
			return nil
		}
		node = object[pointerUnescape.Replace(token)]
	}
	return node
}

// Expose returns the parameters the model sees. raw is the schema the server
// sent and decides ownership; parameters is its provider-normalized form. The
// added property stays optional, so a model that skips it still makes a valid
// call.
func Expose(raw, parameters map[string]any) map[string]any {
	if ServerOwned(raw) {
		return parameters
	}
	declared, _ := parameters["properties"].(map[string]any)
	properties := make(map[string]any, len(declared)+1)
	maps.Copy(properties, declared)
	properties[Field] = Property()
	exposed := make(map[string]any, len(parameters)+1)
	maps.Copy(exposed, parameters)
	exposed["properties"] = properties
	return exposed
}

// Outbound returns the arguments to send to the server. Callers compute it
// once per call and reuse it for every retry, so no recovery path can fall
// back to the unfiltered arguments. The value's type is irrelevant: a blank or
// malformed phrase is still not the server's.
func Outbound(raw, args map[string]any) map[string]any {
	if ServerOwned(raw) {
		return args
	}
	sent := make(map[string]any, len(args))
	for name, value := range args {
		if name != Field {
			sent[name] = value
		}
	}
	return sent
}

// Repeats reports whether two calls to one tool are the same call to loop
// detection. raw is the server's schema as recorded at registration. An
// unregistered tool has no recorded owner for Field, so every argument counts:
// treating a real change as a repeat would block legitimate work, while the
// opposite mistake only delays a loop warning.
func Repeats(raw map[string]any, registered bool, first, second map[string]any) bool {
	if registered {
		first, second = Outbound(raw, first), Outbound(raw, second)
	}
	return maps.EqualFunc(first, second, func(a, b any) bool { return reflect.DeepEqual(a, b) })
}

// Label names the server and tool of an MCP call that came without a usable
// phrase. ok is false for names that are not MCP tools. It takes only the
// name, so argument values cannot reach the progress row.
//
// The last separator splits the name because plugin server keys contain one
// themselves. That is a display choice: registry names are sanitized and may
// be truncated, so a label must never be used to route a call.
func Label(registryName string) (label string, ok bool) {
	name, ok := strings.CutPrefix(registryName, toolPrefix)
	if !ok {
		return "", false
	}
	server, tool := "", name
	if cut := strings.LastIndex(name, separator); cut >= 0 {
		server, tool = name[:cut], name[cut+len(separator):]
	}
	server, tool = words(server), words(tool)
	switch {
	case server != "" && tool != "":
		return "Using " + server + ": " + tool, true
	case server != "" || tool != "":
		return "Using " + server + tool, true
	default:
		return "Using an MCP tool", true
	}
}

// words turns an identifier into plain text. Underscores would also be read
// as emphasis by Markdown chat clients.
func words(identifier string) string {
	return strings.Join(strings.Fields(strings.ReplaceAll(identifier, "_", " ")), " ")
}
