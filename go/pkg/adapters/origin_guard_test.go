package adapters_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// TestAdaptersRefuseCrossSiteOrigins proves every framework binding (gin, chi,
// net/http) mounts the shared origin guard on all four OUMV doors: JSON-RPC POST,
// the CORS preflight, SSE and the WebSocket upgrade.
func TestAdaptersRefuseCrossSiteOrigins(t *testing.T) {
	for _, adapter := range adapterBuilders() {
		t.Run(adapter.id, func(t *testing.T) {
			server := httptest.NewServer(adapter.build(t, newTestRuntime(t, adapter.id, t.TempDir())))
			defer server.Close()

			do := func(method, path, origin string) *http.Response {
				t.Helper()
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				t.Cleanup(cancel)
				req, _ := http.NewRequestWithContext(ctx, method, server.URL+path,
					strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{}}`))
				req.Header.Set("Content-Type", "application/json")
				if origin != "" {
					req.Header.Set("Origin", origin)
				}
				resp, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatalf("%s %s: %v", method, path, err)
				}
				t.Cleanup(func() { _ = resp.Body.Close() })
				return resp
			}

			for _, c := range []struct{ method, path string }{
				{http.MethodPost, "/__oumv/rpc"},
				{http.MethodOptions, "/__oumv/rpc"},
				{http.MethodGet, "/__oumv/events"},
			} {
				resp := do(c.method, c.path, "https://evil.example")
				if resp.StatusCode != http.StatusForbidden || resp.Header.Get("Access-Control-Allow-Origin") != "" {
					t.Errorf("%s %s foreign origin: status = %d ACAO = %q, want bare 403",
						c.method, c.path, resp.StatusCode, resp.Header.Get("Access-Control-Allow-Origin"))
				}
			}

			resp := do(http.MethodPost, "/__oumv/rpc", "http://localhost:5173")
			if resp.StatusCode != http.StatusOK || resp.Header.Get("Access-Control-Allow-Origin") != "http://localhost:5173" {
				t.Errorf("loopback origin: status = %d ACAO = %q", resp.StatusCode, resp.Header.Get("Access-Control-Allow-Origin"))
			}

			wsURL := "ws" + strings.TrimPrefix(server.URL, "http") + "/__oumv/rpc"
			conn, wsResp, err := websocket.DefaultDialer.Dial(wsURL, http.Header{"Origin": {"https://evil.example"}})
			if err == nil {
				_ = conn.Close()
				t.Fatal("WS foreign origin: upgrade succeeded, want 403")
			}
			if wsResp == nil || wsResp.StatusCode != http.StatusForbidden {
				t.Fatalf("WS foreign origin: response = %v, want 403", wsResp)
			}
			conn, _, err = websocket.DefaultDialer.Dial(wsURL, http.Header{"Origin": {"http://127.0.0.1:3000"}})
			if err != nil {
				t.Fatalf("WS loopback origin: %v", err)
			}
			_ = conn.Close()
		})
	}
}
