package oumv

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func TestSandboxRoundTripperModes(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Seen-Session", r.Header.Get("X-OUMV-Sandbox-Session"))
		w.Header().Set("X-Seen-Trace", r.Header.Get("traceparent"))
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer upstream.Close()

	client := &http.Client{Transport: NewSandboxRoundTripper(http.DefaultTransport)}

	// 1. fail_closed blocks external hosts
	ctx, g := WithSideEffectGuard(context.Background(), &protocol.SideEffectPolicy{Mode: "fail_closed"}, "sess-1", "00-aa-bb-01")
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, "https://payments.example.com/charge", nil)
	if _, err := client.Do(req); !errors.Is(err, ErrSideEffectBlocked) {
		t.Fatalf("expected ErrSideEffectBlocked, got %v", err)
	}
	if !g.Blocked() || len(g.Records()) != 1 || g.Records()[0].Action != "blocked" {
		t.Fatalf("unexpected records: %+v", g.Records())
	}

	// 2. record_stub returns synthetic 200 without hitting network
	ctx2, g2 := WithSideEffectGuard(context.Background(), &protocol.SideEffectPolicy{Mode: "record_stub"}, "sess-2", "")
	req2, _ := http.NewRequestWithContext(ctx2, http.MethodPost, "https://email.example.com/send", nil)
	resp2, err := client.Do(req2)
	if err != nil {
		t.Fatalf("stub failed: %v", err)
	}
	body2, _ := io.ReadAll(resp2.Body)
	_ = resp2.Body.Close()
	if resp2.StatusCode != 200 || string(body2) != `{"oumv_stub":true}` {
		t.Fatalf("unexpected stub response: %d %s", resp2.StatusCode, string(body2))
	}
	if recs := g2.Records(); len(recs) != 1 || recs[0].Action != "stubbed" {
		t.Fatalf("unexpected stub records: %+v", recs)
	}

	// 3. loopback host propagates X-OUMV-Sandbox-Session and traceparent
	ctx3, g3 := WithSideEffectGuard(context.Background(), &protocol.SideEffectPolicy{Mode: "fail_closed"}, "sess-3", "00-1122-3344-01")
	req3, _ := http.NewRequestWithContext(ctx3, http.MethodGet, upstream.URL+"/ping", nil)
	resp3, err := client.Do(req3)
	if err != nil {
		t.Fatalf("loopback call failed: %v", err)
	}
	_ = resp3.Body.Close()
	if resp3.Header.Get("X-Seen-Session") != "sess-3" || resp3.Header.Get("X-Seen-Trace") != "00-1122-3344-01" {
		t.Fatalf("missing propagated headers: session=%q trace=%q", resp3.Header.Get("X-Seen-Session"), resp3.Header.Get("X-Seen-Trace"))
	}
	if recs := g3.Records(); len(recs) != 1 || recs[0].Action != "allowed" {
		t.Fatalf("unexpected allowed records: %+v", recs)
	}

	// 4. Broker publish guard
	ctx4, g4 := WithSideEffectGuard(context.Background(), &protocol.SideEffectPolicy{Mode: "fail_closed"}, "sess-4", "")
	if err := GuardBrokerPublish(ctx4, "kafka", "order.created"); !errors.Is(err, ErrSideEffectBlocked) {
		t.Fatalf("expected broker block, got %v", err)
	}
	if recs := g4.Records(); len(recs) != 1 || recs[0].Kind != "broker" || recs[0].Action != "blocked" {
		t.Fatalf("unexpected broker records: %+v", recs)
	}
}
