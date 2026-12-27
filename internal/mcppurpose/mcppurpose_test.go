package mcppurpose

import (
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"
)

type call struct {
	Name        string         `json:"name"`
	Schema      map[string]any `json:"schema"`
	ServerOwned bool           `json:"server_owned"`
	Args        map[string]any `json:"args"`
	Sent        map[string]any `json:"sent"`
}

type cases struct {
	Property map[string]any `json:"property"`
	Calls    []call         `json:"calls"`
	Labels   []struct {
		Tool  string  `json:"tool"`
		Label *string `json:"label"`
	} `json:"labels"`
	Repeats []struct {
		Name         string         `json:"name"`
		Schema       map[string]any `json:"schema"`
		Unregistered bool           `json:"unregistered"`
		First        map[string]any `json:"first"`
		Second       map[string]any `json:"second"`
		Same         bool           `json:"same"`
	} `json:"repeats"`
}

func loadCases(t *testing.T) cases {
	t.Helper()
	raw, err := os.ReadFile("testdata/cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table cases
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Calls) == 0 || len(table.Labels) == 0 || len(table.Repeats) == 0 {
		t.Fatal("shared cases are empty")
	}
	return table
}

// encode snapshots a value so a later mutation of the original is visible.
func encode(t *testing.T, value any) string {
	t.Helper()
	out, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

func TestSharedCalls(t *testing.T) {
	table := loadCases(t)
	if !reflect.DeepEqual(Property(), table.Property) {
		t.Fatalf("Property() = %v, shared table has %v", Property(), table.Property)
	}
	for _, c := range table.Calls {
		t.Run(c.Name, func(t *testing.T) {
			schemaBefore, argsBefore := encode(t, c.Schema), encode(t, c.Args)

			if got := ServerOwned(c.Schema); got != c.ServerOwned {
				t.Fatalf("ServerOwned = %v, want %v", got, c.ServerOwned)
			}
			if got := Outbound(c.Schema, c.Args); !reflect.DeepEqual(got, c.Sent) {
				t.Errorf("Outbound = %v, want %v", got, c.Sent)
			}
			checkExposed(t, c, Expose(c.Schema, c.Schema))

			if encode(t, c.Schema) != schemaBefore {
				t.Error("the server's schema was mutated")
			}
			if encode(t, c.Args) != argsBefore {
				t.Error("the caller's arguments were mutated")
			}
		})
	}
}

func TestSharedRepeats(t *testing.T) {
	for _, c := range loadCases(t).Repeats {
		t.Run(c.Name, func(t *testing.T) {
			before := encode(t, []any{c.First, c.Second})
			if got := Repeats(c.Schema, !c.Unregistered, c.First, c.Second); got != c.Same {
				t.Errorf("Repeats(first, second) = %v, want %v", got, c.Same)
			}
			if got := Repeats(c.Schema, !c.Unregistered, c.Second, c.First); got != c.Same {
				t.Errorf("Repeats(second, first) = %v, want %v", got, c.Same)
			}
			if encode(t, []any{c.First, c.Second}) != before {
				t.Error("the caller's arguments were mutated")
			}
		})
	}
}

func checkExposed(t *testing.T, c call, exposed map[string]any) {
	t.Helper()
	if c.ServerOwned {
		if !reflect.DeepEqual(exposed, c.Schema) {
			t.Errorf("a server-owned schema changed: %v", exposed)
		}
		return
	}
	properties, ok := exposed["properties"].(map[string]any)
	if !ok {
		t.Fatalf("exposed schema has no properties: %v", exposed)
	}
	if !reflect.DeepEqual(properties[Field], Property()) {
		t.Errorf("%s = %v, want the Hermes property", Field, properties[Field])
	}
	if !reflect.DeepEqual(exposed["required"], c.Schema["required"]) {
		t.Errorf("required changed to %v", exposed["required"])
	}
	declared, _ := c.Schema["properties"].(map[string]any)
	if len(properties) != len(declared)+1 {
		t.Errorf("exposed %d properties, want the server's %d plus one", len(properties), len(declared))
	}
	for name, want := range declared {
		if !reflect.DeepEqual(properties[name], want) {
			t.Errorf("server property %q changed to %v", name, properties[name])
		}
	}
}

func TestSharedLabels(t *testing.T) {
	for _, c := range loadCases(t).Labels {
		label, ok := Label(c.Tool)
		if ok != (c.Label != nil) {
			t.Errorf("Label(%q) ok = %v, want %v", c.Tool, ok, c.Label != nil)
			continue
		}
		if ok && label != *c.Label {
			t.Errorf("Label(%q) = %q, want %q", c.Tool, label, *c.Label)
		}
	}
}

// A label is what the user sees instead of the registry name, so no spelling
// of server and tool may let the raw form back through.
func TestLabelNeverShowsTheRegistryName(t *testing.T) {
	parts := []string{"", "_", "__", "a", "a_b", "a__b", "_a_", "mcp", "mcp__a"}
	for _, server := range parts {
		for _, tool := range parts {
			name := toolPrefix + server + separator + tool
			label, ok := Label(name)
			if !ok || !strings.HasPrefix(label, "Using ") {
				t.Errorf("Label(%q) = %q, %v", name, label, ok)
			}
			if strings.Contains(label, "_") || strings.Contains(label, "  ") || strings.TrimSpace(label) != label {
				t.Errorf("Label(%q) = %q leaks identifier syntax", name, label)
			}
		}
	}
}

// Exposing twice must be a no-op the second time: once added, the property is
// indistinguishable from a declared one, which is why ownership has to be
// decided from the raw schema and why the cache must store that raw schema.
func TestOwnershipIsOnlyMeaningfulOnTheRawSchema(t *testing.T) {
	raw := map[string]any{"type": "object", "properties": map[string]any{"code": map[string]any{"type": "string"}}}
	exposed := Expose(raw, raw)
	if ServerOwned(raw) || !ServerOwned(exposed) {
		t.Fatalf("ServerOwned(raw) = %v, ServerOwned(exposed) = %v", ServerOwned(raw), ServerOwned(exposed))
	}
	if again := Expose(raw, exposed); !reflect.DeepEqual(again, exposed) {
		t.Errorf("second Expose changed the schema: %v", again)
	}
}

// A malformed schema must still yield a usable tool: one bad entry would
// otherwise stop every tool of that server from registering.
func TestMalformedPropertiesAreReplaced(t *testing.T) {
	raw := map[string]any{"type": "string", "properties": []any{"code"}}
	want := map[string]any{"type": "string", "properties": map[string]any{Field: Property()}}
	if got := Expose(raw, raw); !reflect.DeepEqual(got, want) {
		t.Errorf("Expose = %v, want %v", got, want)
	}
}

func TestExposedSchemasDoNotShareState(t *testing.T) {
	first := Expose(nil, nil)
	first["properties"].(map[string]any)[Field].(map[string]any)["type"] = "integer"
	first["properties"].(map[string]any)["leak"] = true
	second := Expose(nil, nil)["properties"].(map[string]any)
	if len(second) != 1 || !reflect.DeepEqual(second[Field], Property()) {
		t.Errorf("one tool's schema leaked into the next: %v", second)
	}
}

func TestReferencePointers(t *testing.T) {
	owner := map[string]any{"properties": map[string]any{Field: map[string]any{}}}
	for _, tc := range []struct {
		name, key, ref string
		want           bool
	}{
		{"plain", "Issue", "#/$defs/Issue", true},
		{"escaped slash", "a/b", "#/$defs/a~1b", true},
		{"escaped tilde", "a~b", "#/$defs/a~0b", true},
		{"escapes decode once", "a~1b", "#/$defs/a~01b", true},
		{"other definition", "Issue", "#/$defs/Other", false},
		{"through a non-object", "Issue", "#/$ref/Issue", false},
		{"remote", "Issue", "https://example.com/schema.json#/$defs/Issue", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			schema := map[string]any{"$ref": tc.ref, "$defs": map[string]any{tc.key: owner}}
			if got := ServerOwned(schema); got != tc.want {
				t.Errorf("ServerOwned = %v, want %v", got, tc.want)
			}
		})
	}
}

// Schemas come from third-party servers. Following references once per path
// instead of once overall would take factorial time on this one.
func TestDenselyConnectedReferencesTerminate(t *testing.T) {
	const size = 60
	links := make([]any, size)
	for i := range links {
		links[i] = map[string]any{"$ref": fmt.Sprintf("#/$defs/n%d", i)}
	}
	definitions := map[string]any{}
	for i := range links {
		definitions[fmt.Sprintf("n%d", i)] = map[string]any{"anyOf": links}
	}
	schema := map[string]any{"$ref": "#/$defs/n0", "$defs": definitions}
	if ServerOwned(schema) {
		t.Fatal("no definition declares the field")
	}
	definitions["n59"] = map[string]any{"properties": map[string]any{Field: map[string]any{"type": "string"}}}
	if !ServerOwned(schema) {
		t.Fatal("a declaration behind the reference graph was missed")
	}
}
