package modelaccounts

import (
	"net"
	"net/url"
	"sort"
	"strings"
)

// ProviderSpec is one row of the display-provider registry. The registry is
// the single place that knows how a pool slug, a base_url host, a token
// shape, or an upstream model family maps to the provider shown on the
// Discord Providers wall.
type ProviderSpec struct {
	ID    string
	Label string
	// Slugs are native credential_pool / providers.<slug> keys.
	Slugs []string
	// Hosts are upstream API hostnames (no scheme, no port).
	Hosts []string
	// EnvVars are .env variables that alone constitute a linked account.
	EnvVars []string
	// TokenPrefixes identify an upstream credential by shape (e.g.
	// "sk-ant-"). Bare "sk-" is deliberately absent: LiteLLM virtual keys
	// share it, and a caller key is never an account credential.
	TokenPrefixes []string
	// ModelFamilies match the LiteLLM litellm_params.model prefix before
	// the first "/" (e.g. "anthropic/claude-..." → "anthropic").
	ModelFamilies []string
	// DefaultBaseURL backfills BaseURL for native entries that omit it.
	DefaultBaseURL string
	// JWTAccountClaims names, in priority order, the JWT payload claims
	// that identify the upstream ACCOUNT behind an OAuth token (never the
	// token itself): two tokens whose claim matches are the same account
	// even after rotation. Empty for providers without a derivable
	// identity — those never merge by claim.
	JWTAccountClaims []string
}

// registry maps every linking surface to a display provider. Order matters
// only for token-prefix scans, and every prefix is unambiguous.
var registry = []ProviderSpec{
	{
		ID: "anthropic", Label: "Claude",
		Slugs:          []string{"anthropic", "claude", "claude-code"},
		Hosts:          []string{"api.anthropic.com"},
		EnvVars:        []string{"ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"},
		TokenPrefixes:  []string{"sk-ant-"},
		ModelFamilies:  []string{"anthropic", "claude"},
		DefaultBaseURL: "https://api.anthropic.com",
	},
	{
		ID: "kimi", Label: "Kimi",
		Slugs:          []string{"kimi", "kimi-coding", "kimi-coding-cn", "moonshot"},
		Hosts:          []string{"api.kimi.com", "api.moonshot.cn", "api.moonshot.ai"},
		EnvVars:        []string{"KIMI_API_KEY", "MOONSHOT_API_KEY"},
		TokenPrefixes:  []string{"sk-kimi-"},
		ModelFamilies:  []string{"kimi", "moonshot"},
		DefaultBaseURL: "https://api.kimi.com/coding/v1",
	},
	{
		ID: "zai", Label: "z.ai",
		Slugs:          []string{"zai", "z-ai", "zhipu", "glm"},
		Hosts:          []string{"api.z.ai", "open.bigmodel.cn"},
		EnvVars:        []string{"ZAI_API_KEY"},
		ModelFamilies:  []string{"zai", "zhipu", "glm"},
		DefaultBaseURL: "https://api.z.ai/api/paas/v4",
	},
	{
		ID: "codex", Label: "Codex",
		Slugs:            []string{"openai-codex", "codex"},
		Hosts:            []string{"chatgpt.com"},
		DefaultBaseURL:   "https://chatgpt.com/backend-api/codex",
		JWTAccountClaims: []string{"chatgpt_account_id"},
	},
	{
		ID: "openai", Label: "OpenAI",
		Slugs:          []string{"openai"},
		Hosts:          []string{"api.openai.com"},
		EnvVars:        []string{"OPENAI_API_KEY"},
		ModelFamilies:  []string{"openai", "gpt"},
		DefaultBaseURL: "https://api.openai.com/v1",
	},
	{
		ID: "grok", Label: "Grok",
		Slugs:            []string{"xai-oauth", "xai", "grok"},
		Hosts:            []string{"grok.com", "api.x.ai"},
		EnvVars:          []string{"XAI_API_KEY"},
		ModelFamilies:    []string{"grok", "xai"},
		DefaultBaseURL:   "https://api.x.ai/v1",
		JWTAccountClaims: []string{"account", "sub"},
	},
	{
		ID: "openrouter", Label: "OpenRouter",
		Slugs:          []string{"openrouter"},
		Hosts:          []string{"openrouter.ai"},
		EnvVars:        []string{"OPENROUTER_API_KEY"},
		TokenPrefixes:  []string{"sk-or-"},
		ModelFamilies:  []string{"openrouter"},
		DefaultBaseURL: "https://openrouter.ai/api/v1",
	},
	{
		ID: "minimax", Label: "MiniMax",
		Slugs:          []string{"minimax", "minimax-oauth", "minimax-cn"},
		Hosts:          []string{"api.minimax.io", "api.minimaxi.com", "api.minimax.chat"},
		EnvVars:        []string{"MINIMAX_API_KEY", "MINIMAX_CN_API_KEY"},
		ModelFamilies:  []string{"minimax"},
		DefaultBaseURL: "https://api.minimax.io/anthropic",
	},
	{
		ID: "alibaba", Label: "Alibaba",
		Slugs:          []string{"alibaba-coding-plan", "alibaba", "dashscope", "qwen"},
		Hosts:          []string{"coding-intl.dashscope.aliyuncs.com", "coding.dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope.aliyuncs.com"},
		EnvVars:        []string{"ALIBABA_CODING_PLAN_API_KEY", "DASHSCOPE_API_KEY"},
		ModelFamilies:  []string{"qwen", "dashscope"},
		DefaultBaseURL: "https://coding-intl.dashscope.aliyuncs.com/v1",
	},
	{
		ID: "copilot", Label: "GitHub Copilot",
		// GITHUB_TOKEN/GH_TOKEN are deliberately not EnvVars: a GitHub CLI
		// token is not necessarily a Copilot subscription credential. The
		// copilot pool slug (seeded by the real OAuth exchange) is the
		// authoritative link.
		Slugs:         []string{"copilot", "github-copilot", "copilot-acp"},
		Hosts:         []string{"api.github.com", "api.individual.githubcopilot.com", "api.business.githubcopilot.com", "copilot-proxy.githubusercontent.com"},
		ModelFamilies: []string{"copilot"},
	},
	{
		ID: "actual", Label: "Actual",
		Slugs:          []string{"actual", "actual-computer"},
		Hosts:          []string{"api.actual.inc"},
		EnvVars:        []string{"ACTUAL_API_KEY"},
		ModelFamilies:  []string{"actual"},
		DefaultBaseURL: "https://api.actual.inc/v1",
	},
}

// UnknownProviderID marks accounts no registry rule claimed. They stay in
// the output with a neutral host-derived label — never silently dropped.
const UnknownProviderID = "unknown"

func providerBySlug(slug string) *ProviderSpec {
	norm := strings.ToLower(strings.TrimSpace(slug))
	if norm == "" {
		return nil
	}
	for i := range registry {
		for _, s := range registry[i].Slugs {
			if norm == s {
				return &registry[i]
			}
		}
	}
	return nil
}

// providerSpecByID resolves a registry provider by its ID ("codex", "grok").
func providerSpecByID(id string) *ProviderSpec {
	for i := range registry {
		if registry[i].ID == id {
			return &registry[i]
		}
	}
	return nil
}

func providerByHost(host string) *ProviderSpec {
	norm := strings.ToLower(strings.TrimSpace(host))
	if norm == "" {
		return nil
	}
	for i := range registry {
		for _, h := range registry[i].Hosts {
			if norm == h || strings.HasSuffix(norm, "."+h) {
				return &registry[i]
			}
		}
	}
	return nil
}

func providerByToken(token string) *ProviderSpec {
	for i := range registry {
		for _, p := range registry[i].TokenPrefixes {
			if strings.HasPrefix(token, p) {
				return &registry[i]
			}
		}
	}
	return nil
}

func providerByModelFamily(family string) *ProviderSpec {
	norm := strings.ToLower(strings.TrimSpace(family))
	if norm == "" {
		return nil
	}
	for i := range registry {
		for _, f := range registry[i].ModelFamilies {
			if norm == f {
				return &registry[i]
			}
		}
	}
	return nil
}

// providerByEnvVar resolves a bare .env variable to its provider.
func providerByEnvVar(name string) *ProviderSpec {
	for i := range registry {
		for _, v := range registry[i].EnvVars {
			if name == v {
				return &registry[i]
			}
		}
	}
	return nil
}

// RegistryEnvVars returns the sorted .env variable names that alone
// constitute a linked account for some registry provider. The Python
// adapter filters bridge inputs to exactly this set so unrelated secrets
// (bot tokens, webhook secrets, ...) never cross the Go boundary.
func RegistryEnvVars() []string {
	seen := map[string]bool{}
	var out []string
	for _, spec := range registry {
		for _, name := range spec.EnvVars {
			if seen[name] {
				continue
			}
			seen[name] = true
			out = append(out, name)
		}
	}
	sort.Strings(out)
	return out
}

// hostnameOf extracts a lowercase hostname (no port) from a base_url.
func hostnameOf(baseURL string) string {
	raw := strings.TrimSpace(baseURL)
	if raw == "" {
		return ""
	}
	if !strings.Contains(raw, "://") {
		raw = "https://" + raw
	}
	parsed, err := url.Parse(raw)
	if err != nil {
		return ""
	}
	return strings.ToLower(parsed.Hostname())
}

// hostFamily normalizes the upstream host so account identity distinguishes
// "same key, same service" from "same key behind a different route".
// Registry hosts collapse to their provider domain (api.kimi.com and
// api.moonshot.cn are the same Kimi family); IPs and unknown hosts keep
// host[:port] so two distinct proxies never merge.
func hostFamily(baseURL string) string {
	raw := strings.TrimSpace(baseURL)
	if raw == "" {
		return ""
	}
	withScheme := raw
	if !strings.Contains(withScheme, "://") {
		withScheme = "https://" + withScheme
	}
	parsed, err := url.Parse(withScheme)
	if err != nil {
		return ""
	}
	host := strings.ToLower(parsed.Hostname())
	if host == "" {
		return ""
	}
	if spec := providerByHost(host); spec != nil && len(spec.Hosts) > 0 {
		primary := spec.Hosts[0]
		labels := strings.Split(primary, ".")
		if len(labels) >= 2 {
			return strings.Join(labels[len(labels)-2:], ".")
		}
		return primary
	}
	if net.ParseIP(host) != nil {
		if port := parsed.Port(); port != "" {
			return host + ":" + port
		}
		return host
	}
	labels := strings.Split(host, ".")
	if len(labels) >= 2 {
		return strings.Join(labels[len(labels)-2:], ".")
	}
	return host
}

// baseLabelFor derives the neutral display label for a provider id; unknown
// providers fall back to their host family so the row still names something
// recognizable without inventing a vendor.
func baseLabelFor(providerID, family string) string {
	for i := range registry {
		if registry[i].ID == providerID {
			return registry[i].Label
		}
	}
	if family != "" {
		return family
	}
	return "linked account"
}
