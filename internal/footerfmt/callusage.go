package footerfmt

import "strings"

// usageShape lists where one API family reports each token counter: candidate
// key paths, first non-zero wins. It is the twin of the _*_USAGE_SHAPE tables
// in agent/usage_pricing.py.
type usageShape struct {
	prompt, output, cacheRead, cacheWrite [][]string
	// promptExcludesCache marks an API that counts cached tokens beside the
	// prompt counter instead of inside it.
	promptExcludesCache bool
}

var (
	anthropicUsage = usageShape{
		prompt:              [][]string{{"input_tokens"}},
		output:              [][]string{{"output_tokens"}},
		cacheRead:           [][]string{{"cache_read_input_tokens"}},
		cacheWrite:          [][]string{{"cache_creation_input_tokens"}},
		promptExcludesCache: true,
	}
	codexUsage = usageShape{
		prompt:     [][]string{{"input_tokens"}},
		output:     [][]string{{"output_tokens"}},
		cacheRead:  [][]string{{"input_tokens_details", "cached_tokens"}},
		cacheWrite: [][]string{{"input_tokens_details", "cache_write_tokens"}, {"input_tokens_details", "cache_creation_tokens"}},
	}
	chatUsage = usageShape{
		prompt: [][]string{{"prompt_tokens"}, {"input_tokens"}},
		output: [][]string{{"completion_tokens"}, {"output_tokens"}},
		cacheRead: [][]string{{"prompt_tokens_details", "cached_tokens"}, {"cache_read_input_tokens"},
			{"prompt_cache_hit_tokens"}, {"cached_tokens"}},
		cacheWrite: [][]string{{"prompt_tokens_details", "cache_write_tokens"},
			{"prompt_tokens_details", "cache_creation_input_tokens"}, {"cache_creation_input_tokens"}, {"cache_write_tokens"}},
	}
)

func shapeFor(provider, apiMode string) usageShape {
	mode := strings.ToLower(strings.TrimSpace(apiMode))
	switch {
	case mode == "anthropic_messages" || strings.ToLower(strings.TrimSpace(provider)) == "anthropic":
		return anthropicUsage
	case mode == "codex_responses":
		return codexUsage
	}
	return chatUsage
}

// counter returns the first non-zero value among paths, and whether any path
// held a number at all: a reported zero is not the same as no report.
func counter(raw map[string]any, paths [][]string) (value int, reported bool) {
	for _, path := range paths {
		var node any = raw
		for _, hop := range path {
			fields, _ := node.(map[string]any)
			node = fields[hop]
		}
		if number, ok := node.(float64); ok {
			reported = true
			if number > 0 {
				return int(number), true
			}
		}
	}
	return 0, reported
}

// ReadCallUsage reads one response's decoded usage object, the twin of
// note_request_usage. The prompt total always includes cached tokens. ok is
// false when the response carried no usage, so the call must not be added.
func ReadCallUsage(raw map[string]any, provider, apiMode string, seconds float64) (call CallUsage, ok bool) {
	if len(raw) == 0 {
		return CallUsage{}, false
	}
	shape := shapeFor(provider, apiMode)
	prompt, _ := counter(raw, shape.prompt)
	output, _ := counter(raw, shape.output)
	read, reported := counter(raw, shape.cacheRead)
	write, _ := counter(raw, shape.cacheWrite)
	if shape.promptExcludesCache {
		prompt += read + write
	}
	call = CallUsage{PromptTokens: max(prompt, read+write), OutputTokens: output, Seconds: seconds}
	if reported {
		call.CacheReadTokens = &read
	}
	return call, true
}

// ChatUsage rewrites one provider's decoded usage object in the chat shape,
// the twin of chat_usage in agent/usage_pricing.py: the prompt total includes
// both cache buckets, and prompt_tokens_details carries only the counters the
// provider reported, so an unreported one never reads as a zero.
func ChatUsage(raw map[string]any, provider, apiMode string) map[string]any {
	call, ok := ReadCallUsage(raw, provider, apiMode, 0)
	if !ok {
		return nil
	}
	shape := shapeFor(provider, apiMode)
	details := map[string]any{}
	if read, reported := counter(raw, shape.cacheRead); reported {
		details["cached_tokens"] = float64(read)
	}
	if write, reported := counter(raw, shape.cacheWrite); reported {
		details["cache_write_tokens"] = float64(write)
	}
	usage := map[string]any{
		"prompt_tokens":     float64(call.PromptTokens),
		"completion_tokens": float64(call.OutputTokens),
		"total_tokens":      float64(call.PromptTokens + call.OutputTokens),
	}
	if len(details) > 0 {
		usage["prompt_tokens_details"] = details
	}
	return usage
}
