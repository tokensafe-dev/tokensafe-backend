package oumv

import (
	"context"
	"strings"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func TestCappedOutputTruncates(t *testing.T) {
	out := &cappedOutput{limit: 16}
	payload := []byte(strings.Repeat("x", 64))
	n, err := out.Write(payload)
	if err != nil || n != len(payload) {
		t.Fatalf("Write = %d, %v; want full accept %d, nil", n, err, len(payload))
	}
	if !out.truncated {
		t.Fatal("truncated not set after overflow")
	}
	if got := out.String(); len(got) != 16 {
		t.Fatalf("capped output len = %d, want 16", len(got))
	}
	// Writes past the cap keep being accepted (the exec pipe goroutine must never block).
	if n, err := out.Write(payload); err != nil || n != len(payload) {
		t.Fatalf("post-cap Write = %d, %v; want full accept, nil", n, err)
	}
}

func TestCappedOutputUnderLimit(t *testing.T) {
	out := &cappedOutput{limit: 1024}
	if _, err := out.Write([]byte("hello")); err != nil {
		t.Fatal(err)
	}
	if out.truncated || out.String() != "hello" {
		t.Fatalf("small write misreported: truncated=%v got=%q", out.truncated, out.String())
	}
}

// TestBuildCapsHugeOutput pins the audit fix end-to-end: a host-configured build
// that floods stdout must be captured through the capped buffer and reported
// truncated instead of buffering the whole stream in memory.
func TestBuildCapsHugeOutput(t *testing.T) {
	workspace := t.TempDir()
	cfg := &RuntimeConfig{
		Enabled:        true,
		Environment:    EnvDevelopment,
		WorkspaceDir:   workspace,
		Capabilities:   CapabilitiesConfig{Observe: true},
		BuildAllowlist: []string{"seq 1 3000000"},
	}
	rt := NewRuntime(Config{WorkspaceDir: workspace, Runtime: cfg})
	ctx := context.Background()

	result, err := rt.Build(ctx, &protocol.BuildParams{Command: "seq 1 3000000", TimeoutMs: 30000})
	if err != nil {
		t.Fatalf("build: %v", err)
	}
	if result.Status != "passed" {
		t.Fatalf("status = %q, want passed", result.Status)
	}
	if !result.Truncated {
		t.Fatal("a >4MiB build output must be reported truncated")
	}
	if len(result.Diagnostics) == 0 {
		t.Fatal("expected diagnostics from the captured prefix")
	}
	for _, d := range result.Diagnostics {
		if len(d.Message) > 500 {
			t.Fatalf("diagnostic message not bounded: %d bytes", len(d.Message))
		}
	}
}
