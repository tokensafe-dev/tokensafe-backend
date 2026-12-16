package oumv

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func TestOccConflictDiffEnrichesVersionMismatch(t *testing.T) {
	ws := t.TempDir()
	target := filepath.Join(ws, "sample.go")
	if err := os.WriteFile(target, []byte("package main\nfunc alpha() int { return 1 }\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	rt := NewRuntime(Config{
		WorkspaceDir: ws,
		Runtime: &RuntimeConfig{
			Enabled:      true,
			Environment:  EnvDevelopment,
			WorkspaceDir: ws,
			Capabilities: CapabilitiesConfig{Observe: true, Understand: true, Mutate: true, Verify: true},
		},
	})
	_, err := rt.applyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "sample.go",
		Mode:            "replace",
		ExpectedVersion: "sha256:0000000000000000000000000000000000000000000000000000000000000000",
		Replacement:     "package main\nfunc alpha() int { return 2 }\n",
	})
	if err == nil {
		t.Fatal("expected OCC conflict")
	}
	data, ok := err.Data.(map[string]interface{})
	if !ok {
		t.Fatalf("expected map data, got %T", err.Data)
	}
	lines, ok := data["changedLines"].([]int)
	if !ok || len(lines) != 1 || lines[0] != 2 {
		t.Fatalf("unexpected changedLines: %#v", data["changedLines"])
	}
	compact, _ := data["compactDiff"].(string)
	if !strings.Contains(compact, "L2:") {
		t.Fatalf("expected L2 in compactDiff, got %q", compact)
	}
}
