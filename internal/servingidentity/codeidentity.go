package servingidentity

import "strings"

// The code identity of a running install, the Go twin of get_code_identity
// in hermes_cli/version_info.py: which commit and version this process runs,
// and where that was learned. Gateway status, restart and shutdown paths
// stamp it, so it has to be cheap and it has to stay true.
//
// Contract (shared with the Python twin, pinned by the shared honesty
// table):
//   - Resolution order is install stamp, then the git checkout, then
//     unknown. A stamp that cannot prove a commit (malformed, empty, or the
//     all-zero placeholder) falls through; it never fails the lookup.
//   - From a checkout only the HEAD commit is needed. A HEAD that cannot be
//     read still answers "git", with no commit.
//   - The first answer holds for the life of the process, even when HEAD
//     moves or a stamp appears: a running process keeps the code it loaded.
//     Only a refresh reads the sources again.
//   - The identity and the full version info share that one answer. Asking
//     for either first fixes both, so they can never name different commits.

const (
	// CodeSourceGit: the commit came from the checkout's HEAD.
	CodeSourceGit = "git"
	// CodeSourceBuild: a stamp whose recorded source is not a known one.
	CodeSourceBuild = "build"
	// CodeSourceUnknown: no usable stamp and no checkout.
	CodeSourceUnknown = "unknown"
)

// InstallStamp is the part of install-stamp.json that identity reads.
type InstallStamp struct {
	Commit          string `json:"commit"`
	BaseVersion     string `json:"baseVersion"`
	Source          string `json:"source"`
	UpdateMechanism string `json:"updateMechanism"`
}

// provesCommit reports whether the stamp is well formed and names a real
// commit rather than nothing or the all-zero placeholder.
func (s *InstallStamp) provesCommit() bool {
	if s == nil {
		return false
	}
	switch s.UpdateMechanism {
	case "self", "external":
		return strings.Trim(s.Commit, "0") != ""
	}
	return false
}

// stampSource keeps the recorded provenance when it is a known one.
func (s *InstallStamp) stampSource() string {
	switch s.Source {
	case "ci", "docker", "fallback", "local", "nix":
		return s.Source
	}
	return CodeSourceBuild
}

// CodeSources is what the install offers at one moment. A nil Stamp means no
// stamp file; a nil Head means no checkout; a Head that is not a commit
// means the checkout exists but its HEAD could not be read.
type CodeSources struct {
	Stamp *InstallStamp `json:"stamp"`
	Head  *string       `json:"head"`
}

// CodeIdentity is one answer. SHA is empty when no commit is provable.
type CodeIdentity struct {
	SHA     string
	Version string
	Source  string
}

// Line renders the answer as "source sha short-sha version", with "none"
// for a missing commit.
func (i CodeIdentity) Line() string {
	sha, short := "none", "none"
	if i.SHA != "" {
		sha, short = i.SHA, shortSHA(i.SHA)
	}
	return strings.Join([]string{i.Source, sha, short, i.Version}, " ")
}

// ResolveCodeIdentity reads the sources once, in order. The package version
// applies unless a stamp records its own.
func ResolveCodeIdentity(packageVersion string, sources CodeSources) CodeIdentity {
	if sources.Stamp.provesCommit() {
		version := sources.Stamp.BaseVersion
		if version == "" {
			version = packageVersion
		}
		return CodeIdentity{SHA: sources.Stamp.Commit, Version: version, Source: sources.Stamp.stampSource()}
	}
	if sources.Head == nil {
		return CodeIdentity{Version: packageVersion, Source: CodeSourceUnknown}
	}
	identity := CodeIdentity{Version: packageVersion, Source: CodeSourceGit}
	if usableSHA(*sources.Head) {
		identity.SHA = *sources.Head
	}
	return identity
}

// CodeIdentityLookup is one process's memory of its identity.
type CodeIdentityLookup struct {
	PackageVersion string
	first          *CodeIdentity
}

// Answer returns the first answer this process gave, resolving it from the
// sources only when there is none yet.
func (l *CodeIdentityLookup) Answer(sources CodeSources) CodeIdentity {
	if l.first == nil {
		identity := ResolveCodeIdentity(l.PackageVersion, sources)
		l.first = &identity
	}
	return *l.first
}

// Refresh forgets the first answer, so the next question reads the sources
// again.
func (l *CodeIdentityLookup) Refresh() { l.first = nil }

// CodeIdentityStep is one question put to a process, with the sources as
// they stand when it is asked. Ask names the Python entry point ("identity"
// or "version_info"); by contract it cannot change the answer.
type CodeIdentityStep struct {
	CodeSources
	Ask     string `json:"ask"`
	Refresh bool   `json:"refresh"`
}

// CodeIdentityReplay is a whole process lifetime of questions.
type CodeIdentityReplay struct {
	PackageVersion string             `json:"version"`
	Steps          []CodeIdentityStep `json:"steps"`
}

// Lines answers every step in order within one process lifetime.
func (r CodeIdentityReplay) Lines() []string {
	lookup := CodeIdentityLookup{PackageVersion: r.PackageVersion}
	lines := make([]string, 0, len(r.Steps))
	for _, step := range r.Steps {
		if step.Refresh {
			lookup.Refresh()
		}
		lines = append(lines, lookup.Answer(step.CodeSources).Line())
	}
	return lines
}
