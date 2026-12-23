package oumv

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func TestVerifyExpectAndTransportSeparation(t *testing.T) {
	rt := NewRuntime(Config{Name: "test", Version: "1.0.0", WorkspaceDir: t.TempDir(), Runtime: &RuntimeConfig{Enabled: true, Capabilities: CapabilitiesConfig{Observe: true, Understand: true, Verify: true}}})
	mux := http.NewServeMux()
	mux.HandleFunc("/api/order", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]interface{}{"id": 7, "total": -10, "status": "ok"})
	})
	rt.SetHandler(mux)

	res, oerr := rt.Verify(context.Background(), &protocol.VerifyParams{
		Target: "GET /api/order",
		Expect: &protocol.VerifyExpect{
			StatusCode: protocol.IntOrSlice{200},
			Fields:     map[string]interface{}{"id": 7},
			Predicates: []protocol.VerifyExpectPredicate{
				{Path: "total", Op: "gte", Value: 0},
			},
		},
	})
	if oerr != nil {
		t.Fatalf("unexpected rpc error: %v", oerr)
	}
	if res.TransportStatus != "passed" {
		t.Fatalf("expected transportStatus=passed, got %s", res.TransportStatus)
	}
	if res.AssertionStatus != "failed" || res.Status != "failed" {
		t.Fatalf("expected assertionStatus=failed & status=failed, got %s / %s", res.AssertionStatus, res.Status)
	}
	if len(res.AssertionMismatches) != 1 || res.AssertionMismatches[0].Path != "total" {
		t.Fatalf("unexpected mismatches: %+v", res.AssertionMismatches)
	}
}

func TestEphemeralSandboxRefusedAndEnabled(t *testing.T) {
	rt := NewRuntime(Config{Name: "test", Version: "1.0.0", WorkspaceDir: t.TempDir(), Runtime: &RuntimeConfig{Enabled: true, Capabilities: CapabilitiesConfig{Observe: true, Understand: true, Verify: true}}})
	mux := http.NewServeMux()
	mux.HandleFunc("/api/ping", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	rt.SetHandler(mux)

	// Unconfigured ephemeral must refuse cleanly with -32006
	_, oerr := rt.Verify(context.Background(), &protocol.VerifyParams{
		Target:  "GET /api/ping",
		Sandbox: &protocol.VerifySandbox{Mode: "ephemeral"},
	})
	if oerr == nil || oerr.Code != protocol.ErrUnsupportedCapability {
		t.Fatalf("expected -32006 when ephemeral unset, got %+v", oerr)
	}

	called := false
	rt.SetEphemeralSandbox(db.EphemeralFunc(func(ctx context.Context, fn func(ctx context.Context) error) (*db.DryRunReport, error) {
		called = true
		if err := fn(ctx); err != nil {
			return nil, err
		}
		return &db.DryRunReport{RollbackVerified: true}, nil
	}))
	res, oerr := rt.Verify(context.Background(), &protocol.VerifyParams{
		Target:  "GET /api/ping",
		Sandbox: &protocol.VerifySandbox{Mode: "ephemeral"},
	})
	if oerr != nil || !called || res.Status != "passed" {
		t.Fatalf("ephemeral verify failed: oerr=%v called=%v res=%+v", oerr, called, res)
	}
}

func TestConstraintNormalizationAndTableDiffs(t *testing.T) {
	cv1 := db.NormalizeConstraintError(errors.New(`pq: duplicate key value violates unique constraint "users_email_key" (SQLSTATE 23505)`))
	if cv1 == nil || cv1.Kind != "unique" || cv1.Constraint != "users_email_key" || cv1.SQLState != "23505" {
		t.Fatalf("unexpected pg cv: %+v", cv1)
	}
	cv2 := db.NormalizeConstraintError(errors.New(`NOT NULL constraint failed: orders.title`))
	if cv2 == nil || cv2.Kind != "not_null" || cv2.Table != "orders" || cv2.Column != "title" {
		t.Fatalf("unexpected sqlite cv: %+v", cv2)
	}
	cv3 := db.NormalizeConstraintError(errors.New(`ERROR 1452: Cannot add or update a child row: a foreign key constraint fails`))
	if cv3 == nil || cv3.Kind != "foreign_key" {
		t.Fatalf("unexpected mysql cv: %+v", cv3)
	}

	diffs := db.SummarizeTableDiffs([]string{
		`INSERT INTO orders (title, qty) VALUES ('secret', 5)`,
		`UPDATE orders SET qty = 6 WHERE id = 1`,
		`DELETE FROM audit_log WHERE id = 2`,
	})
	if len(diffs) != 2 || diffs[0].Table != "orders" || diffs[0].Inserted != 1 || diffs[0].Updated != 1 || diffs[1].Deleted != 1 {
		t.Fatalf("unexpected table diffs: %+v", diffs)
	}
}

func TestFaultOriginAndSQLiteClone(t *testing.T) {
	if got := ClassifyFaultOrigin("boom", "tokensafe-backend/go/pkg/db/sandbox.go:220"); got != "sandbox" {
		t.Fatalf("expected sandbox, got %s", got)
	}
	if got := ClassifyFaultOrigin("boom", "tokensafe-backend/go/pkg/oumv/runtime.go:50"); got != "oumv_adapter" {
		t.Fatalf("expected oumv_adapter, got %s", got)
	}
	if got := ClassifyFaultOrigin("boom", "myapp/orders/handler.go:12"); got != "application" {
		t.Fatalf("expected application, got %s", got)
	}

	src := filepath.Join(t.TempDir(), "src.db")
	if err := os.WriteFile(src, []byte("sqlite-bytes"), 0o600); err != nil {
		t.Fatal(err)
	}
	dst, cleanup, err := db.CloneSQLiteFile(src)
	if err != nil {
		t.Fatalf("clone failed: %v", err)
	}
	if _, err := os.Stat(dst); err != nil {
		t.Fatalf("cloned file missing: %v", err)
	}
	cleanup()
	if _, err := os.Stat(dst); !os.IsNotExist(err) {
		t.Fatalf("cleanup did not remove cloned file")
	}
}

func TestOutboundTraceRecording(t *testing.T) {
	rt := NewRuntime(Config{Name: "orders", Version: "1.0.0", WorkspaceDir: t.TempDir()})
	rt.RecordTrace("GET", "/api/orders", "/api/orders", "list", 200, 1.5, "")
	rt.RecordOutboundTrace("POST", "http://billing/charge", 201, "00-11111111111111111111111111111111-2222222222222222-01")
	if len(rt.traces) != 1 || len(rt.traces[0].OutboundCalls) != 1 {
		t.Fatalf("expected outbound trace recorded, got %+v", rt.traces)
	}
}
