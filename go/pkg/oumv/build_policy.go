package oumv

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
)

// defaultBuildAllowlist is the side-effect-free baseline every runtime accepts:
// the conformance suite uses `false` to prove a failing build is reported and a
// runtime with no configured tool must still answer honestly. Anything else a
// client asks to run has to be configured (§14.3).
var defaultBuildAllowlist = []string{"true", "false"}

// buildAllowlist collects the configured §14.3 allowlist from every source:
// RuntimeConfig.BuildAllowlist, TOKENSAFE_OUMV_BUILD_ALLOWLIST and the workspace
// policy <workspace>/.tokensafe/oumv.json {"build":{"allowlist":[...]}}.
func (r *Runtime) buildAllowlist() []string {
	seen := make(map[string]bool)
	out := make([]string, 0, len(defaultBuildAllowlist)+len(r.config.BuildAllowlist))
	add := func(command string) {
		command = strings.TrimSpace(command)
		if command == "" || seen[command] {
			return
		}
		seen[command] = true
		out = append(out, command)
	}
	for _, command := range defaultBuildAllowlist {
		add(command)
	}
	for _, command := range r.config.BuildAllowlist {
		add(command)
	}
	// Read at call time: the policy file is edited between runs and the allowlist
	// changes an operator makes must take effect without restarting the server.
	dir := r.config.WorkspaceDir
	if strings.TrimSpace(dir) == "" {
		dir = r.workspaceDir
	}
	if raw, err := os.ReadFile(filepath.Join(dir, ".tokensafe", "oumv.json")); err == nil {
		var policy struct {
			Build struct {
				Allowlist []string `json:"allowlist"`
			} `json:"build"`
		}
		if json.Unmarshal(raw, &policy) == nil {
			for _, command := range policy.Build.Allowlist {
				add(command)
			}
		}
	}
	return out
}

// buildCommandAllowed reports whether a client-supplied command may run.
func (r *Runtime) buildCommandAllowed(command string) bool {
	command = strings.TrimSpace(command)
	for _, allowed := range r.buildAllowlist() {
		if command == allowed {
			return true
		}
	}
	return false
}
