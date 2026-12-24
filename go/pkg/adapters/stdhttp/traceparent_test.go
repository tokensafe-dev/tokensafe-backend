package stdhttp

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
)

func TestServeHTTPCapturesTraceparentAndSanitizesQuery(t *testing.T) {
	cfg := oumv.DefaultDevelopmentRuntimeConfig()
	cfg.Enabled = true
	cfg.Security.AuthenticationRequired = false
	rt := oumv.NewRuntime(oumv.Config{
		Name:         "stdhttp-test",
		Version:      "0.1.0",
		WorkspaceDir: t.TempDir(),
		Runtime:      cfg,
	})
	mux := NewServeMux(rt)
	mux.HandleFunc("GET /api/ping", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	mux.Mount("/__oumv/rpc")

	const tp = "00-2b51171822eefc8e6225d5ee059c0a6b-c9553063c54f501d-01"
	req := httptest.NewRequest(http.MethodGet, "/api/ping?token=SECRET_QP", nil)
	req.Header.Set("traceparent", tp)
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", rec.Code)
	}

	rt.RecordOutboundTrace("GET", "https://example.internal/hook?api_key=OUTBOUND_SECRET#frag", 200, tp)

	// Handshake + observe L4
	call := func(method string, params map[string]any) string {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
		r := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080/__oumv/rpc", strings.NewReader(string(b)))
		r.RemoteAddr = "127.0.0.1:12345"
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, r)
		return w.Body.String()
	}
	hsBody := call("oumv/handshake", map[string]any{"protocolVersion": "1.11.0"})
	var hs struct {
		Result struct {
			SessionID string `json:"sessionId"`
		} `json:"result"`
	}
	_ = json.Unmarshal([]byte(hsBody), &hs)
	l4 := call("oumv/observe", map[string]any{"level": "L4", "sessionId": hs.Result.SessionID})
	if !strings.Contains(l4, tp) {
		t.Fatalf("expected L4 trace to contain traceparent %q, got: %s", tp, l4)
	}
	if strings.Contains(l4, "SECRET_QP") || strings.Contains(l4, "OUTBOUND_SECRET") || strings.Contains(l4, "#frag") {
		t.Fatalf("expected query/fragment secrets to be stripped from L4 traces, got: %s", l4)
	}
}
