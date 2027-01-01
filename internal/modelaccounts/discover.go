package modelaccounts

import (
	"fmt"
	"sort"
	"strings"
)

// deadPoolStatus marks a native credential the pool quarantined as
// permanently failed; a working LiteLLM-held copy of the same account is
// preferred for the row's reading, though both entries stay in the output.
const deadPoolStatus = "dead"

// Adapter-reported quota-read liveness values carried in
// Inputs.AccountStatus, keyed by account key. "auth_dead" means the
// credential itself was rejected (HTTP 401/403) — never a transient
// failure, which leaves the prior status untouched.
const (
	accountStatusOK       = "ok"
	accountStatusAuthDead = "auth_dead"
)

// Discover unions native and LiteLLM accounts into the stable, de-duplicated
// row set for the Providers wall.
//
// Merge order:
//  1. cross-source: same (provider, secret fingerprint) in both surfaces →
//     one account, native key, source "native+litellm";
//  2. account identity: two accounts proven to be the same upstream account
//     — Anthropic profile UUIDs fetched by the adapter, or a JWT account
//     claim (Codex chatgpt account id, xAI account/sub) derived from the
//     token itself — fold to one account, both fingerprints retained, and a
//     dead credential never supplies the row's reading while a live twin
//     of the same account is known;
//  3. anything left distinct stays its own row — different fingerprints are
//     different accounts or a stale copy, and the adapter's probe decides
//     which one supplies the reading.
func Discover(in Inputs) Outputs {
	native, warnNative := nativeAccounts(in)
	litellm, warnLite := litellmAccounts(in, native)
	warnings := append(append([]string{}, warnNative...), warnLite...)

	probeRequests := anthropicProbeRequests(native, litellm, in.Identities)

	accounts := append(append([]Account{}, native...), litellm...)
	accounts = mergeCrossSource(accounts)
	accounts = mergeAccountIdentities(accounts, in.Identities)
	applySupersede(accounts, in, &warnings)

	sort.SliceStable(accounts, func(i, j int) bool {
		if accounts[i].Provider != accounts[j].Provider {
			return accounts[i].Provider < accounts[j].Provider
		}
		return accounts[i].Key < accounts[j].Key
	})

	ordinals, highWater := assignOrdinals(accounts, in)
	for i := range accounts {
		accounts[i].Ordinal = ordinals[accounts[i].Key]
	}
	applyHideList(accounts, in)
	assignLabels(accounts, ordinals)

	litellmEcho := in.LiteLLM
	litellmEcho.ModelInfo = nil
	return Outputs{
		Accounts:      accounts,
		ProbeRequests: probeRequests,
		Ordinals:      ordinals,
		HighWater:     highWater,
		Channels:      planChannels(accounts, in),
		DisplayOrder:  displayOrder(accounts, ordinals),
		LiteLLM:       litellmEcho,
		Warnings:      warnings,
	}
}

// applySupersede retires the rendering of a native account whose credential
// the adapter's quota read proved auth-dead (HTTP 401/403) when a WORKING
// LiteLLM-served account covers the same provider. The row is never deleted:
// the account keeps its key, ordinal and channel binding (like a hidden one)
// and the adapter simply stops rendering it; if the LiteLLM row later fails,
// the native row returns with its own error — nothing is hidden while
// nothing works.
func applySupersede(accounts []Account, in Inputs, warnings *[]string) {
	workingLiteLLM := map[string]bool{}
	for _, acct := range accounts {
		if acct.Source == SourceLiteLLM && in.AccountStatus[acct.Key] == accountStatusOK {
			workingLiteLLM[acct.Provider] = true
		}
	}
	for i := range accounts {
		acct := &accounts[i]
		if acct.Source != SourceNative || acct.Superseded {
			continue
		}
		if in.AccountStatus[acct.Key] != accountStatusAuthDead {
			continue
		}
		if !workingLiteLLM[acct.Provider] {
			continue
		}
		acct.Superseded = true
		*warnings = append(*warnings, fmt.Sprintf("native %s account %s is auth-dead; superseded by the working litellm-served row (kept in state, not rendered)", acct.Provider, acct.Key))
	}
}

// mergeCrossSource folds a LiteLLM account into the native account holding
// the same secret for the same provider. The native record survives (its
// key derives from the stable pool entry id); the surviving credential
// prefers the side that works — a DEAD native credential never supplies the
// reading while a LiteLLM copy of the same secret is right there.
func mergeCrossSource(accounts []Account) []Account {
	out := make([]Account, 0, len(accounts))
	byFP := map[string]int{} // provider + fingerprint → index in out
	for _, acct := range accounts {
		if acct.Source == SourceNative {
			if acct.Credential.Kind != CredKindStore {
				// A bare store slot never merges with a LiteLLM copy by
				// fingerprint: store secrets rotate on refresh, so the
				// fingerprint is not the account identity. (Native twins of
				// a store slot already merged in nativeAccounts; JWT
				// providers merge by account identity below.)
				if _, exists := byFP[acct.Provider+"\x00"+acct.Fingerprint]; !exists {
					byFP[acct.Provider+"\x00"+acct.Fingerprint] = len(out)
				}
			}
			out = append(out, acct)
			continue
		}
		idx, merge := byFP[acct.Provider+"\x00"+acct.Fingerprint]
		if !merge {
			out = append(out, acct)
			continue
		}
		survivor := &out[idx]
		survivor.Source = SourceBoth
		survivor.Fingerprints = unionStrings(survivor.Fingerprints, acct.Fingerprints)
		if survivor.LastStatus == deadPoolStatus {
			survivor.Credential = acct.Credential
		}
		if survivor.ModelHint == "" {
			survivor.ModelHint = acct.ModelHint
		}
	}
	return out
}

// mergeAccountIdentities folds accounts proven to be the same upstream
// account: the Anthropic profile identity fetched by the adapter, or the
// JWT-claim identity derived from the token itself (Codex chatgpt account
// id, xAI account/sub — see identity.go). The durable answer to "the store
// slot and both pool entries are ONE Grok account" and "the native OAuth
// token and the LiteLLM-held sk-ant-oat... are the same Claude account".
//
// An Anthropic account UUID is a person; quota belongs to the organization.
// While the logins present name at most one organization for an account, the
// account UUID alone identifies the plan. With several, the organization is
// part of the identity, and a login that names none has an unknown plan: it
// is not merged by identity and stays its own account.
func mergeAccountIdentities(accounts []Account, identities []Identity) []Account {
	profiles := map[string]Identity{} // by fingerprint
	for _, id := range identities {
		if id.AccountUUID != "" {
			profiles[id.Fingerprint] = id
		}
	}
	organizations := map[string][]string{} // by account UUID, distinct
	for _, acct := range accounts {
		if acct.identity == "" {
			id := profiles[acct.Fingerprint]
			organizations[id.AccountUUID] = unionStrings(organizations[id.AccountUUID], []string{id.OrganizationUUID})
		}
	}
	identityOf := func(acct Account) string {
		if acct.identity != "" {
			return acct.identity
		}
		id := profiles[acct.Fingerprint]
		if len(organizations[id.AccountUUID]) < 2 {
			return id.AccountUUID
		}
		if id.OrganizationUUID == "" {
			return ""
		}
		return id.AccountUUID + "\x00" + id.OrganizationUUID
	}
	indexByIdentity := map[string]int{}
	out := make([]Account, 0, len(accounts))
	for _, acct := range accounts {
		identity := identityOf(acct)
		if identity == "" {
			out = append(out, acct)
			continue
		}
		idx, dup := indexByIdentity[acct.Provider+"\x00"+identity]
		if !dup {
			indexByIdentity[acct.Provider+"\x00"+identity] = len(out)
			out = append(out, acct)
			continue
		}
		survivor := &out[idx]
		// The native record wins the row identity; a LiteLLM-only pair keeps
		// the first-seen key. Either way both fingerprints stay attached.
		if survivor.Source == SourceLiteLLM && acct.Source != SourceLiteLLM {
			fps := unionStrings(acct.Fingerprints, survivor.Fingerprints)
			source := mergedSource(survivor.Source, acct.Source)
			identity := survivor.identity
			*survivor = acct
			survivor.Fingerprints = fps
			survivor.Source = source
			if survivor.identity == "" {
				survivor.identity = identity
			}
		} else {
			survivor.Fingerprints = unionStrings(survivor.Fingerprints, acct.Fingerprints)
			survivor.Source = mergedSource(survivor.Source, acct.Source)
			if survivor.Credential.Kind == "" ||
				(survivor.LastStatus == deadPoolStatus && acct.LastStatus != deadPoolStatus) {
				// A dead credential never supplies the reading while a live
				// twin of the same account is known.
				survivor.Credential = acct.Credential
				survivor.LastStatus = acct.LastStatus
				if survivor.EntryID == "" {
					survivor.EntryID = acct.EntryID
				}
			}
			if survivor.identity == "" {
				survivor.identity = acct.identity
			}
		}
	}
	return out
}

func mergedSource(a, b string) string {
	if a == b {
		return a
	}
	return SourceBoth
}

func unionStrings(a, b []string) []string {
	seen := map[string]bool{}
	out := make([]string, 0, len(a)+len(b))
	for _, list := range [][]string{a, b} {
		for _, item := range list {
			if item == "" || seen[item] {
				continue
			}
			seen[item] = true
			out = append(out, item)
		}
	}
	return out
}

// anthropicProbeRequests lists every Anthropic credential fingerprint with
// no identity yet, pre-merge, so the adapter can fetch both halves of a
// cross-source pair in one pass.
func anthropicProbeRequests(native, litellm []Account, identities []Identity) []ProbeRequest {
	have := map[string]bool{}
	for _, id := range identities {
		have[id.Fingerprint] = true
	}
	seen := map[string]bool{}
	var requests []ProbeRequest
	for _, acct := range append(append([]Account{}, native...), litellm...) {
		if acct.Provider != "anthropic" || acct.Credential.Kind == "" ||
			acct.Credential.Kind == CredKindLiteLLMRoute {
			continue
		}
		fp := acct.Fingerprint
		if have[fp] || seen[fp] {
			continue
		}
		seen[fp] = true
		requests = append(requests, ProbeRequest{
			Fingerprint: fp,
			Provider:    acct.Provider,
			Credential:  acct.Credential,
		})
	}
	return requests
}

// assignOrdinals binds stable display numbers per provider: prior bindings
// (by account key, then by legacy pool entry id) survive, new accounts take
// the next high-water number, and retired numbers are never reclaimed.
func assignOrdinals(accounts []Account, in Inputs) (map[string]int, map[string]int) {
	ordinals := map[string]int{}
	highWater := map[string]int{}
	for provider, n := range in.PriorHighWater {
		highWater[provider] = n
	}
	// Providers are already grouped by the sort above, but walk defensively.
	byProvider := map[string][]int{}
	for i, acct := range accounts {
		byProvider[acct.Provider] = append(byProvider[acct.Provider], i)
	}
	for provider, indexes := range byProvider {
		for _, i := range indexes {
			acct := accounts[i]
			ordinal := 0
			if n, ok := in.PriorOrdinals[acct.Key]; ok && n > 0 {
				ordinal = n
			} else if acct.EntryID != "" {
				if n, ok := in.PriorOrdinalsByEntry[acct.EntryID]; ok && n > 0 {
					ordinal = n
				}
			}
			if ordinal == 0 {
				highWater[provider]++
				ordinal = highWater[provider]
			}
			if ordinal > highWater[provider] {
				highWater[provider] = ordinal
			}
			ordinals[acct.Key] = ordinal
		}
	}
	return ordinals, highWater
}

// ordinalLess orders rendered rows of one provider by stable ordinal
// (label-number order), the account key breaking ties.
func ordinalLess(accounts []Account, ordinals map[string]int) func(a, b int) bool {
	return func(a, b int) bool {
		oa, ob := ordinals[accounts[a].Key], ordinals[accounts[b].Key]
		if oa != ob {
			return oa < ob
		}
		return accounts[a].Key < accounts[b].Key
	}
}

// assignLabels applies the z.ai wallet display rule to every provider,
// numbering only rows that are actually rendered: a single rendered row is
// unnumbered ("Kimi"), several number 1..N in stable ordinal order
// ("Claude 1", "Claude 2", "Claude 3"). Superseded and hidden accounts keep
// their key, ordinal and channel binding in state but render no row, so
// they never consume a display number.
func assignLabels(accounts []Account, ordinals map[string]int) {
	for i := range accounts {
		base := accounts[i].BaseLabel
		if base == "" {
			base = baseLabelFor(accounts[i].Provider, accounts[i].HostFamily)
			accounts[i].BaseLabel = base
		}
		accounts[i].Label = base
	}
	rendered := map[string][]int{}
	for i := range accounts {
		if accounts[i].Superseded || accounts[i].Hidden {
			continue
		}
		rendered[accounts[i].Provider] = append(rendered[accounts[i].Provider], i)
	}
	less := ordinalLess(accounts, ordinals)
	for _, indexes := range rendered {
		if len(indexes) < 2 {
			continue
		}
		sort.Slice(indexes, func(a, b int) bool { return less(indexes[a], indexes[b]) })
		for n, i := range indexes {
			accounts[i].Label = accounts[i].BaseLabel + " " + itoa(n+1)
		}
	}
}

// displayOrder lists the rendered rows' account keys in provider order, one
// provider's rows in label-number order: the same ordinal order assignLabels
// numbers in. Hidden and superseded rows render nothing, so they take no
// slot. The adapter sorts the rows by quota rank; this order settles equal
// ranks.
func displayOrder(accounts []Account, ordinals map[string]int) []string {
	groups := []string{}
	byProvider := map[string][]int{}
	for i := range accounts {
		if accounts[i].Superseded || accounts[i].Hidden {
			continue
		}
		if _, seen := byProvider[accounts[i].Provider]; !seen {
			groups = append(groups, accounts[i].Provider)
		}
		byProvider[accounts[i].Provider] = append(byProvider[accounts[i].Provider], i)
	}
	less := ordinalLess(accounts, ordinals)
	order := []string{}
	for _, provider := range groups {
		indexes := byProvider[provider]
		sort.Slice(indexes, func(a, b int) bool { return less(indexes[a], indexes[b]) })
		for _, i := range indexes {
			order = append(order, accounts[i].Key)
		}
	}
	return order
}

// itoa avoids strconv for the tiny ordinal range; ordinals never exceed the
// account count, and the explicit loop keeps the intent obvious.
func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var digits [8]byte
	i := len(digits)
	for n > 0 {
		i--
		digits[i] = byte('0' + n%10)
		n /= 10
	}
	return strings.TrimLeft(string(digits[i:]), "\x00")
}
