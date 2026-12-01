package gin_test

import (
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	oumvgin "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/gin"
)

func clearOumvEnv(t *testing.T) {
	t.Helper()
	for _, name := range []string{
		"APP_ENV", "ENVIRONMENT", "GO_ENV",
		"TOKENSAFE_OUMV_ENABLED", "TOKENSAFE_OUMV_AUTH_TOKEN",
		"TOKENSAFE_OUMV_MUTATE", "TOKENSAFE_OUMV_READ_ONLY",
		"TOKENSAFE_OUMV_ALLOWED_HOSTS", "TOKENSAFE_OUMV_ALLOWED_ORIGINS",
		"TOKENSAFE_OUMV_APP_URL", "TOKENSAFE_OUMV_AUTOMOUNT",
	} {
		// t.Setenv would leave the variable *present but empty*; LookupEnv then
		// exists with an unparseable value and ResolveRuntimeConfig fails closed.
		previous, had := os.LookupEnv(name)
		if err := os.Unsetenv(name); err != nil {
			t.Fatalf("unset %s: %v", name, err)
		}
		name := name
		t.Cleanup(func() {
			if had {
				_ = os.Setenv(name, previous)
			}
		})
	}
}

func rpcRequest(token string) *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/__oumv/rpc",
		strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{}}`))
	req.RemoteAddr = "127.0.0.1:4444"
	req.Host = "127.0.0.1:8080"
	req.Header.Set("Content-Type", "application/json")
	if token != "" {
		req.Header.Set("X-OUMV-Session-Token", token)
	}
	return req
}

// TestAutoMountProductionWithoutTokenDoesNotMount pins P0-2: a stray AutoMount in
// production must fail closed instead of registering an unauthenticated surface.
func TestAutoMountProductionWithoutTokenDoesNotMount(t *testing.T) {
	gin.SetMode(gin.TestMode)
	clearOumvEnv(t)
	t.Setenv("APP_ENV", "production")
	r := gin.New()
	rt := oumvgin.AutoMount(r)
	if rt.Config().Enabled {
		t.Fatal("AutoMount enabled the runtime in production without a token")
	}
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, rpcRequest(""))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("production route status = %d, want 404", rec.Code)
	}
}

// TestAutoMountDevelopmentMounts keeps the zero-config dev path working.
func TestAutoMountDevelopmentMounts(t *testing.T) {
	gin.SetMode(gin.TestMode)
	clearOumvEnv(t)
	t.Setenv("APP_ENV", "development")
	r := gin.New()
	oumvgin.AutoMount(r)
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, rpcRequest(""))
	if rec.Code != http.StatusOK {
		t.Fatalf("development handshake status = %d, want 200", rec.Code)
	}
}

// TestAutoMountLauncherMarkerMounts keeps `tokensafe run-backend` (which exports
// TOKENSAFE_OUMV_AUTOMOUNT=1) working without a hand-set APP_ENV.
func TestAutoMountLauncherMarkerMounts(t *testing.T) {
	gin.SetMode(gin.TestMode)
	clearOumvEnv(t)
	t.Setenv("TOKENSAFE_OUMV_AUTOMOUNT", "1")
	r := gin.New()
	rt := oumvgin.AutoMount(r)
	if !rt.Config().Enabled {
		t.Fatal("AutoMount stayed disabled with the launcher marker")
	}
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, rpcRequest(""))
	if rec.Code != http.StatusOK {
		t.Fatalf("launcher-marker handshake status = %d, want 200", rec.Code)
	}
}

// TestAutoMountProductionWithTokenMounts: a token is the one credential that makes
// a non-development deployment safe, and it is still required on every call.
func TestAutoMountProductionWithTokenMounts(t *testing.T) {
	gin.SetMode(gin.TestMode)
	clearOumvEnv(t)
	t.Setenv("APP_ENV", "production")
	t.Setenv("TOKENSAFE_OUMV_AUTH_TOKEN", "session-secret")
	r := gin.New()
	rt := oumvgin.AutoMount(r)
	if !rt.Config().Enabled {
		t.Fatal("AutoMount stayed disabled in production with a token")
	}
	unauthorized := httptest.NewRecorder()
	r.ServeHTTP(unauthorized, rpcRequest(""))
	if unauthorized.Code != http.StatusUnauthorized {
		t.Fatalf("tokenless production call status = %d, want 401", unauthorized.Code)
	}
	authorized := httptest.NewRecorder()
	r.ServeHTTP(authorized, rpcRequest("session-secret"))
	if authorized.Code != http.StatusOK {
		t.Fatalf("authenticated production call status = %d, want 200", authorized.Code)
	}
}
