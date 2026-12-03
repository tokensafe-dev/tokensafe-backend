package core

import (
	"net/http"
	"sync"
	"testing"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
)

// The audit fixes: Run must not sever SSE/WebSocket streams with a hard 15s
// WriteTimeout (0/unlimited unless configured), ServeHTTP must not race
// Use/Handle, and New must document its panic (NewWithError returns the error).

func TestNewHTTPServerWriteTimeoutDefaultsToUnlimited(t *testing.T) {
	app := New()
	srv := app.newHTTPServer("127.0.0.1:0")
	if srv.WriteTimeout != 0 {
		t.Fatalf("WriteTimeout = %v, want 0 (unlimited) so SSE/WebSocket streams are never severed", srv.WriteTimeout)
	}
	if srv.ReadTimeout != 15*time.Second {
		t.Fatalf("ReadTimeout = %v, want 15s (unchanged)", srv.ReadTimeout)
	}
}

func TestNewHTTPServerWriteTimeoutConfigurable(t *testing.T) {
	app := New(AppConfig{WriteTimeout: 3 * time.Second})
	srv := app.newHTTPServer("127.0.0.1:0")
	if srv.WriteTimeout != 3*time.Second {
		t.Fatalf("WriteTimeout = %v, want 3s from AppConfig", srv.WriteTimeout)
	}
}

// TestServeHTTPSnapshotIsRaceFree exercises the RLock snapshot against
// concurrent registration; run with -race to make the fix observable.
func TestServeHTTPSnapshotIsRaceFree(t *testing.T) {
	app := New()
	app.Get("/ping", func(c *Context) error { return c.JSON(http.StatusOK, "pong") })

	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 50; j++ {
				app.Use(func(next http.Handler) http.Handler {
					return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { next.ServeHTTP(w, r) })
				})
				res := app.Simulate(http.MethodGet, "/ping", nil)
				if res.Code != http.StatusOK {
					t.Errorf("status = %d, want 200", res.Code)
				}
			}
		}()
	}
	wg.Wait()
}

// insecureOUMVConfig violates the §12 rule "wildcard CORS origin '*' is strictly
// prohibited when authentication is required" (token set + '*' origin), so
// ResolveRuntimeConfig errors deterministically in any environment.
func insecureOUMVConfig() *oumv.RuntimeConfig {
	return &oumv.RuntimeConfig{
		Enabled:     true,
		Environment: oumv.EnvDevelopment,
		Transport:   oumv.TransportConfig{Enabled: true, Host: "127.0.0.1"},
		Security:    oumv.SecurityConfig{AuthToken: "session-secret", AllowedOrigins: []string{"*"}},
	}
}

func TestNewWithErrorReturnsConfigError(t *testing.T) {
	if _, err := NewWithError(AppConfig{OUMV: insecureOUMVConfig()}); err == nil {
		t.Fatal("NewWithError must return the OUMV configuration error")
	}
}

func TestNewPanicsOnInvalidOUMVConfig(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Fatal("New must panic when the OUMV configuration is invalid")
		}
	}()
	_ = New(AppConfig{OUMV: insecureOUMVConfig()})
}
