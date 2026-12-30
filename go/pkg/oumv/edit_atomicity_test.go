package oumv

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// Two writers that base their edit on the same version must not both succeed:
// before editMu, the check-then-write pair raced and one update silently
// disappeared.
func TestConcurrentEditsWithOneVersionDoNotLoseAnUpdate(t *testing.T) {
	dir := t.TempDir()
	original := []byte("package target\n\nvar Value = 1\n")
	target := filepath.Join(dir, "target.go")
	if err := os.WriteFile(target, original, 0644); err != nil {
		t.Fatal(err)
	}

	rt := newTestRuntime(t, nil)
	rt.workspaceDir = dir

	params := &protocol.ApplyEditParams{
		Path:            "target.go",
		Replacement:     "package target\n\nvar Value = 2\n",
		ExpectedVersion: hashVersion(original),
	}

	var wg sync.WaitGroup
	errs := make(chan *protocol.OumvError, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := rt.ApplyEdit(context.Background(), params)
			errs <- err
		}()
	}
	wg.Wait()
	close(errs)

	conflicts := 0
	for err := range errs {
		if err != nil {
			conflicts++
			if err.Code != protocol.ErrConflictDetected {
				t.Fatalf("unexpected error: %+v", err)
			}
		}
	}
	if conflicts != 1 {
		t.Fatalf("got %d conflicts, want exactly 1", conflicts)
	}

	after, err := os.ReadFile(target)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != "package target\n\nvar Value = 2\n" {
		t.Fatalf("unexpected final bytes: %q", after)
	}
}

func TestApplyEditBatchRejectsSymlinkAliasDuplicate(t *testing.T) {
	dir := t.TempDir()
	original := []byte("package target\n\nvar Value = 1\n")
	realPath := filepath.Join(dir, "a.go")
	if err := os.WriteFile(realPath, original, 0644); err != nil {
		t.Fatal(err)
	}
	linkPath := filepath.Join(dir, "link_to_a.go")
	if err := os.Symlink(realPath, linkPath); err != nil {
		t.Fatalf("symlink failed: %v", err)
	}

	rt := newTestRuntime(t, nil)
	rt.workspaceDir = dir
	ver := hashVersion(original)
	_, err := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Edits: []protocol.ApplyEditBatchItem{
			{Path: "a.go", Mode: "replace", ExpectedVersion: ver, Replacement: "package target\n\nvar Value = 2\n"},
			{Path: "link_to_a.go", Mode: "replace", ExpectedVersion: ver, Replacement: "package target\n\nvar Value = 3\n"},
		},
	})
	if err == nil {
		t.Fatalf("expected duplicate_path error for symlink alias in batch")
	}
	if err.Code != protocol.ErrValidationFailed {
		t.Fatalf("expected ErrValidationFailed, got %+v", err)
	}
	data, _ := err.Data.(map[string]interface{})
	if data["reason"] != "duplicate_path" {
		t.Fatalf("expected data.reason=duplicate_path, got %+v", err.Data)
	}
}

func TestApplyEditConcurrentIdempotencyKey(t *testing.T) {
	dir := t.TempDir()
	original := []byte("package target\n\nvar Value = 1\n")
	if err := os.WriteFile(filepath.Join(dir, "idem.go"), original, 0644); err != nil {
		t.Fatal(err)
	}
	rt := newTestRuntime(t, nil)
	rt.workspaceDir = dir
	ver := hashVersion(original)

	// (a) Same key + same params -> both succeed with identical APPLIED result.
	var wg sync.WaitGroup
	results := make([]*protocol.ApplyEditResult, 2)
	errs := make([]*protocol.OumvError, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			results[idx], errs[idx] = rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
				SessionID:       "s1",
				IdempotencyKey:  "k-same",
				Path:            "idem.go",
				Mode:            "replace",
				ExpectedVersion: ver,
				Replacement:     "package target\n\nvar Value = 2\n",
			})
		}(i)
	}
	wg.Wait()
	if errs[0] != nil || errs[1] != nil {
		t.Fatalf("expected both identical retries to succeed, got errs=%+v", errs)
	}
	if results[0].NewVersion != results[1].NewVersion {
		t.Fatalf("expected identical replay versions, got %s vs %s", results[0].NewVersion, results[1].NewVersion)
	}

	// (b) Same key + different params -> exactly one succeeds and one gets idempotency_key_reused.
	ver2 := results[0].NewVersion
	okCount, reusedCount := 0, 0
	var mu sync.Mutex
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			val := "3"
			if idx == 1 {
				val = "4"
			}
			_, err := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
				SessionID:       "s1",
				IdempotencyKey:  "k-diff",
				Path:            "idem.go",
				Mode:            "replace",
				ExpectedVersion: ver2,
				Replacement:     "package target\n\nvar Value = " + val + "\n",
			})
			mu.Lock()
			defer mu.Unlock()
			if err == nil {
				okCount++
			} else if data, _ := err.Data.(map[string]interface{}); data["reason"] == "idempotency_key_reused" {
				reusedCount++
			} else {
				t.Errorf("unexpected error: %+v", err)
			}
		}(i)
	}
	wg.Wait()
	if okCount != 1 || reusedCount != 1 {
		t.Fatalf("expected 1 success and 1 idempotency_key_reused, got ok=%d reused=%d", okCount, reusedCount)
	}
}
