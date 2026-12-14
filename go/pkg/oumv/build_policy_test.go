package oumv_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// TestBuildRefusesCommandOutsideAllowlist pins §14.3: `oumv/build` is executable
// code, so a client-supplied command may only run when the host allowlists it.
func TestBuildRefusesCommandOutsideAllowlist(t *testing.T) {
	workspace := t.TempDir()
	cfg := &oumv.RuntimeConfig{
		Enabled:      true,
		Environment:  oumv.EnvDevelopment,
		WorkspaceDir: workspace,
		Capabilities: oumv.CapabilitiesConfig{Observe: true},
	}
	rt := oumv.NewRuntime(oumv.Config{WorkspaceDir: workspace, Runtime: cfg})
	ctx := context.Background()

	_, buildErr := rt.Build(ctx, &protocol.BuildParams{Command: "sh -c echo pwned"})
	if buildErr == nil || buildErr.Code != protocol.ErrSecurityViolation {
		t.Fatalf("expected SECURITY_VIOLATION for an unlisted command, got %+v", buildErr)
	}
	if data, ok := buildErr.Data.(map[string]interface{}); !ok || data["reason"] != "build_command_not_allowed" {
		t.Fatalf("expected reason=build_command_not_allowed, got %+v", buildErr.Data)
	}

	// The side-effect-free baseline still works, so a failing build is reportable.
	result, err := rt.Build(ctx, &protocol.BuildParams{Command: "false"})
	if err != nil {
		t.Fatalf("baseline command refused: %v", err)
	}
	if result.Status != "failed" {
		t.Fatalf("baseline `false` status = %q, want failed", result.Status)
	}

	// Untrusted in-repo .tokensafe/oumv.json must be ignored by default.
	policyDir := filepath.Join(workspace, ".tokensafe")
	if err := os.MkdirAll(policyDir, 0o755); err != nil {
		t.Fatalf("mkdir policy: %v", err)
	}
	if err := os.WriteFile(filepath.Join(policyDir, "oumv.json"),
		[]byte(`{"build":{"allowlist":["go version"]}}`), 0o644); err != nil {
		t.Fatalf("write policy: %v", err)
	}
	_, deniedDefault := rt.Build(ctx, &protocol.BuildParams{Command: "go version"})
	if deniedDefault == nil || deniedDefault.Code != protocol.ErrSecurityViolation {
		t.Fatalf("expected untrusted repo policy to stay ignored without opt-in, got %+v", deniedDefault)
	}

	// Explicit host opt-in admits the workspace policy entry.
	t.Setenv("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", "1")
	result, err = rt.Build(ctx, &protocol.BuildParams{Command: "go version"})
	if err != nil {
		t.Fatalf("allowlisted command refused: %v", err)
	}
	if result.Status != "passed" {
		t.Fatalf("allowlisted `go version` status = %q, want passed", result.Status)
	}

	// The host-owned default is not a client command and needs no allowlist entry.
	cfgDefault := *cfg
	cfgDefault.BuildCommand = "false"
	rtDefault := oumv.NewRuntime(oumv.Config{Runtime: &cfgDefault})
	result, err = rtDefault.Build(ctx, &protocol.BuildParams{})
	if err != nil {
		t.Fatalf("configured default refused: %v", err)
	}
	if result.Status != "failed" {
		t.Fatalf("configured default status = %q, want failed", result.Status)
	}
}

// TestBuildUsesProjectDeclaredCommand pins the §14.3 default: no client command
// and no host option means the command the project declared, never a tool the
// runtime prefers. An empty workspace is an honest skip with a reason.
func TestBuildUsesProjectDeclaredCommand(t *testing.T) {
	t.Setenv("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", "1")
	workspace := t.TempDir()
	policyDir := filepath.Join(workspace, ".tokensafe")
	if err := os.MkdirAll(policyDir, 0o755); err != nil {
		t.Fatalf("mkdir policy: %v", err)
	}
	if err := os.WriteFile(filepath.Join(policyDir, "oumv.json"),
		[]byte(`{"commands":{"build":["true"]}}`), 0o644); err != nil {
		t.Fatalf("write policy: %v", err)
	}
	cfg := &oumv.RuntimeConfig{Enabled: true, Environment: oumv.EnvDevelopment, WorkspaceDir: workspace}
	rt := oumv.NewRuntime(oumv.Config{WorkspaceDir: workspace, Runtime: cfg})

	result, err := rt.Build(context.Background(), &protocol.BuildParams{})
	if err != nil {
		t.Fatalf("declared build refused: %v", err)
	}
	if result.Status != "passed" || result.Command != "true" || result.CommandSource != "policy" {
		t.Fatalf("declared build = %+v, want passed/true/policy", result)
	}

	empty := t.TempDir()
	rtEmpty := oumv.NewRuntime(oumv.Config{
		WorkspaceDir: empty,
		Runtime:      &oumv.RuntimeConfig{Enabled: true, Environment: oumv.EnvDevelopment, WorkspaceDir: empty},
	})
	result, err = rtEmpty.Build(context.Background(), &protocol.BuildParams{})
	if err != nil {
		t.Fatalf("skip path errored: %v", err)
	}
	if result.Status != "skipped" || result.CommandSource != "none" || result.SkipReason == "" {
		t.Fatalf("undeclared build = %+v, want skipped/none with a reason", result)
	}
}
