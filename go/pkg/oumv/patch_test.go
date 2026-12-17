package oumv_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func versionOf(b []byte) string {
	sum := sha256.Sum256(b)
	return "sha256:" + hex.EncodeToString(sum[:])
}

func newWorkspaceRuntime(t *testing.T) (*oumv.Runtime, string) {
	t.Helper()
	dir := t.TempDir()
	rt := oumv.NewRuntime(oumv.Config{
		Name:         "patch-rt",
		Version:      "test",
		WorkspaceDir: dir,
		Runtime: &oumv.RuntimeConfig{
			Enabled:      true,
			Environment:  oumv.EnvDevelopment,
			WorkspaceDir: dir,
			Capabilities: oumv.CapabilitiesConfig{
				Observe: true, Understand: true, Mutate: true, Verify: true,
			},
		},
	})
	return rt, dir
}

func writeFile(t *testing.T, dir, name, content string) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(content), 0644); err != nil {
		t.Fatalf("write %s: %v", name, err)
	}
	return path
}

func readFile(t *testing.T, dir, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		t.Fatalf("read %s: %v", name, err)
	}
	return string(b)
}

func TestIdempotencyKeyReplaysOnlyTheSameParams(t *testing.T) {
	rt, _ := newWorkspaceRuntime(t)
	first, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path: "idem.txt", Mode: "create", Replacement: "one\n",
		SessionID: "sess-idem", IdempotencyKey: "key-1",
	})
	if omErr != nil {
		t.Fatalf("first apply: %v", omErr)
	}
	if first.Status != "APPLIED" {
		t.Fatalf("first status = %q", first.Status)
	}

	// A retry may carry a new requestId; the params are otherwise identical.
	replay, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path: "idem.txt", Mode: "create", Replacement: "one\n",
		SessionID: "sess-idem", IdempotencyKey: "key-1", RequestID: "retry-request-id",
	})
	if omErr != nil {
		t.Fatalf("replay: %v", omErr)
	}
	if replay.Status != first.Status || replay.NewVersion != first.NewVersion || !replay.Created {
		t.Fatalf("replay = %+v, want the cached first result", replay)
	}

	// The same key with different params must not replay: -32001, key_reused.
	_, conflict := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path: "idem.txt", Mode: "create", Replacement: "two\n",
		SessionID: "sess-idem", IdempotencyKey: "key-1",
	})
	if conflict == nil || conflict.Code != protocol.ErrConflictDetected {
		t.Fatalf("conflict = %+v, want -32001", conflict)
	}
	data, _ := conflict.Data.(map[string]interface{})
	if data["reason"] != "idempotency_key_reused" {
		t.Fatalf("data.reason = %v, want idempotency_key_reused", data["reason"])
	}
}

func TestApplyPatchUniqueHunkApplies(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nfunc Value() int {\n\treturn 1\n}\n"
	writeFile(t, dir, "app.go", before)

	res, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(before)),
		Hunks:           []protocol.PatchHunk{{Target: "return 1", Replacement: "return 2"}},
	})
	if omErr != nil {
		t.Fatalf("patch failed: %v", omErr)
	}
	after := readFile(t, dir, "app.go")
	if !strings.Contains(after, "return 2") {
		t.Fatalf("replacement not applied: %q", after)
	}
	if res.HunksApplied != 1 {
		t.Fatalf("hunksApplied = %d, want 1", res.HunksApplied)
	}
	if res.NewVersion != versionOf([]byte(after)) {
		t.Fatalf("newVersion does not match the bytes on disk")
	}
}

func TestApplyPatchIsAtomicAcrossHunks(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nvar A = 1\n"
	writeFile(t, dir, "app.go", before)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(before)),
		Hunks: []protocol.PatchHunk{
			{Target: "var A = 1", Replacement: "var A = 2"},
			{Target: "does-not-exist", Replacement: "x"},
		},
	})
	if omErr == nil || omErr.Code != protocol.ErrResourceNotFound {
		t.Fatalf("want -32009 for the missing hunk, got %v", omErr)
	}
	if got := readFile(t, dir, "app.go"); got != before {
		t.Fatalf("a failed hunk must leave the file untouched, got %q", got)
	}
}

func TestApplyPatchHunksSeeEarlierHunks(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nvar A = 1\n"
	writeFile(t, dir, "app.go", before)

	res, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(before)),
		Hunks: []protocol.PatchHunk{
			{Target: "var A = 1", Replacement: "var A = 2"},
			{Target: "var A = 2", Replacement: "var A = 3"},
		},
	})
	if omErr != nil {
		t.Fatalf("patch failed: %v", omErr)
	}
	if got := readFile(t, dir, "app.go"); !strings.Contains(got, "var A = 3") {
		t.Fatalf("second hunk must match the text the first one produced, got %q", got)
	}
	if res.HunksApplied != 2 {
		t.Fatalf("hunksApplied = %d, want 2", res.HunksApplied)
	}
}

func TestApplyPatchAmbiguousTargetNamesLines(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nvar A = \"same\"\nvar B = \"same\"\n"
	writeFile(t, dir, "app.go", before)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(before)),
		Hunks:           []protocol.PatchHunk{{Target: "\"same\"", Replacement: "\"other\""}},
	})
	if omErr == nil || omErr.Code != protocol.ErrValidationFailed {
		t.Fatalf("want -32011 for an ambiguous hunk, got %v", omErr)
	}
	data, ok := omErr.Data.(map[string]interface{})
	if !ok || data["reason"] != "target_not_unique" {
		t.Fatalf("want reason=target_not_unique, got %#v", omErr.Data)
	}
	lines, ok := data["lines"].([]int)
	if !ok || len(lines) != 2 || lines[0] != 3 || lines[1] != 4 {
		t.Fatalf("want occurrence lines [3 4], got %#v", data["lines"])
	}
}

func TestApplyPatchAmbiguousTargetOffersScopedRetry(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nvar A = \"same\"\nvar B = \"same\"\nvar C = \"same\"\n"
	writeFile(t, dir, "app.go", before)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(before)),
		Hunks: []protocol.PatchHunk{{
			Target:      "\"same\"",
			Replacement: "\"other\"",
			StartLine:   3,
			EndLine:     5,
		}},
	})
	if omErr == nil || omErr.Code != protocol.ErrValidationFailed {
		t.Fatalf("want -32011 for an ambiguous hunk, got %v", omErr)
	}
	data := omErr.Data.(map[string]interface{})
	occurrences, ok := data["occurrences"].([]oumv.Occurrence)
	if !ok || len(occurrences) != 3 {
		t.Fatalf("want three occurrences, got %#v", data["occurrences"])
	}
	// Line numbers are absolute even when the hunk searched a window starting at 3.
	if occurrences[0].Line != 3 || occurrences[1].Line != 4 || occurrences[2].Line != 5 {
		t.Fatalf("want absolute lines 3,4,5, got %#v", occurrences)
	}
	if !strings.Contains(occurrences[0].Text, "var A") {
		t.Fatalf("occurrence text must quote the line, got %q", occurrences[0].Text)
	}
	suggested, ok := data["suggestedHunks"].([]map[string]interface{})
	if !ok || len(suggested) != 3 {
		t.Fatalf("want three suggested hunks, got %#v", data["suggestedHunks"])
	}
	if suggested[1]["startLine"].(int) != 1 || suggested[1]["endLine"].(int) != 6 {
		t.Fatalf("suggested scope for line 4 = %#v", suggested[1])
	}
	if suggested[1]["target"] != "\"same\"" {
		t.Fatalf("suggested hunk must keep the target, got %#v", suggested[1])
	}
}

func TestApplyPatchRejectsStaleVersion(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	before := "package main\n\nvar A = 1\n"
	writeFile(t, dir, "app.go", before)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: "sha256:" + strings.Repeat("0", 64),
		Hunks:           []protocol.PatchHunk{{Target: "var A = 1", Replacement: "var A = 2"}},
	})
	if omErr == nil || omErr.Code != protocol.ErrConflictDetected {
		t.Fatalf("want -32001 for a stale version, got %v", omErr)
	}
}

func TestGetSourceWindowKeepsWholeFileVersion(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nvar A = 1\nvar B = 2\nvar C = 3\n"
	writeFile(t, dir, "app.go", content)

	res, omErr := rt.GetSource(context.Background(), &protocol.GetSourceParams{
		Path: "app.go", StartLine: 3, EndLine: 4,
	})
	if omErr != nil {
		t.Fatalf("getSource failed: %v", omErr)
	}
	if res.Source != "var A = 1\nvar B = 2" {
		t.Fatalf("unexpected window %q", res.Source)
	}
	if res.StartLine != 3 || res.EndLine != 4 {
		t.Fatalf("window = %d-%d, want 3-4", res.StartLine, res.EndLine)
	}
	if res.Version != versionOf([]byte(content)) {
		t.Fatalf("version must hash the whole file, got %s", res.Version)
	}
}

func TestGetSourceIfVersionReturnsNothing(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nvar A = 1\n"
	writeFile(t, dir, "app.go", content)

	res, omErr := rt.GetSource(context.Background(), &protocol.GetSourceParams{
		Path: "app.go", IfVersion: versionOf([]byte(content)),
	})
	if omErr != nil {
		t.Fatalf("getSource failed: %v", omErr)
	}
	if !res.Unchanged || res.Source != "" {
		t.Fatalf("want unchanged with no source, got unchanged=%v source=%q", res.Unchanged, res.Source)
	}
}

func TestGetSourceUnknownSymbolIsNotFound(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	writeFile(t, dir, "app.go", "package main\n\nfunc Real() {}\n")

	_, omErr := rt.GetSource(context.Background(), &protocol.GetSourceParams{
		Path: "app.go", Symbol: "Missing",
	})
	if omErr == nil || omErr.Code != protocol.ErrResourceNotFound {
		t.Fatalf("want -32009 for an unknown symbol, got %v", omErr)
	}
}

func TestHandshakeRejectsUnknownProtocolVersion(t *testing.T) {
	rt, _ := newWorkspaceRuntime(t)

	if _, omErr := rt.Handshake(context.Background(), &protocol.OumvHandshakeParams{ProtocolVersion: "9.9.9"}); omErr == nil || omErr.Code != protocol.ErrUnsupportedCapability {
		t.Fatalf("want -32006 for MAJOR 9, got %v", omErr)
	}
	if _, omErr := rt.Handshake(context.Background(), &protocol.OumvHandshakeParams{ProtocolVersion: "1.1.0"}); omErr != nil {
		t.Fatalf("an earlier MINOR must be accepted, got %v", omErr)
	}
	if _, omErr := rt.Handshake(context.Background(), &protocol.OumvHandshakeParams{ProtocolVersion: "1.2.0"}); omErr != nil {
		t.Fatalf("wire 1.2 clients must stay supported, got %v", omErr)
	}
}

func TestVerifyWithoutHandlerIsUnavailable(t *testing.T) {
	rt, _ := newWorkspaceRuntime(t)

	_, omErr := rt.Verify(context.Background(), &protocol.VerifyParams{Target: "GET /x"})
	if omErr == nil || omErr.Code != protocol.ErrRuntimeUnavailable {
		t.Fatalf("want -32008 without a handler, got %v", omErr)
	}
}

func TestApplyPatchMissingTargetReturnsNearestLines(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nfunc Value() int {\n\treturn 1 // expected\n}\n"
	writeFile(t, dir, "app.go", content)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(content)),
		Hunks:           []protocol.PatchHunk{{Target: "\treturn 2 // wanted", Replacement: "\treturn 3"}},
	})
	if omErr == nil || omErr.Code != protocol.ErrResourceNotFound {
		t.Fatalf("want -32009 for an absent target, got %v", omErr)
	}
	data, ok := omErr.Data.(map[string]interface{})
	if !ok || data["reason"] != "target_not_found" {
		t.Fatalf("want reason target_not_found, got %#v", omErr.Data)
	}
	nearest, _ := data["nearest"].([]oumv.Occurrence)
	if len(nearest) == 0 || nearest[0].Line != 4 {
		t.Fatalf("want the return line as the nearest match, got %#v", data["nearest"])
	}
	window, _ := data["suggestedWindow"].(map[string]interface{})
	if window == nil {
		t.Fatalf("want a suggestedWindow, got %#v", data)
	}
	if start, _ := window["startLine"].(int); start > 4 {
		t.Fatalf("window must start at or before line 4, got %#v", window)
	}
	if end, _ := window["endLine"].(int); end < 4 {
		t.Fatalf("window must end at or after line 4, got %#v", window)
	}
}

func TestApplyPatchWindowMissRelocatesAUniqueTarget(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nfunc Value() int {\n\treturn 1\n}\n"
	writeFile(t, dir, "app.go", content)

	res, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(content)),
		Hunks: []protocol.PatchHunk{{
			Target: "\treturn 1", Replacement: "\treturn 2", StartLine: 1, EndLine: 2,
		}},
	})
	if omErr != nil {
		t.Fatalf("a unique target outside the window must apply, got %v", omErr)
	}
	if !strings.Contains(readFile(t, dir, "app.go"), "\treturn 2") {
		t.Fatalf("the edit must land at the real occurrence: %q", readFile(t, dir, "app.go"))
	}
	if len(res.Relocated) != 1 || res.Relocated[0].ActualLine != 4 {
		t.Fatalf("want the move reported at line 4, got %#v", res.Relocated)
	}
	if res.Relocated[0].DeclaredStart != 1 || res.Relocated[0].DeclaredEnd != 2 {
		t.Fatalf("want the declared window recorded, got %#v", res.Relocated[0])
	}
}

func TestApplyPatchWindowMissNamesWhereAnAmbiguousTargetIs(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nfunc A() int {\n\treturn 1\n}\nfunc B() int {\n\treturn 1\n}\n"
	writeFile(t, dir, "app.go", content)

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(content)),
		Hunks: []protocol.PatchHunk{{
			Target: "\treturn 1", Replacement: "\treturn 2", StartLine: 1, EndLine: 2,
		}},
	})
	if omErr == nil || omErr.Code != protocol.ErrResourceNotFound {
		t.Fatalf("two occurrences outside the window must stay -32009, got %v", omErr)
	}
	data, _ := omErr.Data.(map[string]interface{})
	occurrences, _ := data["occurrences"].([]oumv.Occurrence)
	if len(occurrences) != 2 || occurrences[0].Line != 4 || occurrences[1].Line != 7 {
		t.Fatalf("want the real locations (lines 4 and 7) named, got %#v", data["occurrences"])
	}
}

func TestApplyEditInlineVerifyNeverRollsTheEditBack(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nfunc Value() int {\n\treturn 1\n}\n"
	writeFile(t, dir, "app.go", content)

	res, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(content)),
		Hunks:           []protocol.PatchHunk{{Target: "\treturn 1", Replacement: "\treturn 2"}},
		Verify:          &protocol.VerifyParams{Target: "GET /health"},
	})
	if omErr != nil {
		t.Fatalf("an unverifiable edit must still apply, got %v", omErr)
	}
	if res.Status != "APPLIED" || res.NewVersion == "" {
		t.Fatalf("want an applied edit, got %+v", res)
	}
	if res.VerifyError == nil || res.VerifyError.Code != protocol.ErrRuntimeUnavailable {
		t.Fatalf("want the verify dispatch error beside the edit, got %+v", res.VerifyError)
	}
	if readFile(t, dir, "app.go") == content {
		t.Fatalf("the edit must stay applied after a verify dispatch error")
	}
}

func TestApplyEditInlineVerifyReturnsTheVerdict(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	content := "package main\n\nfunc Value() int {\n\treturn 1\n}\n"
	writeFile(t, dir, "app.go", content)
	rt.SetHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	res, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Path:            "app.go",
		Mode:            "patch",
		ExpectedVersion: versionOf([]byte(content)),
		Hunks:           []protocol.PatchHunk{{Target: "\treturn 1", Replacement: "\treturn 2"}},
		Verify:          &protocol.VerifyParams{Target: "POST /api/items", Payload: map[string]interface{}{"title": "x"}},
	})
	if omErr != nil {
		t.Fatalf("applyEdit with verify: %v", omErr)
	}
	if res.Verify == nil || !res.Verify.Success || res.Verify.StatusCode != http.StatusCreated {
		t.Fatalf("want the 201 verdict beside the edit, got %+v", res.Verify)
	}
	if res.VerifyError != nil {
		t.Fatalf("no verify error expected, got %+v", res.VerifyError)
	}
}

func TestApplyEditBatchRefusesInlineVerify(t *testing.T) {
	rt, dir := newWorkspaceRuntime(t)
	writeFile(t, dir, "a.go", "package cert\n\nfunc A() int { return 1 }\n")
	writeFile(t, dir, "b.go", "package cert\n\nfunc B() int { return 1 }\n")

	_, omErr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
		Edits: []protocol.ApplyEditBatchItem{
			{Path: "a.go", Mode: "patch", ExpectedVersion: versionOf([]byte("package cert\n\nfunc A() int { return 1 }\n")),
				Hunks: []protocol.PatchHunk{{Target: "return 1", Replacement: "return 2", StartLine: 3}}},
		},
		Verify: &protocol.VerifyParams{Target: "GET /health"},
	})
	if omErr == nil || omErr.Code != protocol.ErrValidationFailed {
		t.Fatalf("want -32011 for verify on a batch, got %v", omErr)
	}
	data, _ := omErr.Data.(map[string]interface{})
	if data["reason"] != "verify_not_batchable" {
		t.Fatalf("want reason verify_not_batchable, got %#v", omErr.Data)
	}
	if readFile(t, dir, "a.go") != "package cert\n\nfunc A() int { return 1 }\n" {
		t.Fatalf("a refused batch must not write anything")
	}
}

func TestHandshakeAdvertisesInlineVerify(t *testing.T) {
	rt, _ := newWorkspaceRuntime(t)
	res, omErr := rt.Handshake(context.Background(), &protocol.OumvHandshakeParams{ProtocolVersion: "1.7.0"})
	if omErr != nil {
		t.Fatalf("a 1.7.0 client must be accepted: %v", omErr)
	}
	if res.ProtocolVersion != protocol.CurrentProtocolVersion {
		t.Fatalf("want %s, got %s", protocol.CurrentProtocolVersion, res.ProtocolVersion)
	}
	if !res.Capabilities.Mutate.InlineVerify {
		t.Fatalf("want mutate.inlineVerify advertised, got %+v", res.Capabilities.Mutate)
	}
}
