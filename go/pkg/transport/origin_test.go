package transport_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

const handshakeBody = `{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{}}`

func newRPCHandler(opts transport.HTTPOptions) http.Handler {
	rt := oumv.NewRuntime(oumv.Config{Name: "origin", Runtime: oumv.DefaultDevelopmentRuntimeConfig()})
	return transport.NewHTTPHandler(transport.NewDispatcher(rt), opts)
}

func rpcRequest(method, host, origin string) *http.Request {
	req := httptest.NewRequest(method, "/__oumv/rpc", strings.NewReader(handshakeBody))
	// Tokenless requests are loopback-only: the network peer, not Host, decides.
	req.RemoteAddr = "127.0.0.1:12345"
	req.Header.Set("Content-Type", "application/json")
	req.Host = host
	if origin != "" {
		req.Header.Set("Origin", origin)
	}
	return req
}

func serve(h http.Handler, req *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestHTTPRefusesForeignOriginOnPostAndPreflight(t *testing.T) {
	h := newRPCHandler(transport.HTTPOptions{})
	for _, method := range []string{http.MethodPost, http.MethodOptions} {
		for _, origin := range []string{"https://evil.example", "null", "http://localhost.evil.example", "file://", "http://127.0.0.1.evil.example:3000"} {
			rec := serve(h, rpcRequest(method, "127.0.0.1:8080", origin))
			if rec.Code != http.StatusForbidden {
				t.Errorf("%s Origin %q: status = %d, want 403", method, origin, rec.Code)
			}
			if got := rec.Header().Get("Access-Control-Allow-Origin"); got != "" {
				t.Errorf("%s Origin %q: refusal leaked ACAO %q", method, origin, got)
			}
		}
	}
}

func TestHTTPAcceptsAndReflectsLoopbackOrigins(t *testing.T) {
	h := newRPCHandler(transport.HTTPOptions{})
	for _, origin := range []string{"http://localhost:5173", "https://app.localhost", "http://127.0.0.1:3000", "http://127.9.8.7", "http://[::1]:8080"} {
		for _, method := range []string{http.MethodPost, http.MethodOptions} {
			rec := serve(h, rpcRequest(method, "localhost:8080", origin))
			want := http.StatusOK
			if method == http.MethodOptions {
				want = http.StatusNoContent
			}
			if rec.Code != want {
				t.Errorf("%s Origin %q: status = %d, want %d (%s)", method, origin, rec.Code, want, rec.Body.String())
			}
			if got := rec.Header().Get("Access-Control-Allow-Origin"); got != origin {
				t.Errorf("%s Origin %q: ACAO = %q, want the origin reflected", method, origin, got)
			}
			if !strings.Contains(strings.Join(rec.Header().Values("Vary"), ","), "Origin") {
				t.Errorf("%s Origin %q: missing Vary: Origin", method, origin)
			}
		}
	}
}

func TestHTTPWithoutOriginIsAcceptedAndNeverWildcard(t *testing.T) {
	rec := serve(newRPCHandler(transport.HTTPOptions{}), rpcRequest(http.MethodPost, "127.0.0.1:8080", ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if got := rec.Header().Get("Access-Control-Allow-Origin"); got != "" {
		t.Fatalf("no-Origin request got ACAO %q, want none (never *)", got)
	}
}

func TestHTTPAllowlistedOriginIsAccepted(t *testing.T) {
	h := newRPCHandler(transport.HTTPOptions{AllowedOrigins: []string{"https://ide.example.com"}})
	rec := serve(h, rpcRequest(http.MethodPost, "127.0.0.1:8080", "https://ide.example.com"))
	if rec.Code != http.StatusOK || rec.Header().Get("Access-Control-Allow-Origin") != "https://ide.example.com" {
		t.Fatalf("allowlisted origin: status = %d, ACAO = %q", rec.Code, rec.Header().Get("Access-Control-Allow-Origin"))
	}
	if rec := serve(h, rpcRequest(http.MethodPost, "127.0.0.1:8080", "https://other.example.com")); rec.Code != http.StatusForbidden {
		t.Fatalf("unlisted origin: status = %d, want 403", rec.Code)
	}
	// Wildcard `*` allowlists must never bypass origin or host checks.
	wild := newRPCHandler(transport.HTTPOptions{AllowedOrigins: []string{"*"}, AllowedHosts: []string{"*"}})
	if rec := serve(wild, rpcRequest(http.MethodPost, "127.0.0.1:8080", "https://any.example")); rec.Code != http.StatusForbidden {
		t.Fatalf("wildcard * origin: status = %d, want 403", rec.Code)
	}
	if rec := serve(wild, rpcRequest(http.MethodPost, "evil.example", "")); rec.Code != http.StatusForbidden {
		t.Fatalf("wildcard * host: status = %d, want 403", rec.Code)
	}
}

func TestHTTPHostGuardBlocksDNSRebinding(t *testing.T) {
	open := newRPCHandler(transport.HTTPOptions{})
	for _, host := range []string{"evil.example", "evil.example:8080", ""} {
		if rec := serve(open, rpcRequest(http.MethodPost, host, "")); rec.Code != http.StatusForbidden {
			t.Errorf("Host %q without token: status = %d, want 403", host, rec.Code)
		}
	}
	for _, host := range []string{"localhost", "LOCALHOST:1", "api.localhost:3000", "127.0.0.2:80", "[::1]:8080"} {
		if rec := serve(open, rpcRequest(http.MethodPost, host, "")); rec.Code != http.StatusOK {
			t.Errorf("loopback Host %q: status = %d, want 200", host, rec.Code)
		}
	}

	listed := newRPCHandler(transport.HTTPOptions{AllowedHosts: []string{"devbox.lan"}})
	if rec := serve(listed, rpcRequest(http.MethodPost, "devbox.lan:8080", "")); rec.Code != http.StatusOK {
		t.Errorf("allowed host: status = %d, want 200", rec.Code)
	}

	tokened := newRPCHandler(transport.HTTPOptions{AuthToken: "secret-token"})
	req := rpcRequest(http.MethodPost, "evil.example", "")
	req.Header.Set("Authorization", "Bearer secret-token")
	if rec := serve(tokened, req); rec.Code != http.StatusOK {
		t.Errorf("Host evil.example with a token: status = %d, want 200 (%s)", rec.Code, rec.Body.String())
	}
	if rec := serve(tokened, rpcRequest(http.MethodPost, "evil.example", "")); rec.Code != http.StatusUnauthorized {
		t.Errorf("Host evil.example with a token but no credential: status = %d, want 401", rec.Code)
	}
}

func TestSSERefusesForeignOrigin(t *testing.T) {
	sse := transport.NewSSEHandler(stubStream{})
	for _, origin := range []string{"https://evil.example", "null"} {
		req := httptest.NewRequest(http.MethodGet, "/__oumv/events", nil)
		req.RemoteAddr = "127.0.0.1:12345"
		req.Host = "127.0.0.1:8080"
		req.Header.Set("Origin", origin)
		rec := serve(sse, req)
		if rec.Code != http.StatusForbidden || rec.Header().Get("Access-Control-Allow-Origin") != "" {
			t.Errorf("SSE Origin %q: status = %d ACAO = %q, want bare 403", origin, rec.Code, rec.Header().Get("Access-Control-Allow-Origin"))
		}
	}
	req := httptest.NewRequest(http.MethodGet, "/__oumv/events", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	if rec := serve(sse, req); rec.Code != http.StatusForbidden {
		t.Errorf("SSE Host example.com without token: status = %d, want 403", rec.Code)
	}
}

func TestSSEAcceptsLoopbackOrigin(t *testing.T) {
	server := httptest.NewServer(transport.NewSSEHandler(stubStream{}, transport.SSEOptions{Heartbeat: 10 * time.Millisecond}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, server.URL, nil)
	req.Header.Set("Origin", "http://localhost:5173")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("Access-Control-Allow-Origin") != "http://localhost:5173" {
		t.Fatalf("SSE loopback origin: status = %d ACAO = %q", resp.StatusCode, resp.Header.Get("Access-Control-Allow-Origin"))
	}
}

func dialWS(t *testing.T, server *httptest.Server, origin string) (*websocket.Conn, *http.Response, error) {
	t.Helper()
	header := http.Header{}
	if origin != "" {
		header.Set("Origin", origin)
	}
	return websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), header)
}

func TestWSRefusesForeignOriginBeforeUpgrade(t *testing.T) {
	server := httptest.NewServer(transport.NewWSHandler(nil, stubStream{}))
	defer server.Close()
	for _, origin := range []string{"https://evil.example", "null"} {
		conn, resp, err := dialWS(t, server, origin)
		if err == nil {
			_ = conn.Close()
			t.Fatalf("WS Origin %q: upgrade succeeded, want 403", origin)
		}
		if resp == nil || resp.StatusCode != http.StatusForbidden {
			t.Fatalf("WS Origin %q: response = %v, want 403 before the 101", origin, resp)
		}
	}
	for _, origin := range []string{"", "http://127.0.0.1:5173"} {
		conn, resp, err := dialWS(t, server, origin)
		if err != nil {
			t.Fatalf("WS Origin %q: dial failed: %v (%v)", origin, err, resp)
		}
		_ = conn.Close()
	}

	// Host guard on the upgrade, without a token.
	ws := transport.NewWSHandler(nil, stubStream{})
	req := httptest.NewRequest(http.MethodGet, "/__oumv/rpc", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	req.Host = "evil.example"
	if rec := serve(ws, req); rec.Code != http.StatusForbidden {
		t.Fatalf("WS Host evil.example: status = %d, want 403", rec.Code)
	}
}

func TestIsLoopbackOrigin(t *testing.T) {
	cases := map[string]bool{
		"http://localhost":            true,
		"https://localhost:8443":      true,
		"http://a.b.localhost:1":      true,
		"http://127.0.0.1:9":          true,
		"http://[::1]":                true,
		"ws://localhost":              false,
		"http://localhost.evil.com":   false,
		"http://user@localhost":       false,
		"null":                        false,
		"http://0.0.0.0":              false,
		"http://192.168.1.10:3000":    false,
		"http://127.0.0.1.nip.io:300": false,
	}
	for origin, want := range cases {
		if got := transport.IsLoopbackOrigin(origin); got != want {
			t.Errorf("IsLoopbackOrigin(%q) = %v, want %v", origin, got, want)
		}
	}
}
