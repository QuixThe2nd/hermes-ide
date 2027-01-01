package progresscard

import (
	"encoding/json"
	"os"
	"testing"
)

func TestDescribeRetain(t *testing.T) {
	data, err := os.ReadFile("testdata/retain.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name string
		Args map[string]any
		Want string
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			if got := DescribeRetain(tc.Args); got != tc.Want {
				t.Errorf("progress = %q, want %q", got, tc.Want)
			}
			if tc.Args != nil {
				tc.Args["content"] = "private fact"
				tc.Args["context"] = "private label"
				tc.Args["tags"] = []any{"private tag"}
				if got := DescribeRetain(tc.Args); got != tc.Want {
					t.Errorf("adding private fields changed progress to %q", got)
				}
			}
		})
	}
}
