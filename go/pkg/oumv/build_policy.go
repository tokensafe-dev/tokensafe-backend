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
	if raw, err := os.ReadFile(userBuildPolicyPath()); err == nil {
		addPolicyAllowlist(raw, add)
	}
	// Read at call time when opted in: in-repo .tokensafe/oumv.json is untrusted by default.
	if repoBuildPolicyAllowed() {
		dir := r.config.WorkspaceDir
		if strings.TrimSpace(dir) == "" {
			dir = r.workspaceDir
		}
		if raw, err := os.ReadFile(filepath.Join(dir, ".tokensafe", "oumv.json")); err == nil {
			addPolicyAllowlist(raw, add)
		}
	}
	return out
}

func repoBuildPolicyAllowed() bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv("TOKENSAFE_OUMV_ALLOW_REPO_BUILD"))) {
	case "1", "true", "yes":
		return true
	default:
		return false
	}
}

func userBuildPolicyPath() string {
	if home := strings.TrimSpace(os.Getenv("TOKENSAFE_HOME")); home != "" {
		return filepath.Join(home, "oumv.json")
	}
	if home, err := os.UserHomeDir(); err == nil && home != "" {
		return filepath.Join(home, ".tokensafe", "oumv.json")
	}
	return ""
}

func addPolicyAllowlist(raw []byte, add func(string)) {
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

// projectBuildCommand returns the command THIS project declared, or ok=false.
//
// Policy `commands.build` (string or argv) wins; otherwise a Makefile `build`
// target is the project's own entry point. Nothing declared means an honest
// skip — the runtime never substitutes a tool it prefers.
func (r *Runtime) projectBuildCommand() ([]string, string, bool) {
	dir := strings.TrimSpace(r.config.WorkspaceDir)
	if dir == "" {
		dir = r.workspaceDir
	}
	if raw, err := os.ReadFile(userBuildPolicyPath()); err == nil {
		if argv, ok := readDeclaredBuildArgv(raw); ok {
			return argv, "policy", true
		}
	}
	if repoBuildPolicyAllowed() {
		if raw, err := os.ReadFile(filepath.Join(dir, ".tokensafe", "oumv.json")); err == nil {
			if argv, ok := readDeclaredBuildArgv(raw); ok {
				return argv, "policy", true
			}
		}
	}
	if data, err := os.ReadFile(filepath.Join(dir, "Makefile")); err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if strings.HasPrefix(line, "\t") || strings.HasPrefix(line, "#") {
				continue
			}
			if name, _, found := strings.Cut(line, ":"); found && strings.TrimSpace(name) == "build" {
				return []string{"make", "build"}, "project", true
			}
		}
	}
	return nil, "", false
}

func readDeclaredBuildArgv(raw []byte) ([]string, bool) {
	var policy struct {
		Commands struct {
			Build json.RawMessage `json:"build"`
		} `json:"commands"`
		Build struct {
			Command json.RawMessage `json:"command"`
		} `json:"build"`
	}
	if json.Unmarshal(raw, &policy) == nil {
		declared := policy.Commands.Build
		if len(declared) == 0 {
			declared = policy.Build.Command
		}
		if argv := rawCommandArgv(declared); len(argv) > 0 {
			return argv, true
		}
	}
	return nil, false
}

// rawCommandArgv accepts a JSON string or an array of strings.
func rawCommandArgv(raw json.RawMessage) []string {
	if len(raw) == 0 {
		return nil
	}
	var argv []string
	if json.Unmarshal(raw, &argv) == nil {
		return argv
	}
	var single string
	if json.Unmarshal(raw, &single) == nil {
		return strings.Fields(single)
	}
	return nil
}
