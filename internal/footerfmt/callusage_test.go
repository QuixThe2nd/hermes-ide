package footerfmt

import (
	"encoding/json"
	"reflect"
	"testing"
)

func TestReadCallUsage(t *testing.T) {
	cases := []struct {
		name, provider, apiMode, raw string
		prompt, output               int
		cached                       *int
	}{
		{"chat total already includes the cache", "openrouter", "chat_completions",
			`{"prompt_tokens": 100, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 88}}`, 100, 9, ip(88)},
		{"chat measured miss", "openrouter", "chat_completions",
			`{"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 0}}`, 100, 0, ip(0)},
		{"chat null counter is unreported", "openrouter", "chat_completions",
			`{"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": null}}`, 100, 0, nil},
		{"chat null details fall through to a top-level counter", "deepseek", "",
			`{"prompt_tokens": 100, "prompt_tokens_details": null, "prompt_cache_hit_tokens": 40}`, 100, 0, ip(40)},
		{"chat zero falls through to a later non-zero counter", "openrouter", "chat_completions",
			`{"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 0}, "cached_tokens": 30}`, 100, 0, ip(30)},
		{"chat server with Anthropic names", "local", "chat_completions",
			`{"input_tokens": 100, "output_tokens": 9}`, 100, 9, nil},
		{"anthropic input excludes both cache buckets", "anthropic", "",
			`{"input_tokens": 10, "output_tokens": 9, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 5}`, 95, 9, ip(80)},
		{"anthropic wire on another provider", "minimax", " Anthropic_Messages ",
			`{"input_tokens": 10, "cache_read_input_tokens": 0}`, 10, 0, ip(0)},
		{"codex total already includes the cache", "openai-codex", "codex_responses",
			`{"input_tokens": 100, "output_tokens": 9, "input_tokens_details": {"cached_tokens": 60}}`, 100, 9, ip(60)},
		{"codex ignores the chat counters", "openai-codex", "codex_responses",
			`{"input_tokens": 100, "input_tokens_details": {}, "cached_tokens": 60}`, 100, 0, nil},
		{"cache buckets above the total raise it", "openrouter", "chat_completions",
			`{"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 5}}`, 13, 0, ip(8)},
		{"negative and non-numeric counters read as zero", "openrouter", "chat_completions",
			`{"prompt_tokens": -5, "completion_tokens": "many", "cached_tokens": -1}`, 0, 0, ip(0)},
		{"moa preset over an Anthropic aggregator", "moa", "chat_completions",
			`{"prompt_tokens": 66600, "completion_tokens": 90, "prompt_tokens_details": {"cached_tokens": 65000, "cache_write_tokens": 1000}}`, 66600, 90, ip(65000)},
		{"moa preset whose aggregator reported no cache counter", "moa", "chat_completions",
			`{"prompt_tokens": 600, "completion_tokens": 90, "prompt_tokens_details": null}`, 600, 90, nil},
	}
	for _, tc := range cases {
		var raw map[string]any
		if err := json.Unmarshal([]byte(tc.raw), &raw); err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		got, ok := ReadCallUsage(raw, tc.provider, tc.apiMode, 2)
		if !ok || got.PromptTokens != tc.prompt || got.OutputTokens != tc.output || got.Seconds != 2 {
			t.Errorf("%s: ReadCallUsage = %+v, %v; want prompt %d, output %d", tc.name, got, ok, tc.prompt, tc.output)
		}
		if (got.CacheReadTokens == nil) != (tc.cached == nil) {
			t.Errorf("%s: cache reported = %v, want %v", tc.name, got.CacheReadTokens != nil, tc.cached != nil)
		} else if tc.cached != nil && *got.CacheReadTokens != *tc.cached {
			t.Errorf("%s: cached = %d, want %d", tc.name, *got.CacheReadTokens, *tc.cached)
		}
		back, ok := ReadCallUsage(ChatUsage(raw, tc.provider, tc.apiMode), "moa", "chat_completions", 2)
		if !ok || !reflect.DeepEqual(back, got) {
			t.Errorf("%s: read back through ChatUsage = %+v, %v; want %+v", tc.name, back, ok, got)
		}
	}
	if ChatUsage(nil, "anthropic", "") != nil {
		t.Error("a response without usage must stay without usage in the chat shape")
	}
	if _, ok := ReadCallUsage(nil, "openrouter", "chat_completions", 2); ok {
		t.Error("a response without usage must not count as a call")
	}
}
