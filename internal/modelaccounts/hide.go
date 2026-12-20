package modelaccounts

import "strings"

// providerHidden reports whether the operator hide-list
// (quota_channels.enabled_providers) hides a provider. The list only ever
// HIDES discovered accounts — it never adds one. Absent entries are
// visible; only an explicit false (or, for a legacy list, absence from the
// list) hides.
func providerHidden(provider string, raw any) bool {
	switch v := raw.(type) {
	case map[string]any:
		enabled, present := v[provider]
		if !present {
			return false
		}
		on, ok := enabled.(bool)
		return ok && !on
	case []any:
		for _, item := range v {
			name, ok := item.(string)
			if ok && strings.ToLower(strings.TrimSpace(name)) == provider {
				return false
			}
		}
		return true
	}
	return false
}

// applyHideList flags accounts hidden by the operator hide-list. Hidden
// accounts keep their keys, ordinals and channel bindings (unhiding must
// re-adopt the same row) — the adapter simply renders no row for them.
func applyHideList(accounts []Account, in Inputs) {
	for i := range accounts {
		if providerHidden(accounts[i].Provider, in.EnabledProviders) {
			accounts[i].Hidden = true
		}
	}
}
