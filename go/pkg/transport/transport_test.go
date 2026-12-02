package transport_test

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

func setupTestDispatcher() *transport.Dispatcher {
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})

	rt := oumv.NewRuntime(oumv.Config{
		Name:    "test-backend",
		Version: "1.0.0",
		Handler: mux,
		Runtime: &oumv.RuntimeConfig{
			Enabled:     true,
			Environment: oumv.EnvDevelopment,
			Capabilities: oumv.CapabilitiesConfig{
				Observe:    true,
				Understand: true,
				Mutate:     true,
				Verify:     true,
			},
		},
	})
	rt.RegisterRoute("GET", "/health", "healthHandler")

	return transport.NewDispatcher(rt)
}

func TestDispatcherHandshake(t *testing.T) {
	d := setupTestDispatcher()

	req := protocol.OumvRequest{
		JSONRPC: "2.0",
		ID:      1,
		Method:  protocol.MethodHandshake,
	}
	reqBytes, _ := json.Marshal(req)

	resp := d.Handle(context.Background(), reqBytes)
	if resp.Error != nil {
		t.Fatalf("unexpected error: %v", resp.Error)
	}

	resultMap, ok := resp.Result.(*protocol.OumvHandshakeResult)
	if !ok {
		t.Fatalf("expected *OumvHandshakeResult, got %T", resp.Result)
	}

	if resultMap.RuntimeInfo.Name != "test-backend" {
		t.Errorf("expected runtime name 'test-backend', got %s", resultMap.RuntimeInfo.Name)
	}
}

func TestDispatcherObserveL0(t *testing.T) {
	d := setupTestDispatcher()

	hsResp := d.Handle(context.Background(), []byte(`{"jsonrpc":"2.0","id":"hs","method":"oumv/handshake"}`))
	if hsResp.Error != nil {
		t.Fatalf("handshake failed: %v", hsResp.Error)
	}
	hs, ok := hsResp.Result.(*protocol.OumvHandshakeResult)
	if !ok {
		t.Fatalf("expected *OumvHandshakeResult, got %T", hsResp.Result)
	}

	req := protocol.OumvRequest{
		JSONRPC: "2.0",
		ID:      "obs-1",
		Method:  protocol.MethodObserve,
		Params:  json.RawMessage(`{"level":"L0","sessionId":"` + hs.SessionID + `"}`),
	}
	reqBytes, _ := json.Marshal(req)

	resp := d.Handle(context.Background(), reqBytes)
	if resp.Error != nil {
		t.Fatalf("unexpected error: %v", resp.Error)
	}

	obsResult, ok := resp.Result.(*protocol.ObserveResult)
	if !ok {
		t.Fatalf("expected *ObserveResult, got %T", resp.Result)
	}

	if obsResult.Level != protocol.LevelL0Pulse {
		t.Errorf("expected level L0, got %s", obsResult.Level)
	}
}

func TestHTTPHandler(t *testing.T) {
	d := setupTestDispatcher()
	h := transport.NewHTTPHandler(d)

	body := []byte(`{"jsonrpc":"2.0","id":42,"method":"oumv/handshake"}`)
	req := httptest.NewRequest(http.MethodPost, "/__oumv/rpc", bytes.NewReader(body))
	req.RemoteAddr = "127.0.0.1:12345"
	req.Header.Set("Content-Type", "application/json")
	req.Host = "localhost:8080" // the DNS-rebinding guard requires a loopback Host
	rec := httptest.NewRecorder()

	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d", rec.Code)
	}

	var resp protocol.OumvResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	if resp.Error != nil {
		t.Fatalf("unexpected error in response: %v", resp.Error)
	}
}

func TestStdioServer(t *testing.T) {
	d := setupTestDispatcher()

	in := bytes.NewBufferString("{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"oumv/handshake\",\"params\":{}}\n")
	out := &bytes.Buffer{}

	server := transport.NewStdioServer(d, in, out)
	if err := server.Serve(context.Background()); err != nil {
		t.Fatalf("unexpected error serving stdio: %v", err)
	}

	var resp protocol.OumvResponse
	if err := json.Unmarshal(out.Bytes(), &resp); err != nil {
		t.Fatalf("failed to parse output: %v", err)
	}

	if resp.Error != nil {
		t.Fatalf("stdio request failed: %v", resp.Error)
	}
}

// TestTokenlessNonLoopbackPeerIsRefused pins the §12 network-peer rule: the Host
// header is spoofable behind a reverse proxy, so without a token the transport
// must refuse a non-loopback TCP peer — and a configured token lifts that limit.
func TestTokenlessNonLoopbackPeerIsRefused(t *testing.T) {
	body := []byte(`{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{}}`)
	post := func(handler http.Handler, remote, host, token string) int {
		req := httptest.NewRequest(http.MethodPost, "/__oumv/rpc", bytes.NewReader(body))
		req.RemoteAddr = remote
		req.Host = host
		req.Header.Set("Content-Type", "application/json")
		if token != "" {
			req.Header.Set("X-OUMV-Session-Token", token)
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		return rec.Code
	}

	open := transport.NewHTTPHandler(setupTestDispatcher(), transport.HTTPOptions{})
	if got := post(open, "203.0.113.9:4444", "127.0.0.1:8080", ""); got != http.StatusForbidden {
		t.Fatalf("tokenless non-loopback peer: status = %d, want 403", got)
	}
	if got := post(open, "127.0.0.1:4444", "127.0.0.1:8080", ""); got != http.StatusOK {
		t.Fatalf("tokenless loopback peer: status = %d, want 200", got)
	}

	// A token authenticates the remote peer; without it the same request is 401.
	authed := transport.NewHTTPHandler(setupTestDispatcher(), transport.HTTPOptions{AuthToken: "secret"})
	if got := post(authed, "203.0.113.9:4444", "127.0.0.1:8080", ""); got != http.StatusUnauthorized {
		t.Fatalf("remote peer without token: status = %d, want 401", got)
	}
	if got := post(authed, "203.0.113.9:4444", "127.0.0.1:8080", "secret"); got != http.StatusOK {
		t.Fatalf("remote peer with token: status = %d, want 200", got)
	}
}
